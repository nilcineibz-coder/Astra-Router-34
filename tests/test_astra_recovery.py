from types import SimpleNamespace as NS

import pytest
from shapely.geometry import box, LineString, Point

from weaveengine.board import Board, Pad, Obstacle, Rules
from weaveengine.plan.context import Connection
from weaveengine.plan import ripup, pressure
from weaveengine.plan.local_rules import ZoneTracker
from weaveengine.plan.fanout import fanout
from weaveengine.plan.islands import analyze
from weaveengine.router import Result
from weaveengine.settings import Settings
from weaveengine.resume import stamp_resume, verify_resume

core = pytest.importorskip("weaveengine._core")


def test_legacy_and_new_options(tmp_path):
    names = ("relaxamento_regional", "ganho_liquido", "proteger_planos", "saidas_alternativas")
    f = tmp_path / "board.json"
    f.write_text("{}")
    old = Settings.load(f)
    assert not any(getattr(old, k) for k in names)
    state = stamp_resume({}, None, f, old)
    for k in names:
        state["resume_settings"].pop(k)
    verify_resume(f, old, state)
    for k in names:
        setattr(old, k, True)
    with pytest.raises(ValueError):
        verify_resume(f, old, state)
    old.save(f)
    assert all(getattr(Settings.load(f).options(), k) for k in names)


def test_bent_exit_connects_without_crossing_keepout():
    b = Board.rectangle(10, 10, Rules(.15, .12, via_diameter=.4, via_drill=.2), layers=["A", "B"])
    b.native_easyeda = b.estimated_planes = True
    b.plane_nets = {0}
    b.net_names = {0: "Supply"}
    b.pads = [Pad.circle(1, 3, 4, .18, 0, "src", frozenset({0})),
              Pad.circle(2, 4.6, 4, .08, 0, "dst", frozenset({1}))]
    b.pours = [(0, 1, Point(4.6, 4).buffer(.27))]
    obstacle = box(3.68, 3.7, 3.92, 4.3)
    b.obstacles = [Obstacle(obstacle, -2, frozenset({0}))]
    assert len(fanout(b, {}, {}, {}, priority=True, reach=2.6)[2]) == 1
    b._alternate_exits = True
    vias, stubs, left = fanout(b, {}, {}, {}, priority=True, reach=2.6)
    assert not left and len(vias) == len(stubs) == 1
    line = LineString(stubs[0][2])
    assert line.length <= 2.6 and not line.buffer(.075).intersects(obstacle)
    result = Result(b, [], {}, {1: stubs[0][2]}, {1: 0}, {1: 0}, [], [], vias)
    assert analyze(result)[1]["plane_valid"] == 1
    b.no_via = [b.outline]
    assert not fanout(b, {}, {}, {}, priority=True, reach=2.6)[0]


def test_no_via_reaches_live_pad():
    b = Board.rectangle(10, 10, Rules(.15, .12, via_diameter=.4, via_drill=.2), layers=["A", "B"])
    b.native_easyeda = b.estimated_planes = True
    b.plane_nets = {0}
    b.net_names = {0: "Supply"}
    b.pads = [Pad.circle(1, 3, 4, .18, 0, "src", frozenset({0})),
              Pad.circle(2, 4.6, 4, .24, 0, "dst", frozenset({0}))]
    b.pours = [(0, 0, box(4.75, 3.5, 6, 4.5))]
    b.no_via = [b.outline]
    b.obstacles = [Obstacle(box(3.68, 3.7, 3.92, 4.3), -2, frozenset({0}))]
    assert fanout(b, {}, {}, {}, priority=True, reach=2.05)[2]
    b._alternate_exits = True
    vias, stubs, left = fanout(b, {}, {}, {}, priority=True, reach=2.05)
    assert not left and not vias and len(stubs) == 1
    result = Result(b, [], {}, {1: stubs[0][2]}, {1: 0}, {1: 0}, [], [], vias)
    assert analyze(result)[1]["plane_valid"] == 1


