from types import SimpleNamespace

import pytest
from shapely.geometry import LineString, Point, box

from tests.test_easyeda_orphans import plane_board, route
from weaveengine.board import Board, Component, Pad, Rules
from weaveengine.physical import _culprits
from weaveengine.plan.commit import _commit_order
from weaveengine.plan.fanout import fanout
from weaveengine.plan.orphans import prepare
from weaveengine.settings import Settings


def test_priority_stub_starts_at_pad_edge_and_shares_via():
    board = plane_board([(5, 5, 0), (5.8, 5, 0)], [(1, box(2, 2, 10, 10))])
    board.native_easyeda = True
    audit = []
    vias, stubs, missing = fanout(board, {}, {}, {}, priority=True, audit=audit)
    assert len(vias) == 1 and len(stubs) == 2 and not missing
    assert {row["reason"] for row in audit} == {"fixed_via", "shared"}
    for pad, (_, _, points) in zip(board.pads, stubs):
        assert points[0] != pad.centre and pad.shape.covers(LineString(points).interpolate(0))
        assert points[-1] == pytest.approx(vias[0].centre)


def test_fine_pitch_footprint_staggers_dogbones():
    board = Board(box(0, 0, 20, 20), Rules(.17, .17, via_diameter=.44), layers=["Top", "Bottom"])
    board.native_easyeda = board.estimated_planes = True
    board.plane_nets = {0, 1, 2}
    for i in range(3):
        x = 9.5 + 0.5 * i
        board.pads.append(Pad(i, i, box(x - .12, 9.4, x + .12, 10.6), layers=frozenset({0})))
        board.pours.append((i, 1, Point(x, 10.87 + (i % 2) * .45).buffer(.28)))
    board.components = [Component("U", x=10, y=9, pads=[0, 1, 2])]
    audit = []
    vias, stubs, missing = fanout(board, {}, {}, {}, priority=True, audit=audit)
    assert len(vias) == 3 and not missing
    assert all(r["reason"] == "dogbone" for r in audit)
    assert vias[1].centre[1] > vias[0].centre[1] and vias[1].centre[1] > vias[2].centre[1]
    assert all(stub[2][0] != pad.centre for stub, pad in zip(stubs, board.pads))


def test_fixed_fanout_is_not_a_route_and_repair_prefers_movable_wire(monkeypatch):
    from weaveengine import router

    board = plane_board([(5, 5, 0), (5.8, 5, 0), (17, 5, 1)], [(1, box(2, 2, 9, 9))])
    board.native_easyeda = True
    states = []
    original = router.negotiate

    def negotiate(ctx, *args, **kw):
        plan = ctx.plane_plan
        assert len(plan.vias) == 1 and len(plan.stubs) == 2
        via = plan.vias[0].pad_id
        assert all(via not in l.pmap.sites for l in ctx.layers)
        assert all({c.src, c.dst} != {0, via} and {c.src, c.dst} != {1, via} for c in ctx.conns.values())
        states.append(via)
        return original(ctx, *args, **kw)

    monkeypatch.setattr(router, "negotiate", negotiate)
    result = route(board, fanout_prioritario=True)
    assert states and states[0] in {via.pad_id for via in result.vias}
    for stub in result.stats["fanout_wires"]:
        assert stub in result.polylines
        issue = {"items": [{"kind": "stub", "id": stub}, {"kind": "trace", "id": 8}]}
        assert _culprits([issue], {("stub", stub)}) == [{"kind": "trace", "id": 8}]


def test_fixed_fanout_cannot_be_removed_or_edited_during_finishing():
    from weaveengine.execution import apply_trace_batch, geometry_candidates
    from weaveengine.realize.local_check import LocalCheck

    board = plane_board([(5, 5, 0), (5.8, 5, 0)], [(1, box(2, 2, 9, 9))])
    board.native_easyeda = True
    result = route(board, fanout_prioritario=True)
    local = LocalCheck(result)
    stubs = result.stats["fanout_wires"]
    assert len(stubs) == 2 and len(result.vias) == 1
    changes = {}
    for wire in stubs:
        trace = result.polylines[wire]
        changes[wire] = None
        assert not local.redundant(wire)
        assert not local.allows_trace(wire, trace)
    for candidate in geometry_candidates(result):
        assert candidate.vias == result.vias
        assert all(candidate.polylines[wire] == result.polylines[wire] for wire in stubs)

    def audit(_):
        pytest.fail("A exclusão de um stub fixo não deve chegar à validação")

    retained, reverted = apply_trace_batch(result, changes, audit, lambda: True)
    assert retained is result and not reverted


def test_distant_pad_becomes_priority_trace():
    board = plane_board([(5, 5, 0), (18, 5, 0)], [(0, box(2, 2, 7, 9))])
    board.native_easyeda = True
    _, plan = prepare(board, 2, use_fanout=True, priority=True)
    assert any(row["detail"] == "no_plane_landing" for row in plan.audit if row["pad"] == 1)
    result = route(board, fanout_prioritario=True)
    assert [row["reason"] for row in result.stats["priority_fanout"] if row["pad"] == 1] == ["priority_trace"]
    assert _commit_order(SimpleNamespace(priority_plane_wires={1}, connection_order="arrependimento"),
                         [1, 2], {1: 0, 2: 10}) == [1, 2]




def test_old_configuration_preserves_legacy_modes(tmp_path):
    f = tmp_path / "legacy.json"
    f.write_text("{}", encoding="utf-8")
    old = Settings.load(f)
    assert not old.fanout_prioritario
    assert Settings().fanout_prioritario



def test_compact_rust_checkpoint_roundtrips_and_avoids_empty_gate_lists():
    import pickle
    from tests.conftest import grid_board
    from weaveengine.topo import planar_map
    from weaveengine.topo.search import route
    from weaveengine.topo.state import TopoState

    pmap = planar_map.build(grid_board(n=4), core_backend="rust")
    original = TopoState(pmap)
    found = route(pmap, original, 0, 15)
    assert found
    original.insert(8, found.steps, net=4)
    compact = original.export_compact()
    assert len(pickle.dumps(compact, protocol=5)) < len(pickle.dumps(original.export(), protocol=5))
    restored = TopoState(pmap)
    restored.restore(compact)
    state = restored.export()
    expected = original.export()
    assert state[:3] == expected[:3] and state[4:] == expected[4:]
    assert (state[3] == expected[3]).all()
