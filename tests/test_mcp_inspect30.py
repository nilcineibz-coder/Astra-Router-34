"""Consultas em memória, sem perfil local nem arquivos de projeto."""
import json
import math

import pytest
from shapely.geometry import Point, box

from tests.test_easyeda_physical import board_result, pad
from weaveengine.board import Component, Obstacle, Pad
from weaveengine.layer_policy import LayerConstraint
from weaveengine.manual_session30 import validate
from weaveengine.mcp_inspect30 import KINDS, MAX_LIMIT, iter_rows, overview, query
from weaveengine.settings import Settings


@pytest.fixture
def case():
    # O editor refaz a árvore das pendências com apenas dois grupos na rede A.
    pins = [pad(6, 20, 5, .25, 0), pad(2, 8, 5, .25, 0), pad(1, 4, 5, .25, 0),
            Pad.rect(3, 5, 12, .6, .8, 1, name="U1-3", layers=frozenset([1]))]
    wires = {9: [(4., 5.), (6., 5.), (8., 5.)], 3: [(5., 12.), (9., 12.)]}
    d, r = board_result(pins, wires, {9: 0, 3: 1})
    b = r.board
    d.native_layers = {"top": 1, "bottom": 2}
    d.native_owners = ["owner"]
    b.components = [Component("U1", "µ", "FP", x=4., y=8., pads=[1, 3])]
    b.layer_constraints = {1: LayerConstraint(allowed_nets={1})}
    b.width_regions = [(1, box(9, 14, 11, 16), .1, .3, "w1")]
    b.no_via.append(box(12., 7., 13., 8.))
    b.obstacles = [Obstacle(Point(18., 12.).buffer(.3), 1, via=True),
                   Obstacle(box(12., 11., 13., 13.), 1, frozenset({1})),
                   Obstacle(box(15., 7., 16., 8.))]
    b.obstacles[0].native_id = "native-via"
    b.obstacles[1].native_id = "native-wire"
    r.wire_layer[3] = 1
    r.wire_pads[9] = (1, 2)
    r.stats.update(manual_locks=[9], regional_wires=[3], humanization_widths={9: .25})
    cfg = Settings(fabrication_profile="original", teardrops=False)
    return validate((d, r, cfg, (.2, .3)), r)


def test_overview_and_every_page_is_detached_and_json_ready(case):
    r = case[1]
    r.stats.update(private_path="C:/privado", length_ratio=math.nan)
    summary = overview(case)
    assert summary["units"] == "mm"
    assert summary["bounds"] == [0, 0, 24, 20]
    assert summary["layers"][1] == dict(id=1, name="bottom", native_id=2, routing_layer=True, traces=1)
    assert summary["metrics"]["completion"] == .5
    assert summary["metrics"]["routed"] == summary["metrics"]["pending"] == 1
    assert summary["metrics"]["connections"] == 2
    assert summary["counts"]["locked_traces"] == 2 and summary["counts"]["fixed_traces"] == 1
    assert "privado" not in json.dumps(summary, allow_nan=False)
    for kind in KINDS:
        result = query(case, kind, include_geometry=True)
        assert result["total"] == len(result["items"]) == summary["counts"][kind]
        assert json.loads(json.dumps(result, allow_nan=False)) == result
        assert result == query(case, kind, include_geometry=True)
        assert "privado" not in json.dumps(result)
    query(case, "nets")["items"][0]["groups"][0].clear()
    query(case, "traces", include_geometry=True)["items"][0]["points"][0][0] = -100
    query(case, "components")["items"][0]["pads"].clear()
    assert r.stats["checkpoint_pad_groups"][0] == [[1, 2], [6]]
    assert r.polylines[3][0] == (5., 12.)
    assert r.board.components[0].pads == [1, 3]


def test_pagination_filters_group_identity_and_airwires(case):
    first = query(case, "pads", net="A", layer=0, limit=2)
    assert first["total"] == 3 and first["next_offset"] == 2
    assert [(p["id"], p["group"]) for p in first["items"]] == [(1, 1), (2, 1)]
    assert first["items"][0]["component"] == "U1"
    last = query(case, "pads", net=0, offset=2, limit=2)
    assert last["next_offset"] is None and last["items"][0]["id"] == 6
    assert query(case, "pads", net=0, offset=4)["items"] == []
    assert not query(case, "components", net=1, layer=0)["total"]
    assert query(case, "components", net=1, layer=1)["items"][0]["native_id"] == "owner"
    network, = query(case, "nets", net="A")["items"]
    assert network["groups"] == [[1, 2], [6]] and network["allowed_layers"] == [0]
    pending, = query(case, "pending", box=[14, 4.9, 14, 5.1])["items"]
    assert {pending["src"]["pad_id"], pending["dst"]["pad_id"]} == {2, 6}
    assert pending["length_mm"] == 12 and pending["net_name"] == "A"
    assert not query(case, "pending", layer=1)["total"]