def test_bridge_layer_and_net():
    copper = box(0, 0, 4, 4).union(box(4, 1.9, 6, 2.1)).union(box(6, 0, 10, 4))
    bridges = core.plane_bridges([(2, 4, copper, 2), (2, 3, copper, 0)], .4)
    assert len(bridges) == 1
    ctx = NS(board=NS(_bridges=bridges, rules=Rules()))
    pts = [(5, 2), (2, 2)]
    assert not pressure.bridge_prices(ctx, 2, 4, pts)
    assert not pressure.bridge_prices(ctx, 1, 3, pts)
    assert set(pressure.bridge_prices(ctx, 1, 4, pts)) == {0}
    assert set(pressure.bridge_prices(ctx, 1, None, pts)) == {0}


def test_stalled_pad_with_no_root(monkeypatch):
    b = Board.rectangle(10, 10, Rules(), layers=["Top", "Bot"])
    b._regional_auto = True
    b.pads = [Pad.circle(i, i, i, .2, 1, layers=frozenset({0})) for i in (1, 8)]
    t = ZoneTracker(NS(maximum=2, stall_limit=6, neck_reach=1), {1, 8})
    runtime = NS(commands={})
    ctx = NS(board=b, search_observer=NS(runtime=runtime), variant=0, unrouted=set(),
             layers=[NS(index=0, state=NS(overflowed_gates=lambda: []))], events=None)
    monkeypatch.setattr(t, "_capacity", lambda ctx: None)
    monkeypatch.setattr(t, "update_free_space", lambda ctx: None)
    for _ in range(4):
        assert not t.round_finished(ctx)
    runtime.commands["region_contacts", 0] = {8}
    assert t.round_finished(ctx) and t.fanout_pending
    assert [(z.reason, z.level) for z in b._local_zones] == [("pad:1", 1)]
    for _ in range(12):
        t.round_finished(ctx)
    assert [z.level for z in b._local_zones] == [2]


@pytest.mark.parametrize("fail", [False, True])
def test_exchange_and_rollback(monkeypatch, fail):
    targets, owners = core.exchange_batches([(i, [5, 6]) for i in range(5)])[0]
    ctx = NS(unrouted=set(targets), options=NS(search_expansions=50), search_observer=None,
             conns={i: Connection(i, i, i, i+1) for i in range(7)}, work_metrics={},
             rebuild_barrier=lambda: None, late=lambda: False)
    ctx.violations = lambda: len(ctx.unrouted)
    ctx.snapshot = lambda: set(ctx.unrouted)
    ctx.restore = lambda saved: setattr(ctx, "unrouted", saved)
    ctx.rip = ctx.unrouted.add
    monkeypatch.setattr(ripup, "find", lambda *a, **kw: True)
    def place(ctx, c, p, **kw):
        if fail and c.wire_id == 6:
            c.fails += 1
            return False
        ctx.unrouted.remove(c.wire_id)
        return True
    monkeypatch.setattr(ripup, "place", place)
    assert ripup._exchange(ctx, targets, owners, joint=True) == (not fail)
    assert ctx.unrouted == (set(targets) if fail else set()) and ctx.conns[6].fails == 0


@pytest.mark.parametrize("backend", ["rust", "python"])
def test_route_and_resume_all_switches(backend):
    from tests.test_congestion_detour_board import throat_board
    from weaveengine.plan.local_rules import LocalRules
    from weaveengine.router import route_board
    from weaveengine.execution import connection_counts, verified_connectivity
    b = throat_board(True)
    settings = Settings(core_backend=backend, workers=1, proteger_planos=True, ganho_liquido=True,
                        saidas_alternativas=True, relaxamento_regional=True, fabrication_profile="jlcpcb")
    options = settings.options()
    options.local_rules = LocalRules.for_board(settings, b)
    options.refine = options.smooth = options.teardrops = False
    args = dict(options=options, workers=1, cost_overrides={"max_rounds": 6})
    r = route_board(b, **args)
    assert not r.violations and "region_history" in r.kept
    assert connection_counts(verified_connectivity(r)) == (2, 2)
    resumed = route_board(b, resume=r.kept, **args)
    assert not resumed.violations and resumed.polylines == r.polylines
