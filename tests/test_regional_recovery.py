import pytest
from shapely.geometry import LineString, box

from weaveengine.board import Board, Obstacle, Pad, Rules
from weaveengine.execution import connection_counts, verified_connectivity
from weaveengine.fabrication import assess_result
from weaveengine.io.dsn import Design
from weaveengine.plan.context import Connection, Context, Options
from weaveengine.plan.local_rules import LocalRules
from weaveengine.plan.path import find
from weaveengine.plan.regional import boundary_cut, choose, gates_available, improves, install, try_region
from weaveengine.router import _draft, _layers
from weaveengine.settings import Settings


def corridor(copper_layers, electrical=0.10):
    names = [f"Cobre-{i}" for i in range(copper_layers)]
    board = Board.rectangle(15, 10, Rules(trace_width=.2, clearance=.3, edge_clearance=.2,
                                          electrical_clearance=electrical), layers=names)
    board.native_easyeda = True
    board.allow_empty_layers = True
    board.net_names = {0: "S", 1: "FIXED"}
    board.pads = [Pad.circle(0, 5, 5, .26, 0, layers=frozenset({0})),
                  Pad.circle(1, 10, 5, .26, 0, layers=frozenset({0}))]
    board.obstacles = [Obstacle(box(7.3, 0, 7.7, 4.70), net_id=1),
                       Obstacle(box(7.3, 5.30, 7.7, 10), net_id=1)]
    settings = Settings(require_good_dfm=False, relaxamento_congestionado=True, recuperacao_local=True,
                        fabrication_profile="original")
    policy = LocalRules.for_board(settings, board)
    board._local_rules = policy
    return board, settings, policy


@pytest.mark.parametrize("layers", [2, 4, 6])
def test_rebuild_opens_a_legal_corridor_and_commits_to_live_state(layers):
    board, settings, policy = corridor(layers)
    ctx = Context(board, _layers(board, 1, "rust"), [(0, 0, 1)],
                  options=Options(vias=False, demand=False, local_rules=policy, regional_recovery=True))
    ctx.conns[1].fails = 3
    assert find(ctx, ctx.conns[1], hard_cap=True) is None
    saved = ctx.snapshot(portable=True)
    baseline = _draft(ctx, {}, [], {})
    patch, proposed = try_region(ctx, baseline, choose(ctx, baseline), lambda: None)
    assert patch.details["level"] == "25%"
    assert ctx.unrouted == {1}
    assert connection_counts(verified_connectivity(proposed)) == (1, 1)
    design = Design("native", board, net_ids={"S": 0, "FIXED": 1})
    assert assess_result(design, proposed, settings, (.30, .20))[0].ok
    install(ctx, patch)
    assert ctx.unrouted == set()
    assert not gates_available(ctx.layers[0].pmap).all()
    admitted = ctx.snapshot(portable=True)
    assert _draft(ctx, {}, [], {}).polylines == proposed.polylines
    ctx.restore(saved)
    assert ctx.unrouted == {1} and not hasattr(ctx.layers[0].pmap, "_regional_obstacles")
    ctx.restore(admitted)
    assert ctx.unrouted == set() and _draft(ctx, {}, [], {}).polylines == proposed.polylines


def test_electrical_floor_rejects_a_corridor_without_touching_live_state():
    board, settings, policy = corridor(2, electrical=.30)
    assert settings.recuperacao_local and not Settings().recuperacao_local
    ctx = Context(board, _layers(board, 1, "rust"), [(0, 0, 1)],
                  options=Options(vias=False, demand=False, local_rules=policy, regional_recovery=True))
    ctx.conns[1].dead = True
    baseline = _draft(ctx, {}, [], {})
    assert try_region(ctx, baseline, choose(ctx, baseline), lambda: None) is None
    assert ctx.unrouted == {1} and not baseline.polylines


def test_boundary_anchors_keep_the_copper_outside_the_window():
    route = [(0, 3), (2, 4), (4, 4), (6, 4), (8, 3)]
    conn = Connection(17, 1, 5, 8, layer=0)
    window = box(3, 2, 7, 5)
    cut = boundary_cut(route, conn, window, .2, .45, 50)
    assert [pad.pad_id for pad in cut.pins] == [50, 51]
    assert cut.outside[0][3] == (5, 50) and cut.outside[1][3] == (51, 8)
    assert LineString(cut.outside[0][2]).equals_exact(LineString([(0, 3), (2, 4), (3.45, 4)]), 1e-9)
    assert cut.outside[1][2][-1] == route[-1]
    assert all(window.contains(pad.shape) for pad in cut.pins)


