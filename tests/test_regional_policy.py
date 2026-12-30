from dataclasses import replace
import json
from types import SimpleNamespace

import numpy as np
import pytest
from shapely.geometry import LineString, box

from weaveengine import _core
from weaveengine.board import Board, Obstacle, Pad, Rules
from weaveengine.execution import connection_counts, verified_connectivity
from weaveengine.fabrication import assess_result
from weaveengine.io.dsn import Design
from weaveengine.plan import escape, regional
from weaveengine.plan.context import Connection, Context, Options
from weaveengine.plan.local_rules import LocalRules
from weaveengine.plan.path import find
from weaveengine.plan.regional_policy import NegotiationTime, Stalls
from weaveengine.router import Result, _draft, _layers
from weaveengine.settings import Settings
from weaveengine.topo.costs import CostParams


def test_settings_persist_and_validate_negotiation_limits(tmp_path):
    settings = Settings()
    assert (settings.negociacao_mesmo_bloqueio, settings.negociacao_bloqueios_diferentes) == (5, 10)
    settings.search_time_limit = 480
    settings.negociacao_mesmo_bloqueio = 7
    settings.negociacao_bloqueios_diferentes = 11
    path = tmp_path / "settings.json"
    settings.save(path)
    assert Settings.load(path) == settings
    previous = json.loads(path.read_text(encoding="utf-8"))
    previous["negociacao_adicional_min"] = 30
    path.write_text(json.dumps(previous), encoding="utf-8")
    assert Settings.load(path).negociacao_adicional_min == 30
    settings.negociacao_bloqueios_diferentes = 6
    assert any("different blockages" in error for error in settings.validation_errors())


def test_clock_reports_the_union_of_negotiation_without_a_cutoff():
    now = [0.]
    budget = NegotiationTime(lambda: now[0])
    budget.worker(1, True)
    now[0] = 900
    budget.pause(True)
    now[0] = 960
    budget.pause(False, True)
    budget.worker(2, True)
    now[0] = 1200
    budget.worker(1, False)
    assert budget.seconds() == 240
    budget.pause(True)
    now[0] = 1400
    budget.pause(False)
    assert budget.seconds() == 240
    now[0] = 3060
    assert budget.seconds() == 1900


def test_shared_clock_resumes_when_a_retired_pausing_worker_loses_its_lease():
    now = [0.]
    budget = NegotiationTime(lambda: now[0])
    budget.worker(2, True)
    budget.pause(True, True, (1, 90))
    now[0] = 10
    budget.worker(1, False)
    now[0] = 100
    assert budget.seconds() == 10


def test_refinement_stops_at_the_shared_deadline_between_connections(monkeypatch):
    from weaveengine.plan import context, ripup

    now = [0.0]
    monkeypatch.setattr(context.time, "monotonic", lambda: now[0])
    connections = {wire: Connection(wire, 0, 0, 1, air_len=10.) for wire in (1, 2)}
    ctx = SimpleNamespace(search_observer=SimpleNamespace(deadline=5.), deadline=None,
                          board=SimpleNamespace(native_easyeda=True),
                          copper=lambda: {1: 20., 2: 19.}, conns=connections, rebuild_barrier=lambda: None)
    ctx.late = lambda: Context.late(ctx)
    ctx.native_search_expired = lambda: Context.native_search_expired(ctx)
    attempts = []
    monkeypatch.setattr(ripup, "ordered", lambda ctx, wires, key: sorted(wires, key=key))

    def attempt(ctx, conn, *_):
        attempts.append(conn.wire_id)
        now[0] = 5.
        return True

    monkeypatch.setattr(ripup, "_replan", attempt)
    assert ripup.refine(ctx) == 1
    assert attempts == [1]


