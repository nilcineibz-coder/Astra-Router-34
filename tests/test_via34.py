"""Full-map, multilayer clearance tests without touching a real board."""
import pytest
from weaveengine.board import Board, Pad, Rules
from weaveengine.plan.context import Context, Options, Connection
from weaveengine.plan.path import find, place
from weaveengine.realize import drc
from weaveengine.realize.via34 import repair_via
from weaveengine import router

def setup_via(backend):
    board = Board.rectangle(30, 20, Rules(.2, .2), layers=["L1", "L2", "L3"])
    board.native_easyeda = board.allow_empty_layers = True
    board.net_names = {0: "A", 1: "B", 2: "C"}
    board.pads = [Pad.circle(0, 2., 8., .45, 0, layers=frozenset({0})),
                  Pad.circle(1, 27., 12., .45, 0, layers=frozenset({1}))]
    ctx = Context(board, router._layers(board, 1, backend), [(0, 0, 1)],
                  options=Options(demand=False,core_backend=backend), workers=1)
    c = ctx.conns[1]
    assert place(ctx, c, find(ctx,c,hard_cap=True),hard_cap=True)
    pad, = c.sites
    x, y = ctx.pad_centre(pad)
    a, b = c.pieces
    ctx.conns[101] = Connection(101, 1, 91, 92, layer=0)
    via = next(p for p in ctx.board_with_vias().pads if p.pad_id == pad)
    gap = y - via.shape.bounds[1] + board.rules.width(1)/2 + board.rules.apart(via.clearance) - .004
    lines = {a: [(x-1.,y),(x,y)], b:[(x,y),(x+1.,y)],101:[(x-.15,y-gap),(x+.15,y-gap)]}
    nets = {a:0,b:0,101:1}
    return ctx, pad, lines, nets, gap

def check_everywhere(ctx, lines, nets):
    work = ctx.board_with_vias()
    return [issue for l in ctx.layers for issue in drc.check(work,
            {w:p for w,p in lines.items() if ctx.conns[w].layer == l.index},nets,l.index)]

@pytest.mark.parametrize("backend",["rust", "python"])
@pytest.mark.parametrize("blocked", [False, True])
def test_all_layers_or_rollback(backend,blocked):
    ctx,pad,lines,nets,gap = setup_via(backend)
    x,y=ctx.pad_centre(pad)
    if blocked:
        ctx.conns[102] = Connection(102, 2, 93,94, layer=2)
        lines[102]=[(x-.15,y+gap+.005),(x+.15,y+gap+.005)]
        nets[102]=2
    errors = check_everywhere(ctx,lines,nets)
    assert len(errors)==1 and errors[0].kind=="clearance"
    audit={}
    proposal,after=repair_via(ctx, lines, errors,nets,audit,lambda:None)
    assert audit["via34_checked"]
    if blocked:
        assert proposal is lines and after is errors
        assert all(l.pmap.sites[pad].centre==(x,y) for l in ctx.layers)
    else:
        assert not after and not check_everywhere(ctx,proposal,nets)
        point=ctx.pad_centre(pad)
        assert point[1]>y
        a,b=ctx.conns[1].pieces
        assert proposal[a][-1]==proposal[b][0]==point
        assert all(l.pmap.sites[pad].centre==point for l in ctx.layers)
    assert all(l.state.check_invariants() for l in ctx.layers)