def test_gain_must_preserve_existing_connections():
    before = {1: [{1, 2}, {3}, {4}], 2: [{5}, {6}, {7}]}
    assert improves(before, {1: [{1, 2}, {3, 4}], 2: [{5}, {6}, {7}]})
    assert not improves(before, {1: [{1}, {2}, {3, 4}], 2: [{5, 6, 7}]})


def test_later_physical_repair_keeps_the_accepted_regional_trace():
    from weaveengine.physical import repair
    from weaveengine.router import Result

    board = Board.rectangle(15, 10, Rules(trace_width=.2, clearance=.2), layers=["top", "bottom"])
    board.native_easyeda = True
    board.net_names = {0: "LOCAL", 1: "NEW"}
    board.pads = [Pad.circle(pad, *point, .25, net, layers=frozenset({0}))
                  for pad, point, net in ((0, (2, 5), 0), (1, (12, 5), 0), (2, (7, 2), 1), (3, (7, 8), 1))]
    design = Design("native", board, net_ids={"LOCAL": 0, "NEW": 1})
    result = Result(board, [], {}, {1: [(2, 5), (12, 5)], 2: [(7, 2), (7, 8)]},
                    {1: 0, 2: 1}, {1: 0, 2: 0}, [], [], stats={"regional_wires": [1]})
    settings = Settings(fabrication_profile="original")

    def audit(item):
        return assess_result(design, item, settings, (.2, .3))

    result.stats["regional_wires"] = [1, 2]
    assert not repair(result, audit, lambda: True)[0].ok
    assert set(result.polylines) == {1, 2}
    result.stats["regional_wires"] = [1]
    measured, _ = repair(result, audit, lambda: True)
    assert measured.ok and set(result.polylines) == {1}


def test_peer_waits_for_the_regional_lease_to_be_released(monkeypatch):
    from threading import Event
    from types import SimpleNamespace

    from weaveengine import bounded

    observer = bounded.SearchObserver(None, Event(), None, 0, 0)
    pid = bounded.os.getpid()
    pause = (pid + 1, bounded.time.monotonic() + 10)
    runtime = SimpleNamespace(commands={"regional_pause": pause})
    token = ("regional_paused", pid)

    def release(_):
        assert runtime.commands[token] == pause
        runtime.commands.pop("regional_pause")

    monkeypatch.setattr(bounded.time, "sleep", release)
    observer._wait_for_region(runtime)
    assert not runtime.commands


def test_path_thread_cannot_acknowledge_the_pause_for_the_variant(monkeypatch):
    from threading import Event, Thread, current_thread, main_thread
    from types import SimpleNamespace

    from weaveengine.bounded import SearchObserver

    observer = SearchObserver(None, Event(), None, 0, 0)
    observer.runtime = SimpleNamespace(commands={})
    observer.regional_recovery = True
    acknowledged = []
    monkeypatch.setattr(observer, "_wait_for_region", lambda _: acknowledged.append(current_thread()))
    path = Thread(target=observer.check)
    path.start()
    path.join()
    assert not acknowledged
    observer.next_safety_poll = 0
    observer.check()
    assert acknowledged == [main_thread()]


@pytest.mark.parametrize("accept", [True, False])
def test_only_a_parent_validated_exchange_survives_negotiation(accept):
    from weaveengine.bounded import route_bounded
    from weaveengine.execution import RunControl, RunLimits
    from weaveengine.topo.costs import CostParams

    board, settings, policy = corridor(2)
    design = Design("native", board, net_ids={"S": 0, "FIXED": 1})
    options = Options(local_rules=policy, regional_recovery=True, core_backend="rust",
                      regional_same_rounds=2, regional_changed_rounds=4,
                      vias=False, narrow=False, demand=False, global_selection=False,
                      fanout=False, smooth=False, refine=False)
    checks = []
    def audit(candidate):
        physical = assess_result(design, candidate, settings, (.30, .20))[0].ok
        if candidate.stats.get("_regional_trial"):
            checks.append(physical)
            return physical and accept
        return physical

    result = route_bounded(board, RunControl(RunLimits(45, 0, 0)), audit,
                           options=options, params=CostParams(max_rounds=4), workers=2)
    assert checks and all(checks)
    assert result.stats["routed"] == int(accept)
    if accept:
        assert result.kept["snapshot"]["regional_patches"]
        assert not result.unrouted and not result.violations
    else:
        assert not result.polylines and not result.stats.get("regional_patches")
