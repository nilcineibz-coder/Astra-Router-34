"""Shared routing context: layers, connections, demand map, airwire index, barrier (Phase 0)."""
import copy
import math
import time
from collections import Counter
from dataclasses import dataclass, field

import numpy as np
import shapely

from weaveengine import parallel
from weaveengine.core_backend import backend
from weaveengine.board import Board
from weaveengine.plan import pressure
from weaveengine.plan.mst import Groups, components, spanning_pairs
from weaveengine.plan.path import locate
from weaveengine.topo import kernel, sites
from weaveengine.topo.barrier import Barrier
from weaveengine.topo.costs import CostParams
from weaveengine.topo.effort import SearchDeferred
from weaveengine.topo.planar_map import GATE, PlanarMap
from weaveengine.topo.runs import GatePath, airwire_path, path_from_steps
from weaveengine.topo.search import Route, route
from weaveengine.topo.state import TopoState


@dataclass
class Connection:
    """One 2-pin connection; its wire id is ``wire_id``."""
    wire_id: int
    net_id: int
    src: int
    dst: int
    air_len: float = 0.0
    weight: float = 1.0                              # gate load: 1 for a base-width trace
    layers: tuple[int, ...] = ()                     # layers on which both pads can be reached
    airwire: dict[int, GatePath] = field(default_factory=dict)       # per layer
    demand_gates: dict[int, frozenset] = field(default_factory=dict)  # per layer
    layer: int | None = None                         # where it is routed
    fails: int = 0
    dead: bool = False  # no path exists even with crossings allowed
    search_deferred: bool = False  # last limited attempt ran out of effort, not space
    # A connection routed through vias (12.3) is made of pieces, one per layer
    # it runs on: each an ordinary connection of its own, from pad or via to
    # via or pad, with this one as its ``parent``. They come and go together.
    pieces: tuple[int, ...] = ()                     # wire ids of the pieces, in order
    sites: tuple[int, ...] = ()                      # pad ids of the vias between them
    parent: int | None = None
    ordering_failed: bool = False  # commit failure, used only by Comp-Star V2 scheduling

    @property
    def routed(self) -> bool:
        return self.layer is not None or bool(self.pieces)


class Layer:
    """One copper layer: its planar map and topological state (section 12, option 2)."""

    def __init__(self, index: int, name: str, pmap: PlanarMap):
        self.index = index
        self.name = name
        self.pmap = pmap
        self.state = TopoState(pmap)
        self.demand: list[float] = [0.0] * pmap.num_edges
        self.air_index: dict[int, set[int]] = {}
        self.barrier = Barrier()
        self.paths: dict[int, GatePath] = {}


DRAWN = 0.004  # mm: how far a drawn trace may be from the real one
ROUGH = 0.5    # of a pitch: the same for the rough picture while routing


def thin(lines: list, tolerance: float) -> list[list[tuple[float, float]]]:
    """The polylines with the points left out that matter less than ``tolerance`` (for drawing only)."""
    if not lines:
        return []
    sizes = [len(line) for line in lines]
    flat = np.array([p for line in lines for p in line], dtype=np.float64)
    geoms = shapely.simplify(shapely.linestrings(flat, indices=np.repeat(np.arange(len(lines)), sizes)), tolerance, preserve_topology=False)
    return [[(round(x, 3), round(y, 3)) for x, y in g.coords] for g in geoms]


def _touching(pads: list) -> set[tuple[int, int]]:
    """A connectivity forest of pads whose copper meets on a shared layer."""
    shapes = [p.shape for p in pads]
    tree, groups, pairs = shapely.STRtree(shapes), Groups(len(pads)), set()
    # Query one shape at a time: overlapping custom pads must not allocate a
    # quadratic array of intersections before redundant pairs are discarded.
    for i, shape in enumerate(shapes):
        for j in tree.query(shape, predicate="intersects").tolist():
            if i < j and (pads[i].layers is None or pads[j].layers is None or pads[i].layers & pads[j].layers):
                if groups.join(i, j):
                    pairs.add((i, j))
    return pairs


def _locked(board: Board, pads: list) -> tuple[set[tuple[int, int]], set[int]]:
    """How locked wiring (fixed traces and vias from the DSN) of a net joins its ``pads``:
    the index pairs it joins, and the indices of those it touches at all. Wiring joins
    what it touches on a shared layer, a trace to a via to a trace."""
    net = pads[0].net_id
    fixed = [o for o in board.obstacles if o.net_id == net and not o.copper]
    if not fixed:
        return set(), set()
    items = [(p.shape, p.layers) for p in pads] + [(o.shape, o.layers) for o in fixed]
    tree = shapely.STRtree([shape for shape, _ in items])
    seen: dict[int, int] = {}   # item -> the piece of wiring (first item) it was reached from
    pairs, led = set(), set()
    for start in range(len(pads), len(items)):
        if start in seen:
            continue
        seen[start] = start
        todo, group = [start], []
        while todo:
            i = todo.pop()
            group.append(i)
            shape, layers = items[i]
            for j in tree.query(shape, predicate="intersects").tolist():
                other = items[j][1]
                if j not in seen and (layers is None or other is None or layers & other):
                    seen[j] = start
                    todo.append(j)
        touched = sorted(i for i in group if i < len(pads))
        led.update(touched)
        pairs.update(zip(touched, touched[1:]))  # a tree represents the same component as its former clique
    return pairs, led


