"""Native fanout regression, unrelated to a particular product or reference."""
import pytest
from shapely.geometry import LineString, box
from shapely.affinity import rotate
from weaveengine.board import Board, Pad, Rules
from weaveengine.plan.local_rules import LocalRules
from weaveengine.plan.fanout import fanout
from weaveengine.settings import Settings
from weaveengine._core import adaptive_escape


def fixture(n, angle, minimum=.23):
    rules = Rules(.48, .19, via_diameter=.62, via_drill=.3, escape_widths={7: minimum})
    board = Board.rectangle(15, 15, rules, layers=[f"L{i}" for i in range(n)])
    board.native_easyeda = board.estimated_planes = True
    board.plane_nets = {7}
    board.net_names = {7: "Supply_A", 8: "Sense"}
    board.pours = [(7, n - 1, box(1, 1, 14, 14))]
    for i, dy in enumerate([0, -.5, .5]):
        shape = rotate(box(6.35, 6.82+dy, 7.65, 7.18+dy), angle, origin=(7, 7))
        board.pads.append(Pad(i, 8 if dy else 7, shape, str(i), frozenset({0})))
    board.pads.append(Pad.circle(3, 2, 2, .3, 7, layers=frozenset({n-1})))
    return board


@pytest.mark.parametrize("layers,angle", [(2, 0), (4, 90), (6, 32)])
def test_escape_and_joint_assignment(layers, angle):
    b = fixture(layers, angle)
    pads = [p.shape.wkb for p in b.pads]
    policy = LocalRules.for_board(Settings(), b)
    audit = []
    vias, stubs, pending = fanout(b, {}, {}, {}, reach=1., priority=True, audit=audit, local_rules=policy)
    assert not pending and len(vias) == 1
    assert pads == [p.shape.wkb for p in b.pads]
    row = next(a for a in audit if a["pad"] == 0)
    width = row["neck"]["width_mm"]
    assert .23 <= width < .48
    stroke = LineString(stubs[row["stub"]][2]).buffer(width/2)
    assert stroke.intersection(b.pads[0].shape).area > 0
    assert all(stroke.distance(p.shape) >= .189 for p in b.pads[1:3])


def test_net_floor_and_no_permission():
    b = fixture(2, 0, .39)
    for policy in [None, LocalRules.for_board(Settings(), b)]:
        vias, stubs, left = fanout(b, {}, {}, {}, reach=.75, priority=True, audit=[], local_rules=policy)
        assert not stubs and not vias and left


def test_recovery_and_angled_exit():
    rect = [(-1., -.17), (1., -.17), (1., .17), (-1., .17)]
    options = adaptive_escape(rect, .2, .45, 2., .3, .05, .05,
        lambda x, y: x > 2.5 and y > .1,
        lambda path, w, contact: w <= .27 if contact else True)
    assert options and options[0][0] == .27 and len(options[0][1]) == 3
    options = adaptive_escape(rect, .2, .45, 2., .3, .05, .05,
        lambda x, y: x > 2.5, lambda path, w, contact: w <= .27 if contact else True)
    _, narrow, full = options[0]
    assert full and narrow[-1] == full[0]

def test_when_current_requires_wider_trace_escape_is_refused():
    b = fixture(2, 0)
    policy = LocalRules.for_board(Settings(relaxamento_correntes={"supply_a": 20.}), b)
    assert policy.minimum_width("Supply_A", 0, 0) > .36
    vias, stubs, left = fanout(b, {}, {}, {}, reach=.8, priority=True, audit=[], local_rules=policy)
    assert left and not vias and not stubs


def test_overlap_regions_and_rotated_pad():
    b = fixture(6, 19)
    b.width_regions = [(0, box(4, 4, 10, 10), low, .5, str(low)) for low in (.235, .25)]
    audit = []
    vias, stubs, left = fanout(b, {}, {}, {}, reach=1., priority=True, audit=audit,
                                local_rules=LocalRules.for_board(Settings(), b))
    assert not left and vias and stubs
    assert next(a["neck"]["width_mm"] for a in audit if a["pad"] == 0) >= .25