def test_five_unchanged_or_ten_changing_rounds_and_only_local_progress():
    stalls = Stalls()
    connections = {w: Connection(w, w, w, w+1) for w in (1, 3, 5)}
    locations = {1: (10, 10), 3: (30, 30), 5: (100, 100)}
    ctx = SimpleNamespace(conns=connections, pad_centre=lambda w: locations[w if w in locations else w-1],
                          unrouted={1, 3}, options=Options(), _regional_hints={})
    for at in range(10):
        ctx._regional_hints[3] = regional.Blockage(0, (30, 30+at), ())
        stalls.step(ctx, {5} if at >= 2 else set())
        assert (1 in stalls.due(ctx.options)) == (at >= 4)
        assert (3 in stalls.due(ctx.options)) == (at == 9)
    ctx._regional_hints[5] = regional.Blockage(0, (10, 10), ())
    stalls.step(ctx, set())
    stalls.step(ctx, {5})
    assert 1 not in stalls.due(ctx.options)


def test_native_collar_has_one_exit_and_other_nets_pay_only_if_they_fill_it():
    tri_e = np.array([[0, 1, 2], [1, 3, 4], [2, 5, 6]], dtype=np.int64)
    edge_t = np.array([[0, -1], [0, 1], [0, 2], [1, -1], [1, -1], [2, -1], [2, -1]], dtype=np.int64)
    kinds = np.array([2, 0, 0, 1, 1, 1, 1], dtype=np.int64)
    coords = np.array([[.1, 0], [2, 0], [-2, 0]], dtype=float)
    assert _core.regional_exit_gates(tri_e, edge_t, kinds, coords, np.array([4., 1., 0., 0., 0., 0., 0.]),
                                     [(4, (0., 0.), 1., 1., [0])]) == [(4, [1])]
    pmap = SimpleNamespace(num_edges=2, edge_kind_list=[2, 0], edge_mid_list=[(0, 0), (1, 0)], pitch=.4)
    state = SimpleNamespace(fits=lambda gate, weight: weight <= 1)
    ctx = SimpleNamespace(layers=[SimpleNamespace(pmap=pmap, state=state)], unrouted={8},
                          _escape_gates={(0, 1): [(3, {8}, (1, 0), 1)]})
    assert not escape.penalties(ctx, Connection(8, 3, 10, 11, weight=1))
    assert escape.penalties(ctx, Connection(9, 7, 10, 11, weight=1)) == {0: {1: 6.4}}
    ctx.unrouted.clear()
    assert not escape.penalties(ctx, Connection(9, 7, 10, 11, weight=1))


def test_long_connection_uses_a_midboard_window_and_completes_in_bom_approaches():
    board = Board.rectangle(45, 10, Rules(trace_width=.2, clearance=.3, electrical_clearance=.1),
                            layers=["top", "bottom"])
    board.native_easyeda = board.allow_empty_layers = True
    board.net_names = {0: "S", 1: "FIXED"}
    board.pads = [Pad.circle(i, x, 5, .26, 0, layers=frozenset({0})) for i, x in enumerate((5, 40))]
    board.obstacles = [Obstacle(box(22.3, 0, 22.7, 4.70), net_id=1),
                       Obstacle(box(22.3, 5.30, 22.7, 10), net_id=1)]
    settings = Settings(require_good_dfm=False, relaxamento_congestionado=True, fabrication_profile="original")
    policy = LocalRules.for_board(settings, board)
    board._local_rules = policy
    ctx = Context(board, _layers(board, 1, "rust"), [(0, 0, 1)],
                  options=Options(vias=False, demand=False, local_rules=policy, regional_recovery=True))
    ctx._regional_hints = {}
    ctx.conns[1].fails = 5
    assert find(ctx, ctx.conns[1], mode="relaxed") is None
    hint = ctx._regional_hints[1]
    assert 16 < hint.point[0] < 24
    base = _draft(ctx, {}, [], {})
    choice = regional.choose(ctx, base)
    assert choice is not None and len(choice) == 4
    patch, candidate = regional.try_region(ctx, base, choice, lambda: None)
    assert patch.details["long_connection"] == 1
    assert patch.details["level"] == "25%"
    assert connection_counts(verified_connectivity(candidate)) == (1, 1)
    design = Design("native", board, net_ids={"S": 0, "FIXED": 1})
    assert assess_result(design, candidate, settings, (.30, .20))[0].ok


