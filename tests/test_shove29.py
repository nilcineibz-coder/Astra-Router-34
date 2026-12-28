"""Model 29. A local opening with one signal and two occupied, parallel lanes."""
from copy import deepcopy
from types import SimpleNamespace

import pytest
from shapely.geometry import LineString, box

from weaveengine.board import Board, Obstacle, Pad, Rules
from weaveengine.execution import connection_counts, verified_connectivity
from weaveengine.fabrication import assess_result
from weaveengine.io.dsn import Design
from weaveengine.plan import regional, shove29
from weaveengine.plan.context import Connection, Options
from weaveengine.router import Result
from weaveengine.settings import Settings
from weaveengine.topo.costs import CostParams


def _window():
    board = Board.rectangle(20., 10., Rules(.2, .2), layers=["front", "back"])
    board.native_easyeda = board.allow_empty_layers = True
    board.net_names = {0: "signal", 1: "laneA", 2: "laneB", 3: "fixed"}
    # The free space above this obstacle is 0.54 mm. The target requires
    # 0.60 mm with both clearances. The two lanes only have 0.04 mm to spare.
    board.obstacles = [Obstacle(box(9.92, 0., 10.08, 4.46), net_id=3)]
    ends = [((6., 4.4), (14., 4.4)), ((1., 5.1), (19., 5.1)), ((1., 5.54), (19., 5.54))]
    conns = {}
    for net, pair in enumerate(ends):
        pins = 2 * net, 2 * net + 1
        for pid, point in zip(pins, pair):
            board.pads.append(Pad.circle(pid, *point, .11 if net else .21, net, layers=frozenset({0})))
        conns[net+1] = Connection(net+1, net, *pins, layer=0 if net else None)
    base = Result(board, [], conns, {2: list(ends[1]), 3: list(ends[2])}, {2: 1, 3: 2},
                  {2: 0, 3: 0}, [], [1], wire_pads={2: (2, 3), 3: (4, 5)})
    ctx = SimpleNamespace(conns=conns, layers=[], work_metrics={}, events=None,
                          options=Options(vias=False, demand=False, regional_recovery=True,
                                          geometria_incremental=True),
                          next_pad=6, next_wire=4, params=CostParams(max_vias=0),
                          variant=0, rounds=1, regional_patches=())
    # Both occupied lanes cross the entire local window. The solver cannot
    # bypass either one around its pad or escape onto the back layer.
    area = box(3., 2., 17., 8.)
    guide = LineString([ends[0][0], (9.8, 5.), (10.2, 5.), ends[0][1]])
    return ctx, base, guide, area


def _moves(ctx, base, guide, area):
    return list(shove29.moves(ctx, base, ctx.conns[1], guide, area, {2}, 0, lambda: None))


def test_cascade_preserves_endpoints_and_does_not_modify_live_copper():
    ctx, base, guide, area = _window()
    before = deepcopy(base.polylines)
    moves = _moves(ctx, base, guide, area)
    cascades = [m for m in moves if m.details["shove29"] == "cascade"]
    assert cascades
    for move in cascades:
        assert move.via is None and move.roots == move.removed == {2, 3}
        assert move.details["shove29_count"] == len(move.tracks) == 2
        assert {net for net, *_ in move.tracks} == {1, 2}
        for net, layer, points, ends in move.tracks:
            original = before[net+1]
            assert layer == 0 and ends == base.wire_pads[net+1]
            assert (points[0], points[-1]) == tuple(original)
            assert LineString(points).is_simple and not LineString(points).equals(LineString(original))
    assert base.polylines == before
    assert base.unrouted == [1] and set(base.wire_layer) == {2, 3}
    assert not ctx.conns[1].routed and ctx.conns[2].routed and ctx.conns[3].routed


@pytest.mark.parametrize("protected", [
    {"fanout_wires": [2]},
    {"priority_fanout": [{"stub": 2}]},
    {"regional_wires": [2]},
    {"local_necks": {2: {"width_mm": .2}}},
    {"humanization_widths": {2: .2}},
])
def test_protected_traces_never_move(protected):
    ctx, base, guide, area = _window()
    base.stats.update(protected)
    for move in _moves(ctx, base, guide, area):
        assert 2 not in move.removed and 2 not in move.roots
        assert all(net != 1 for net, *_ in move.tracks)