def test_trace_geometry_copper_bounds_and_locks(case):
    traces = query(case, "traces", include_geometry=True)["items"]
    assert [t["wire"] for t in traces] == [3, 9]
    assert traces[0]["fixed"] and traces[0]["locked"]
    assert traces[1]["locked"] and not traces[1]["fixed"]
    assert traces[1]["segments"] == 2 and traces[1]["points"][1] == [6, 5]
    assert traces[1]["pads"] == [1, 2] and traces[1]["width"] == .25
    edge = [5., 5.125, 5.1, 5.25]
    assert "points" not in query(case, "traces", box=edge)["items"][0]
    assert query(case, "nets", layer=0, box=edge)["items"][0]["name"] == "A"
    assert not query(case, "traces", layer=1, box=edge)["items"]
    assert not query(case, "nets", net="B", layer=0, box=[4, 11, 6, 13])["items"]


def test_vias_imported_copper_regions_and_unrouted_layer(case):
    r = case[1]
    r.board.unrouted = ["plane"]
    r.vias = [Pad.circle(i, i, 8., .3, 0, is_via=True) for i in (7, 8, 9)]
    r.board.pads.extend(r.vias)
    r.stats.update(manual_vias=[8, 9], regional_vias=[9])
    assert query(case, "pads")["total"] == 4
    vias = query(case, "vias", layer=2)["items"]
    assert [v["locked"] for v in vias] == [True, False, True, True]
    assert vias[1]["pad_id"] == 8 and vias[1]["drill"] == .3
    assert vias[-1]["id"] == "fixed:0" and vias[-1]["native_id"] == "native-via"
    assert vias[-1]["center"] == [18, 12] and vias[-1]["drill"] is None
    copper = query(case, "obstacles", net=1, layer=1, include_geometry=True)["items"]
    assert [o["type"] for o in copper] == ["fixed_via", "fixed_copper"]
    assert copper[1]["native_id"] == "native-wire" and copper[1]["geometry"]["type"] == "Polygon"
    assert [o["type"] for o in query(case, "obstacles", net=-1)["items"]] == ["keepout", "via_keepout"]
    global_rule, region, rule = query(case, "rules", net=0, layer=1)["items"]
    assert global_rule["edge_clearance"] == .3 and region["native_id"] == "w1"
    assert not rule["allowed"] and rule["allowed_layers"] == [0]
    assert not overview(case)["layers"][2]["routing_layer"]


def test_large_pages_have_a_continuation_and_no_partial_polygons(case):
    r = case[1]
    r.board.obstacles = [Obstacle(Point(6., 7.).buffer(.5, quad_segs=120)) for _ in range(20)]
    r.board.obstacles.append(Obstacle(Point(7., 7.).buffer(.3, quad_segs=300)))
    offset, rows = 0, []
    while offset is not None:
        result = query(case, "obstacles", offset=offset, include_geometry=True)
        assert 0 < len(result["items"]) < 20
        assert result["total"] == 22
        rows.extend(result["items"])
        offset = result["next_offset"]
    assert [o["id"] for o in rows[:-1]] == list(range(21))
    assert rows[20]["geometry_omitted"] and "geometry" not in rows[20]
    exported = list(iter_rows(case, "obstacles"))
    assert exported[:20] == rows[:20]
    assert len(exported[20]["geometry"]["coordinates"][0]) == rows[20]["vertices"]


@pytest.mark.parametrize("geometry", [True, False])
def test_stream_matches_paginated_rows_without_size_cuts(case, geometry):
    for kind in KINDS:
        expected, offset = [], 0
        while offset is not None:
            page = query(case, kind, offset=offset, limit=1, include_geometry=geometry)
            expected.extend(page["items"])
            offset = page["next_offset"]
        assert list(iter_rows(case, kind, include_geometry=geometry)) == expected


def test_stream_keeps_all_vertices_and_long_labels(case):
    r = case[1]
    r.polylines[3] = [(5. + .001*i, 12.) for i in range(1300)]
    r.board.components[0].value = "A" * 700
    assert query(case, "traces", include_geometry=True)["items"][0]["points_truncated"]
    assert len(next(iter_rows(case, "traces"))["points"]) == 1300
    assert next(iter_rows(case, "components"))["value"] == "A" * 700


@pytest.mark.parametrize("kwargs", [
    {"layer": True}, {"layer": 2}, {"layer": -1}, {"layer": "top"}, {"net": False}, {"net": 15},
    {"net": "a"}, {"net": []}, {"box": [1, 1, 0, 0]}, {"box": [0, 0, 1, math.nan]},
    {"box": [0, 0, True, 1]}, {"box": [0, 0, 1]}, {"offset": -1}, {"limit": 0}, {"offset": True},
    {"limit": MAX_LIMIT+1}, {"include_geometry": 1},
])
def test_reject_invalid_filters(case, kwargs):
    with pytest.raises(ValueError):
        query(case, "pads", **kwargs)


def test_no_dynamic_lookup_or_unvalidated_connectivity(case):
    with pytest.raises(ValueError):
        query(case, "__dict__")
    case[1].stats.pop("checkpoint_pad_groups")
    with pytest.raises(ValueError, match="conectividade"):
        overview(case)