def test_generated_via_moves_once_and_preserves_its_incident_tracks():
    board = Board.rectangle(20, 15, Rules(trace_width=.2, clearance=.2), layers=["a", "b"])
    board.net_names = {0: "target", 1: "existing"}
    board.native_easyeda = True
    board.pads = [Pad.circle(i, *pt, .25, net, layers=frozenset({li})) for i, pt, net, li in
                  ((0, (3, 5), 0, 0), (1, (17, 5), 0, 0), (2, (10, 1), 1, 0), (3, (10, 9), 1, 1))]
    via = replace(Pad.circle(4, 10, 5, .25, 1, is_via=True), drill=.22)
    base = Result(board, [], {}, {3: [(10, 1), (10, 5)], 4: [(10, 5), (10, 9)]},
                  {3: 1, 4: 1}, {3: 0, 4: 1}, [], [1], [via], wire_pads={3: (2, 4), 4: (4, 3)})
    target = Connection(1, 0, 0, 1)
    site = SimpleNamespace(active=True, keep=False)
    ctx = SimpleNamespace(layers=[SimpleNamespace(pmap=SimpleNamespace(sites={4: site}))],
                          conns={1: target, 2: Connection(2, 1, 2, 3), 3: Connection(3, 1, 2, 4, parent=2),
                                 4: Connection(4, 1, 4, 3, parent=2)},
                          options=Options(vias=False, demand=False), params=CostParams(max_vias=0),
                          next_pad=5, next_wire=5)
    guide = LineString([(3, 5), (17, 5)])
    move = regional.via_move(ctx, base, target, guide, box(7, 3, 13, 7))
    assert move is not None and move.via.pad_id == 4 and move.via.drill == .22
    assert move.roots == {2} and move.removed == {3, 4}
    assert move.tracks[0][2][-1] == move.tracks[1][2][0] == move.via.centre
    assert move.tracks[0][2][0] == (10, 1) and move.tracks[1][2][-1] == (10, 9)
    choices = regional.proposals(ctx, base, (1, (1, 2, 19, 8), []), lambda: None)
    _, _ = next(choices)  # Keep the ordinary route first if it is independently accepted.
    patch, candidate = next(choices)
    assert patch.details["moved_via"] == 4 and patch.details["level"] == "Good"
    assert [p.pad_id for p in candidate.vias] == [4]
    assert regional.improves(verified_connectivity(base), verified_connectivity(candidate))
    design = Design("native", board, net_ids={"target": 0, "existing": 1})
    assert assess_result(design, candidate, Settings(fabrication_profile="original"), (.2, .2))[0].ok
    site.keep = True
    assert regional.via_move(ctx, base, target, guide, box(7, 3, 13, 7)) is None


def test_alternate_plane_landing_uses_the_island_joined_to_the_target(monkeypatch):
    from weaveengine.plan import islands

    board = Board.rectangle(16, 12, Rules(.2, .2), layers=["top", "bottom"])
    board.plane_nets = {0}
    board.pads = [Pad.circle(0, 2., 4., .2, 0, layers=frozenset({0})),
                  Pad.circle(1, 12., 4., .2, 0, layers=frozenset({1}))]
    base = SimpleNamespace(board=board)
    conn = Connection(1, 0, 0, 1)
    able = box(8, 3, 13, 6)

    def measure(_, *, access):
        access["islands"] = [(0, 1, able, {1}), (0, 0, box(4, 3, 7, 8), {9}),
                             (0, 0, box(2, 3, 7, 8), {0, 1})]

    monkeypatch.setattr(islands, "analyze", measure)
    (source, anchor), = regional._plane_landings(base, conn, box(1, 1, 14, 8), 20, lambda: None)
    assert source == 0 and anchor.pad_id == 20 and anchor.layers == {1}
    assert able.covers(anchor.shape)