def test_cascade_opens_a_real_route_without_relaxing_the_rules():
    ctx, base, guide, area = _window()
    before = verified_connectivity(base)
    assert connection_counts(before) == (2, 3)
    check = lambda: None
    assert regional._solve(ctx, base, [1], set(), {}, area, 0, check) is None
    for move in _moves(ctx, base, guide, area):
        if move.details["shove29"] != "cascade":
            continue
        patch = regional._solve(ctx, base, [1], move.removed, {}, area, 0, check, move=move)
        if patch is None:
            continue
        assert patch.roots == {1, 2, 3} and not patch.vias and not patch.zones
        result = deepcopy(base)
        for wire in move.removed:
            for mapping in (result.polylines, result.wire_net, result.wire_layer, result.wire_pads):
                del mapping[wire]
        regional.output(result, (patch,))
        after = verified_connectivity(result)
        assert regional.improves(before, after) and connection_counts(after) == (3, 3)
        design = Design("native", base.board, net_ids={name: i for i, name in base.board.net_names.items()})
        assert assess_result(design, result, Settings(fabrication_profile="original"), (.2, .2))[0].ok
        assert base.unrouted == [1] and verified_connectivity(base) == before
        return
    pytest.fail("The local solver failed to use the opening made by the cascade")


def test_via_and_bundle_with_protected_incident_tracks():
    ctx, base, guide, area = _window()
    via = Pad.circle(9,10.,4.74,.18,4,is_via=True)
    incident = ((4,1,((10.,4.74),(12.,3.)),(9,11)),)
    moved = regional.ViaMove(via,frozenset({7}),frozenset({8}),incident)
    options = list(shove29.moves(ctx,base,ctx.conns[1],guide,area,{2},0,lambda:None,moved))
    assert options
    for move in options:
        assert move.details["shove29"]=="via_bus" and move.via.pad_id==9
        assert move.tracks[0]==incident[0] and 7 in move.roots and 8 in move.removed
        assert all(LineString(points).distance(via.shape) >= .3 - 1e-8
                   for net,layer,points,_ in move.tracks if layer==0)
    ctx._shove29_origin=({2:0,3:0},{})
    assert not list(shove29.moves(ctx,base,ctx.conns[1],guide,area,{2},0,lambda:None,moved))


def test_proposals_try_shove_before_tearing_up_and_can_be_rejected():
    ctx,base,guide,area=_window()
    before=deepcopy(base.polylines)
    ctx._regional_hints={1:regional.Blockage(0,(10.,5.),tuple(guide.coords),(2,),0.,None)}
    attempts=[]
    ctx.events=attempts.append
    found = next(regional.proposals(ctx,base,(1,area.bounds,[]),lambda:None))
    patch, result=found
    assert patch.details["shove29"]=="cascade"
    assert result.stats["_shove29_trial"]["shove29_contact"]==(0,0,1)
    assert base.polylines==before and base.unrouted==[1]
    assert any(a["action"]=="window_ok" for a in attempts if a["type"]=="shove29")
    assert connection_counts(verified_connectivity(result))==(3,3)
    assert not (set(result.polylines) & {2,3})


def test_replayed_shove_keeps_old_checkpoint_and_roundtrips_new_map():
    from weaveengine.router import _layers,_draft,_realize,_adopt
    from weaveengine.plan.context import Context
    from weaveengine.plan.path import find,place
    from time import monotonic
    context, base, guide, area = _window()
    board=base.board
    for i,x in enumerate((6.,14.)):
        board.pads[i]=Pad.circle(i,x,4.65,.11,0,layers=frozenset({0}))
    def new_context():
        live=Context(board,_layers(board,1,"rust"),[(0,0,1),(1,2,3),(2,4,5)],
                     options=context.options,workers=1)
        live.resume_maps=[]
        live.variant=0
        live.route_started=monotonic()
        return live
    ctx=new_context()
    for wire in (2,3):
        conn=ctx.conns[wire]
        assert place(ctx,conn,find(ctx,conn,hard_cap=True),hard_cap=True)
    old=_draft(ctx,*_realize(ctx))
    assert set(ctx.unrouted)=={1}
    trial=shove29.retry(ctx,old,ctx.conns[1],lambda:None)
    assert trial is not None
    assert set(ctx.unrouted)=={1} and ctx.conns[2].routed and ctx.conns[3].routed
    assert connection_counts(verified_connectivity(old))==(2,3)
    assert connection_counts(verified_connectivity(trial))==(3,3)
    assert trial.stats["_shove29_trial"]["shove29_source"]=="checkpoint"
    other=new_context()
    _adopt(other,trial.kept)
    reproduced=_draft(other,*_realize(other))
    assert reproduced.polylines==trial.polylines
    assert not other.unrouted