def decompose(board: Board, layers: list[Layer]) -> tuple[list[tuple[int, int, int]], list[int]]:
    """Multi-pin nets -> 2-pin connections (net, pad, pad). Also returns pads
    that cannot be reached on any layer, other than through copper of their
    own net that they touch."""
    reachable = set().union(*[set(layer.pmap.pad_edges) for layer in layers])
    centre = {p.pad_id: p.centre for p in board.pads}
    by_id = {p.pad_id: p for p in board.pads}
    pairs: list[tuple[int, int, int]] = []
    buried: list[int] = []
    for net_id, pads in sorted(board.nets().items()):
        touching = _touching([by_id[p] for p in pads]) if len(pads) >= 2 else set()
        # Locked wiring that touches a pad leads out of it, even through a keepout: the pad is not buried, and
        # what the wiring joins needs no trace.
        joined, led = _locked(board, [by_id[p] for p in pads])
        touching |= joined
        # A pad no trace reaches is joined all the same if its copper meets a pad that one does.
        _, groups = components(len(pads), touching)
        for group in groups:
            if any(pads[k] in reachable for k in group):
                reachable.update(pads[k] for k in group)
        buried += [p for k, p in enumerate(pads) if p not in reachable and k not in led]
        keep = [k for k, p in enumerate(pads) if p in reachable]
        index = {k: n for n, k in enumerate(keep)}
        if len(keep) >= 2:
            near = {(index[i], index[j]) for i, j in touching if i in index and j in index}
            pairs += [(net_id, a, b) for a, b, _ in spanning_pairs([pads[k] for k in keep], centre, near)]
    return pairs, buried


@dataclass
class Options:
    """Feature switches for the section 17.3 experiments."""
    global_selection: bool = True   # Phase 1 (E2)
    regret_order: bool = True       # Phase 2 ordering; False = shortest first (E1)
    lookahead: bool = True          # airwire-crossing and closure costs (E3)
    demand: bool = True             # demand map (E4)
    ripup: bool = True              # Phase 3 (E5)
    refine: bool = True             # Phase 4: reroute each wire once, keep it if shorter
    vias: bool = True               # routes may change layer through vias (12.3)
    slide: bool = True              # move each via to where its traces run straighter (13.3)
    smooth: bool = True             # round sharp corners where the design rules leave room
    untangle: bool = True           # undo long detours by moving the wires in their way (``ripup.untangle``)
    narrow: bool = True             # narrower traces for nets whose pads their width cannot reach (``router.reach``)
    fanout: bool = True             # a via beside each pad its net's plane does not reach (``plan.fanout``)
    fanout_reach: float = 2.0
    local_rules: object = None
    regional_seconds: float = 0
    gestao38: bool = False  # activated only under the shared RunControl
    gestao39: bool = False  # local diagnostics and recovery in phased native searches
    gestao40: bool = False  # recurrent local displacement, without relaxing the DRC
    post_commit_review: bool = False
    managed_recovery: bool = False
    regional_recovery: bool = False
    regional_same_rounds: int = 5
    regional_changed_rounds: int = 10
    humanization_geometry: bool = False
    easyeda_orfaos: bool = True
    teardrops: bool = True          # teardrops where traces meet pads and vias
    teardrop_max_length: float = 1.0   # mm beyond the pad
    teardrop_max_width: float = 2.0    # mm across
    teardrop_breathing: float = 1.5    # clearances a teardrop keeps from foreign copper, else it is left out
    portfolio: int = 0              # routing variants raced per pass; 0 = one per worker (at most 8), 1 = off
    search_expansions: int = 100000  # initial per-connection effort; retries grow it
    search_retry_passes: int = 2
    repair_batch: int = 32          # first-pass commits between congestion repairs
    gpu_compute: bool = False       # geometry calculations, independent of drawing
    park_parent: bool = True        # without fork: raced variants load the routing from a file and this process lets go of it meanwhile
    comp_star: bool = False
    core_backend: str = field(default_factory=backend)
    ordem_ligacoes: str | None = None  # None preserves the legacy Options(comp_star=...) API
    limite_local_mm: float = 6.0
    desvio_extra_mm: float = 0.0
    limite_medio_mm: float = 25.0
    busca_area_crescente: bool = False
    arrancar_seletivo: bool = False
    fanout_prioritario: bool = False
    fluxo_residual: bool = False
    geometria_incremental: bool = False
    coordenacao37: bool = False
    campo_congestionamento: bool = False
    relaxamento_regional: bool = False
    proteger_planos: bool = False
    ganho_liquido: bool = False
    memoria_bloqueios: bool = False
    saidas_alternativas: bool = False

    fanout_plano_orfaos: bool = False
    recuperacao_cascata: bool = False
    icm_marginal: bool = False
    historico_pct: int = 0
    decaimento_pct: int = 5
    amortecimento_rodadas: int = 0
    controle_vias_pct: int = 0
    pendencias_dirigidas: bool = False
    agenda_precos_adaptativa: bool = False
    multiplicador_teto_precos: float = 50.0
    rodadas_estagnacao: int = 3
    saneamento_ponderado: bool = False
    legalizar_antes_checkpoint: bool = False
    balanceamento_camadas: bool = False
    repulsao_modelo03: bool = False
    geometry_guidance: bool = False
    repulsao_peso: float = 0.0
    repulsao_paralelismo: float = 0.8
    repulsao_base_pct: int = 25
    repulsao_alcance_mm: float = 20.0
    repulsao_mostrar: bool = False
    reconexao_dinamica33: bool = False

    def connection_order(self, board: Board) -> str:
        mode = self.ordem_ligacoes or ("comp_star" if self.comp_star else "arrependimento")
        return "arrependimento" if mode == "comp_star_v2" and not board.native_easyeda else mode


class Context:
    def __init__(self, board: Board, layers: list[Layer], pairs: list[tuple[int, int, int]],
                 params: CostParams | None = None, options: Options | None = None, seed: int = 0,
                 workers: int | None = None, progress=None, events=None):
        self.workers = workers      # None = all cores; 1 = this process only
        self.progress = progress    # callable(phase: str, done: float, total: float) or None
        self.events = events        # callable(dict) or None: live events for a front end (see weaveengine.session)
        self.variant = 0            # which raced variant this context is (0 = the plain one)
        self.stop = None            # event set when this variant's result is no longer wanted
        self.pricing_state = None
        self.search_observer = None # bounded executor: safe checkpoints and a shared stop/deadline
        self.work_metrics = dict(deferred_searches=0, early_repair_attempts=0, early_repair_improvements=0)
        self.deadline = None        # wall-clock time (``time.time()``) past which nothing more is done to better the routing (``late``)
        self.pass_index = 1
        self._last_snapshot = 0.0
        self.board = board
        self.layers = layers
        if board.native_easyeda:
            kernel.bind_search_buffers(layers)
        self.params = params or CostParams.for_map(layers[0].pmap)
        for layer in layers:  # (a layer made dear: a route pays more for its lengths there, ``CostParams.layer_cost``)
            layer.pmap.price_lengths(self.params.layer_cost.get(layer.index, 1.0))
        self.options = options or Options()
        self.seed = seed
        rules = board.rules
        centre = {p.pad_id: p.centre for p in board.pads}
        self.conns: dict[int, Connection] = {}
        for i, (net_id, a, b) in enumerate(pairs, 1):
            self.conns[i] = Connection(
                i, net_id, a, b, air_len=math.dist(centre[a], centre[b]),
                weight=1.0 + 2.0 * rules.extra(net_id) / rules.pitch,
                layers=tuple(l.index for l in layers if board.can_route(net_id, l.index)
                             and a in l.pmap.pad_edges and b in l.pmap.pad_edges))
        self.connection_order = self.options.connection_order(board)
        self.comp_star_rank = None
        if self.connection_order != "arrependimento":
            from weaveengine.plan.comp_star import ranks
            limits = ((self.options.limite_local_mm, self.options.limite_medio_mm)
                      if self.connection_order == "comp_star_v2" else None)
            self.comp_star_rank = ranks(board, self.conns, centre, limits=limits)
        net_counts = Counter(c.net_id for c in self.conns.values())
        self.pairs = {net for net, count in net_counts.items() if count == 1}   # nets of two pads: a trace of theirs has no copper of its net to share
        self.unrouted: set[int] = set(self.conns)
        self.rounds = 0
        self.next_wire = len(self.conns) + 1             # ids of the pieces of connections through vias; never reused
        self.next_pad = max((p.pad_id for p in board.pads), default=-1) + 1   # pad ids of via sites
        self._legal = None
        self.trail: list | None = None  # while recording (``record``): how to take out each commit, in order
        self._setup()
        if getattr(self.options, "reconexao_dinamica33", False) and board.native_easyeda:
            from weaveengine.plan.dynamic33 import prepare
            prepare(self, centre)

    # -- vias (12.3) -----------------------------------------------------------
    @property
    def vias(self) -> bool:
        return self.options.vias and len(self.layers) > 1

    @property
    def legal(self):
        """Where a via may be (``plan.path.Legal``); worked out once."""
        if self._legal is None:
            from weaveengine.plan.path import Legal
            self._legal = Legal(self)
        return self._legal

    def pad_centre(self, pad: int) -> tuple[float, float]:
        for layer in self.layers:
            if pad in layer.pmap.pad_centre:
                return layer.pmap.pad_centre[pad]
        raise KeyError(pad)

    def board_with_vias(self, *, reserve_regional=False) -> Board:
        """The board with the vias as pads (for realisation, DRC and output)."""
        board = copy.copy(self.board)
        have = {p.pad_id for p in self.board.pads}
        vias = [p for p in sites.via_pads(self.layers[0].pmap, self.board.rules) if p.pad_id not in have]
        if getattr(board, "_local_zones", ()):
            from weaveengine.plan.local_rules import size_vias
            vias = size_vias(board, vias)
        board.pads = self.board.pads + vias
        if reserve_regional and (patches := getattr(self, "regional_patches", ())):
            from weaveengine.plan.regional import with_vias
            board.obstacles = [*board.obstacles, *(item for patch in patches for item in patch.copper)]
            board.pads = with_vias(board.pads, patches)
        return board

    def move_via(self, pad: int, point: tuple[float, float], sure: bool = False) -> bool:
        """Moves a via to ``point`` on every layer (13.3): nothing about any
        wire changes but where it will be drawn. Returns False, with nothing
        changed, if the via may not stand there (fixed copper, the board edge,
        another via) or a map refuses the move (``sites.move``). ``sure``: no
        test, to put a via back where it was."""
        rules = self.board.rules
        if not sure:
            if any(via.pad_id == pad for patch in getattr(self, "regional_patches", ()) for via in patch.vias):
                return False  # a fixed regional trace still terminates at this shared site
            if not self.legal.exactly(*point):
                return False
            spacing = rules.via_site_spacing
            others = [s.centre for s in self.layers[0].pmap.sites.values() if s.active and s.pad != pad]
            others.extend(via.centre for patch in getattr(self, "regional_patches", ()) for via in patch.vias)
            if any(math.dist(point, c) < spacing for c in others + [p.centre for p in self.board.pads if p.is_via]):
                return False
        marks = [sites.mark(l.pmap, l.state) for l in self.layers]
        for n, layer in enumerate(self.layers):
            if not sites.move(layer.pmap, layer.state, layer.pmap.sites[pad], point, sure):
                for done, mark in zip(self.layers[:n], marks):
                    sites.undo(done.pmap, done.state, *mark)
                return False
        return True

    def _maps_changed(self) -> None:
        """After via sites came or went: sizes of the per-gate tables, and the
        stored gate paths of the wires the change moved."""
        for layer in self.layers:
            layer.demand += [0.0] * (layer.pmap.num_edges - len(layer.demand))
            for w in layer.pmap.__dict__.pop("_moved_wires", ()):
                if w in layer.state.wire_path:
                    layer.paths[w] = path_from_steps(layer.pmap, layer.state.path_array(w))

    def _setup(self) -> None:
        """Phase 0: airwire paths and the demand map (9.2)."""
        known = pressure.known_layers_only(self)
        for c in self.conns.values():
            for li in c.layers:
                layer = self.layers[li]
                pmap = layer.pmap
                c.airwire[li] = airwire_path(pmap, pmap.pad_centre[c.src], pmap.pad_centre[c.dst])
                for g in c.airwire[li].gates:
                    layer.air_index.setdefault(g, set()).add(c.wire_id)
                if self.options.demand:
                    # Plain shortest path, congestion off. A connection that may
                    # use several layers spreads its demand over them.
                    r = route(pmap, layer.state, c.src, c.dst, self.params, congestion=False, weight=c.weight, net=c.net_id,
                              length_factor=self.board.layer_factor(c.net_id, li))
                    # Keep every allowed layer available to the actual search.
                    # A failed probe only excludes it from the initial forecast.
                    if r is not None or not known:
                        c.demand_gates[li] = frozenset(r.gates) if r is not None else frozenset()
            self._change_demand(c, 1.0)

    def _change_demand(self, conn: Connection, sign: float) -> None:
        if not conn.demand_gates:
            return
        share = sign * pressure.demand_share(self, conn)
        for li, gates in conn.demand_gates.items():
            demand = self.layers[li].demand
            for g in gates:
                demand[g] += share

    # -- bookkeeping shared by Phase 2 and 3 -------------------------------
    def _waiting(self, conn: Connection, waiting: bool) -> None:
        """Enters the connection among those still to be routed, or takes it
        out: the unrouted set, the demand map (9.2) and the airwire index (9.4)."""
        (self.unrouted.add if waiting else self.unrouted.discard)(conn.wire_id)
        if getattr(self, "_flow", None) is not None:
            self._flow.waiting(conn.wire_id, waiting)
        self._change_demand(conn, 1.0 if waiting else -1.0)
        for li, air in conn.airwire.items():
            index = self.layers[li].air_index
            for g in air.gates:
                if g not in index:  # new corridor after a bridge or portable replay
                    index[g] = set()
                (index[g].add if waiting else index[g].discard)(conn.wire_id)

    def _lay(self, conn: Connection, li: int, steps) -> None:
        """Puts one wire into a layer's state."""
        layer = self.layers[li]
        layer.state.insert(conn.wire_id, steps, conn.weight, conn.net_id)
        conn.layer = li

    def _laid(self, conn: Connection) -> None:
        """Records a wire that is in its layer's state for good."""
        layer = self.layers[conn.layer]
        path = layer.paths[conn.wire_id] = path_from_steps(layer.pmap, layer.state.path_array(conn.wire_id))
        self._weld(layer, conn, path)

    def commit(self, conn: Connection, how, within=None) -> bool:
        """Routes the connection as ``how`` says: a ``Route`` on one layer, or a
        ``Path``, which may be in pieces joined at new vias and at pads and
        vias its net already has. The new vias' sites are made in the maps of
        every layer and the pieces put in as planned.

        Returns False, with nothing changed, if a via turns out not to fit
        where it was planned: a trace may over-fill a gate for the rip-up to
        sort out, but a via is copper that has to fit among the wires beside it.
        ``within``: asked, with the pieces in and the vias settled, whether the
        result will do; if it says no, that too leaves nothing changed.
        """
        if self.search_observer is not None:
            self.search_observer.check()
        routes, joints = (how.routes, how.joints) if hasattr(how, "routes") else ([how], [])
        if any(not self.board.can_route(conn.net_id, r.layer) for r in routes):
            return False  # hard guard also covers stale candidates, replays and via paths
        nexts = (self.next_wire, self.next_pad)
        if not joints:
            self._lay(conn, routes[0].layer, routes[0].steps)
            self._laid(conn)
            self._waiting(conn, False)
            if self.trail is not None:
                def take_out() -> None:
                    layer = self.layers[conn.layer]
                    layer.state.remove(conn.wire_id)
                    layer.paths.pop(conn.wire_id, None)
                    conn.layer = None
                    self._waiting(conn, True)
                self.trail.append(take_out)
            return True
        keep = sites.keep_off(self.board.rules)
        new = [not isinstance(j, int) for j in joints]     # per joint: a via to be made (else copper that is there)
        if sum(new) > self.params.max_vias:
            return False
        drill_pitch = self.board.rules.via_drill_pitch
        if drill_pitch and any(new):
            taken = [site.centre for site in self.layers[0].pmap.sites.values() if site.active]
            taken.extend(pad.centre for pad in self.board.pads if pad.is_via)
            taken.extend(via.centre for patch in getattr(self, "regional_patches", ()) for via in patch.vias)
            for point, fresh in zip(joints, new):
                if fresh:
                    if any(math.dist(point, other) < drill_pitch - 1e-9 for other in taken):
                        return False
                    taken.append(point)
        pads = [conn.src, *(self.next_pad + sum(new[:n]) if new[n] else j for n, j in enumerate(joints)), conn.dst]
        pieces = [Connection(self.next_wire + n, conn.net_id, pads[n], pads[n + 1], weight=conn.weight, parent=conn.wire_id)
                  for n in range(len(routes))]
        def mark():
            return [sites.mark(l.pmap, l.state) for l in self.layers]

        def back_to(marks) -> None:
            for l, m in zip(self.layers, marks):
                sites.undo(l.pmap, l.state, *m)

        def unlay(settled, laid, before) -> None:
            """Takes out what went in, in the reverse of the order it went in:
            the settling of the sites' edges, then each piece and the site made for it."""
            if settled is not None:
                back_to(settled)
            for n in reversed(range(len(routes))):
                if n < len(laid):
                    self.layers[laid[n].layer].state.remove(laid[n].wire_id)
                if n in before:
                    back_to(before[n])

        before: dict[int, list] = {}                       # per new via, the mark before its site was made
        made: dict[int, list] = {}                         # per new via, its site on each layer
        split = [set() for _ in self.layers]               # triangles that have had a site put in them, per layer
        used = [set() for _ in self.layers]                # gates the pieces so far cross, per layer
        laid: list[Connection] = []
        settled = None
        try:
            for n, r in enumerate(routes):
                if n < len(joints) and new[n]:  # the via this piece ends on: its site, on every layer
                    point = joints[n]
                    where = [int(locate(l.pmap, np.array([point]))[0]) for l in self.layers]
                    if min(where) < 0 or not self.legal.exactly(*point):
                        raise ValueError("no via there")
                    before[n] = mark()
                    here = [sites.create(l.pmap, l.state, t, point, pad=pads[n + 1], settle=False) for l, t in zip(self.layers, where)]
                    for l, site, t in zip(self.layers, here, where):
                        sites.set_net(l.pmap, l.state, site, conn.net_id, keep)
                        split[l.index].add(t)
                    made[n] = here
                layer = self.layers[r.layer]
                steps = list(r.steps)
                if any(step[1] in split[r.layer] for step in steps):
                    raise ValueError("the plan passes a triangle one of its own vias went into")
                if used[r.layer].intersection(r.gates):
                    # Each piece was planned as if the others were not there, so
                    # its places on the gates it has in common with them are
                    # not known. Between copper that is there it is found
                    # again, in those gates, beside the pieces that are in.
                    if n - 1 in made or n in made:
                        raise ValueError("two pieces at a new via use a gate in common")
                    again = route(layer.pmap, layer.state, pads[n], pads[n + 1], self.params, mode="corridor", corridor=set(r.gates),
                                  weight=conn.weight, net=conn.net_id, length_factor=self.board.layer_factor(conn.net_id, r.layer))
                    if again is None:
                        raise ValueError("the pieces do not fit together")
                    steps = again.steps
                used[r.layer].update(r.gates)
                if n - 1 in made:
                    steps[:1] = sites.leave(layer.pmap, layer.state, made[n - 1][r.layer], steps[0])
                if n in made:
                    steps += sites.arrive(layer.pmap, layer.state, made[n][r.layer], steps[-1])
                self._lay(pieces[n], r.layer, steps)
                laid.append(pieces[n])
            settled = mark()
            for here in made.values():
                for l, site in zip(self.layers, here):
                    sites.legalise(l.pmap, l.state, site)
            if any(l.state.overflow(e) for here in made.values() for l, site in zip(self.layers, here) for e in site.spokes):
                raise ValueError("a gate beside the via would be over-full")
            if within is not None and not within(pieces):
                raise ValueError("not what was asked for")
        except (ValueError, SearchDeferred) as error:
            # Take everything out again, in the reverse of the order it went in:
            # the settling of the sites' edges, then each piece and the site made for it.
            unlay(settled, laid, before)
            self._maps_changed()
            if isinstance(error, SearchDeferred):
                raise
            return False
        self._maps_changed()
        self.next_wire += len(pieces)
        self.next_pad += sum(new)
        for piece in pieces:
            piece.air_len = math.dist(self.pad_centre(piece.src), self.pad_centre(piece.dst))
            self.conns[piece.wire_id] = piece
            self._laid(piece)
        # The vias it ends pieces on, made for it or there already: they stay while any trace is on them.
        conn.pieces, conn.sites = tuple(p.wire_id for p in pieces), tuple(p for p in pads[1:-1] if p in self.layers[0].pmap.sites)
        self._waiting(conn, False)
        if self.trail is not None:
            def take_out() -> None:
                for piece in pieces:
                    self.layers[piece.layer].paths.pop(piece.wire_id, None)
                    del self.conns[piece.wire_id]
                unlay(settled, laid, before)
                self._maps_changed()
                conn.pieces, conn.sites = (), ()
                self.next_wire, self.next_pad = nexts
                self._waiting(conn, True)
            self.trail.append(take_out)
        else:
            # No closure retains these marks. An outer lift may still own
            # a mark, so prune the gate/corner notes only if none is live.
            settled = None
            before.clear()
            for layer in self.layers:
                sites.clear_unmarked(layer.state)
        return True

    def record(self) -> None:
        """From here on, every ``commit`` notes how to take it out again (``undo``)."""
        self.trail = []

    def undo(self) -> None:
        """Takes out every commit since ``record``, last first, exactly: the
        state and the maps are as they were before it. (What was lifted before
        is then put back by ``put_back``.)"""
        trail, self.trail = self.trail, None
        for take_out in reversed(trail):
            take_out()

    def rip(self, wire_id: int) -> None:
        """Removes the connection this wire belongs to: all its pieces, and
        from the maps the vias no other connection has a trace on. The barrier
        is not updated (append-only); rebuild it per round."""
        conn = self.conns[wire_id]
        if conn.parent is not None:
            conn = self.conns[conn.parent]
        for w in conn.pieces or (conn.wire_id,):
            layer = self.layers[self.conns[w].layer]
            layer.state.remove(w)
            del layer.paths[w]
            if w != conn.wire_id:
                del self.conns[w]
        for pad in conn.sites:
            here = [(layer, layer.pmap.sites[pad]) for layer in self.layers if pad in layer.pmap.sites]
            if any(layer.state.gate_order[e] for layer, site in here for e in site.hole):
                continue  # a trace of another connection ends on it
            for layer, site in here:
                sites.set_net(layer.pmap, layer.state, site, -1)
                sites.delete(layer.pmap, layer.state, site)  # if it cannot be, it stays, asleep
        if conn.sites:
            self._maps_changed()
        conn.layer, conn.pieces, conn.sites = None, (), ()
        self._waiting(conn, True)

    def lift(self, conn: Connection) -> dict:
        """Give each nested lift its own topology boundary, including all neighbours.

        A site mark only remembers path edits, not removals or insertions.
        Never combine such a mark with slots from a different wire lifetime.
        The independent compact copy also works if a native mark misses a write.
        """
        full = self.snapshot(portable=True, compact=True)
        saved = dict(full=full, paths=[l.paths.copy() for l in self.layers],
                     states=[l.state.snapshot() if hasattr(l.state, "_topology") else state
                             for l, state in zip(self.layers, full["states"])],
                     pieces=[self.conns[w] for w in conn.pieces], layer=conn.layer)
        self.rip(conn.wire_id)
        return saved

    @staticmethod
    def _lift_matches(state, expected):
        order, corners, paths, load, weights, nets = expected
        cur, cnt, wires, values, weight, net = state.export_compact()
        return (cur == order and weights == weight and nets == net
                and np.array_equal(cnt[:len(corners)], corners) and not cnt[len(corners):].any()
                and np.array_equal(values[:len(load)], load) and not values[len(load):].any()
                and wires.keys() == paths.keys()
                and all(np.array_equal(wires[w], steps) for w, steps in paths.items())
                and np.array_equal(np.flatnonzero(state.count), sorted(order))
                and all(state.count[g] == len(row) for g, row in order.items()))

    def _recover_lift(self, full):
        self.trail = None
        self.restore(full)
        self.work_metrics["lift_recoveries"] = self.work_metrics.get("lift_recoveries", 0) + 1
        if not all(self._lift_matches(l.state, s) for l, s in zip(self.layers, full["states"])):
            raise RuntimeError("Topology differs even after full lift recovery")

    def put_back(self, conn: Connection, saved: dict) -> None:
        """Roll back paths and queues together, before any further search."""
        try:
            self._restore_lift(conn, saved)
        except (ValueError, IndexError, KeyError, AssertionError):
            import traceback
            if self.events is not None:
                self.events(dict(type="undo_recovery", traceback=traceback.format_exc()))
            self._recover_lift(saved["full"])

    def _restore_lift(self, conn, saved):
        full = saved["full"]
        if getattr(self, "_bridges33", {}) != full.get("bridges33", {}):
            self._recover_lift(full)
            return
        for i, layer in enumerate(self.layers):
            sites.rewind(layer.pmap, full["logs"][i])
            layer.pmap.__dict__.pop("_moved_wires", None)
            sites.clear_journal(layer.state)
            layer.state.restore(saved["states"][i])
            layer.state.cap, layer.state.hist = (v.copy() for v in full["caps"][i])
            layer.state.resize()
            sites.clear_free(layer.pmap, layer.state)
            for site in layer.pmap.sites.values():
                site.net, site.keep = full["vias"].get(site.pad, (-1, 0.0))
                layer.pmap.pad_net[site.pad] = site.net
            layer.paths = saved["paths"][i]
            if not self._lift_matches(layer.state, full["states"][i]):
                self._recover_lift(full)
                return
        for piece in saved["pieces"]:
            self.conns[piece.wire_id] = piece
        conn.layer = saved["layer"]
        conn.pieces, conn.sites, _ = full["pieces"].get(conn.wire_id, ((), (), ()))
        self._waiting(conn, False)
        if (self.next_wire, self.next_pad) != full["next"]:
            self._recover_lift(full)

    def _weld(self, layer: Layer, conn: Connection, path: GatePath) -> None:
        pmap, state = layer.pmap, layer.state
        layer.barrier.weld(pmap.pad_obs[conn.src], pmap.pad_obs[conn.dst], path)
        for g in path.gates:
            if pmap.edge_kind_list[g] == GATE and state.full(g):
                u, v = pmap.edge_v_list[g]
                layer.barrier.weld(pmap.v_obs_list[u], pmap.v_obs_list[v], g)

    def rebuild_barrier(self) -> None:
        for layer in self.layers:
            sites.clear_journal(layer.state)  # nothing looks back past a round
            layer.barrier = Barrier()
            for wire_id, path in layer.paths.items():
                self._weld(layer, self.conns[wire_id], path)

    def snapshot(self, *, portable: bool = False, compact: bool = False) -> dict:
        """The routing as it stands: the states, how far each map's log of via
        sites had got, which sites are vias of which net, and the connections
        that are routed in pieces."""
        def snapshot_layer(state):
            if portable and hasattr(state, "export_portable"):
                return state.export_portable(compact)
            if compact:
                return state.export_compact()
            return state.export() if portable else state.snapshot()

        return {**({"pricing": (self.params.pres_fac, self.params.pres_growth, self.pricing_state)}
                   if self.options.agenda_precos_adaptativa else {}),
                "states": [snapshot_layer(layer.state) for layer in self.layers],
                **({"bridges33": self._bridges33.copy()} if getattr(self, "_bridges33", None) else {}),
                **({"exchange_epoch": self.exchange_epoch} if getattr(self, "exchange_epoch", 0) else {}),
                "caps": [(layer.state.cap.copy(), layer.state.hist.copy()) for layer in self.layers],
                "logs": [len(sites.log(layer.pmap)) for layer in self.layers],
                "vias": {s.pad: (s.net, s.keep) for s in self.layers[0].pmap.sites.values() if s.active},
                "pieces": {w: (c.pieces, c.sites, [(self.conns[p].src, self.conns[p].dst) for p in c.pieces])
                           for w, c in self.conns.items() if c.pieces},
                "next": (self.next_wire, self.next_pad),
                **({"regional_patches": patches} if (patches := getattr(self, "regional_patches", ())) else {})}

    def restore(self, snap, logs: list | None = None) -> None:
        """Restore every layer and recompute everything derived from the states.
        The maps are taken back to where they were (sites made since are
        removed, sites deleted since are put back). ``logs``, per layer, are
        log entries to do again first: those of another copy of the maps, on
        which the snapshot was taken."""
        if self.options.agenda_precos_adaptativa:
            self.params.pres_fac, self.params.pres_growth, self.pricing_state = snap.get(
                "pricing", (self.params.pres_fac, self.params.pres_growth, None))
        self.exchange_epoch = snap.get("exchange_epoch", 0)
        for i, (layer, s, length) in enumerate(zip(self.layers, snap["states"], snap["logs"])):
            if logs is not None:
                log, start = logs[i], len(sites.log(layer.pmap))
                entries = log.iter_from(start) if hasattr(log, "iter_from") else log[start:]
                sites.replay(layer.pmap, entries)
            sites.rewind(layer.pmap, length)
            layer.pmap.__dict__.pop("_moved_wires", None)
            sites.clear_journal(layer.state)
            layer.state.restore(s)
            layer.state.cap, layer.state.hist = (x.copy() for x in snap["caps"][i])
            layer.state.resize()   # the map's tables may have grown since the snapshot (they never shrink)
            sites.clear_free(layer.pmap, layer.state)
            for site in layer.pmap.sites.values():
                site.net, site.keep = snap["vias"].get(site.pad, (-1, 0.0))
                layer.pmap.pad_net[site.pad] = site.net
            layer.paths = {w: path_from_steps(layer.pmap, layer.state.path_array(w))
                           for w in layer.state.wire_path}
            layer.demand = [0.0] * layer.pmap.num_edges
            layer.air_index = {g: set() for g in layer.air_index}
        self.conns = {w: c for w, c in self.conns.items() if c.parent is None}
        if getattr(self, "_bridges33", None) or snap.get("bridges33"):
            from weaveengine.plan.dynamic33 import restore
            restore(self, snap)
        self.next_wire, self.next_pad = snap["next"]
        for c in list(self.conns.values()):
            c.pieces, c.sites, ends = snap["pieces"].get(c.wire_id, ((), (), []))
            for w, (src, dst) in zip(c.pieces, ends):
                self.conns[w] = Connection(w, c.net_id, src, dst, weight=c.weight, parent=c.wire_id,
                                           air_len=math.dist(self.pad_centre(src), self.pad_centre(dst)))
        for c in self.conns.values():
            c.layer = next((l.index for l in self.layers if c.wire_id in l.state.wire_path), None)
        if (patches := snap.get("regional_patches", ())) is not getattr(self, "regional_patches", ()):
            from weaveengine.plan.regional import refresh
            self.regional_patches = patches
            refresh(self)
        fixed = set().union(*(patch.roots for patch in patches)) if patches else ()
        self.unrouted = set()
        if getattr(self, "_flow", None) is not None:
            self._flow.reset([])
        for c in self.conns.values():
            if c.parent is None and not c.routed and c.wire_id not in fixed:
                self._waiting(c, True)
        self.rebuild_barrier()

    def late(self) -> bool:
        """Whether the time limit is up (``deadline``). From then on rip-up stops,
        no further heat of variants starts, and repair and settling leave out what
        only betters the routing: what there is, at its best so far, is drawn and
        written. The deadline is a time on the clock, not a duration, so that it is
        the same in every worker however late it was started."""
        observer_deadline = getattr(self.search_observer, "deadline", None) if self.board.native_easyeda else None
        if observer_deadline is not None:
            return time.monotonic() >= observer_deadline
        return self.deadline is not None and time.time() >= self.deadline

    def native_search_expired(self) -> bool:
        """Deadline check at a safe boundary of the EasyEDA search."""
        return self.board.native_easyeda and self.late()

    def report(self, phase: str, done: float = 0.0, total: float = 1.0, **more) -> None:
        """Says where the work stands. ``more`` goes to the live events only:
        what an estimate of the time left needs (``weaveengine.progress``)."""
        if self.stop is not None and self.stop.is_set():
            raise parallel.Stopped()
        if self.search_observer is not None:
            self.search_observer(self, phase)
        if self.progress is not None:
            self.progress(phase, done, total)
        if self.events is not None:
            self.events({"type": "progress", "pass": self.pass_index, "variant": self.variant,
                         "phase": phase, "done": done, "total": total, **more})
            self.emit_snapshot()

    def emit_snapshot(self, force: bool = False, lines: dict | None = None) -> None:
        """Sends the front end a picture of the routing as it stands: every
        wire as a rough polyline through the middles of the gates it crosses
        (or, once geometry exists, the real ``lines``), with a few numbers.
        At most a couple a second unless forced."""
        if self.events is None or self.layers is None:  # (None: parked on disk while raced variants work)
            return
        now = time.monotonic()
        if not force and now - self._last_snapshot < 0.4:
            return
        self._last_snapshot = now
        wires, shapes = [], []
        for layer in self.layers:
            mids, centre = layer.pmap.edge_mid_list, layer.pmap.pad_centre
            for w, path in layer.paths.items():
                conn = self.conns[w]
                if lines is not None:
                    if w not in lines:
                        continue  # not drawn: it would be a second trace (``router._redundant``)
                    pts = lines[w]
                else:
                    pts = [centre[conn.src]] + [mids[g] for g in path.gates] + [centre[conn.dst]]
                if len(pts) > 1:
                    wires.append((layer.index, conn.net_id))
                    shapes.append(pts)
        # A picture needs far fewer points than a route has gates (or an arc has
        # steps): drop those that move the line by less than can be seen.
        wires = [(layer, net, pts) for (layer, net), pts in zip(wires, thin(shapes, DRAWN if lines is not None else ROUGH * self.board.rules.pitch))]
        centre = self.pad_centre
        total = sum(1 for c in self.conns.values() if c.parent is None)
        self.events({
            "type": "snapshot", "pass": self.pass_index, "variant": self.variant, "final": lines is not None,
            "wires": wires,
            "open": [(centre(self.conns[w].src), centre(self.conns[w].dst)) for w in self.unrouted],
            "vias": [p.centre for p in self.board.pads if p.is_via]
                    + [s.centre for s in self.layers[0].pmap.sites.values() if s.active],
            "routed": total - len(self.unrouted), "total": total,
            "overflow": sum(len(l.state.overflowed_gates()) for l in self.layers),
            "rounds": self.rounds, "length": self.estimated_length(),
            "per_layer": {l.name: len(l.paths) for l in self.layers},
        })

    # -- metrics ------------------------------------------------------------
    def violations(self) -> int:
        return len(self.unrouted) + sum(l.state.overflow(e) for l in self.layers for e in l.state.overflowed_gates())

    @staticmethod
    def wire_copper(layer: Layer, w: int, first: bool = False) -> float:
        """The copper one wire adds to its net's: its length through the
        middles of its gates, of which a stretch beside another wire of its
        net counts as the search counts it (``kernel.RIDE``): next to nothing,
        for there it is the same trace. ``first``: only beside a wire that
        came before it (a lower id), so that over all wires a shared trunk is
        counted once."""
        mids, order, nets = layer.pmap.edge_mid_list, layer.state.gate_order, layer.state.net
        net = nets.get(w, -1)
        total, last, rode = 0.0, None, False
        for e in layer.state.path_gates(w):
            row = order[e]
            i = row.index(w)
            rides = net >= 0 and any(nets.get(x, -1) == net and (x < w or not first) for x in row[max(i - 1, 0):i + 2] if x != w)
            if last is not None:
                total += math.dist(mids[last], mids[e]) * (kernel.RIDE if rides and rode else 1.0)
            last, rode = e, rides
        return total

    def copper(self) -> dict[int, float]:
        """``wire_copper`` of every routed connection, its pieces together."""
        out: dict[int, float] = {}
        for layer in self.layers:
            for w in layer.state.wire_path:
                whole = self.conns[w].parent or w
                out[whole] = out.get(whole, 0.0) + self.wire_copper(layer, w)
        return out

    def estimated_length(self) -> float:
        """The copper of the routing as it stands, through the middles of the gates; a trunk wires of one net share is counted once."""
        return sum(self.wire_copper(layer, w, first=True) for layer in self.layers for w in layer.state.wire_path)
