"""Targeted, group-preserving routing in an isolated project."""
from copy import deepcopy
import json

import pytest

from tests.test_mcp_space30 import pending
from tests.test_easyeda_physical import board_result, pad
from tests.test_mcp_edits30 import checkpoint
from tests.test_mcp_workspace30 import setup
from weaveengine import manual_session30
from weaveengine.mcp_route30 import route_pending
from weaveengine.mcp_inspect30 import query


def test_topology_detours_and_preserves_base():
    cp = pending([pad(2, 12, 4, .5, 1)])
    c = cp[1].unrouted[0]
    before = deepcopy(cp)
    trial, rejected = route_pending(cp, cp[2], c, strategy="direct")
    assert trial is None and rejected["status"] == "no_candidate"
    result, report = route_pending(cp, cp[2], c, layer=0)
    assert (report["after"], report["delta"]) == (1, 1)
    assert report["routes"][0]["method"] == "topology"
    assert report["stats"]["maps"] and report["drc_ok"]
    assert not result[1].vias and len(next(iter(result[1].polylines.values()))) > 2
    assert cp == before and json.loads(json.dumps(report, allow_nan=False)) == report


def test_interior_contacts_resolve_obstruction():
    # Control pad outside a small terminal. Centreline clearance is insufficient.
    from weaveengine.board import Rules
    pins = [pad(0,4,4,.12,0), pad(1,5,4,.12,0), pad(2,3.55,4,.1,1)]
    raw = checkpoint(board_result(pins, {}, {}, rules=Rules(.4,.2)))
    cp = manual_session30.validate(raw,raw[1])
    c = cp[1].unrouted[0]
    checked, summary = route_pending(cp,cp[2],c,strategy="direct")
    assert checked and summary["after"] == 1
    assert summary["routes"][0]["anchor"] != "center"
    assert checked[1].board.rules == cp[1].board.rules


def test_atomic_lot_and_failed_second_contact():
    pins = [pad(0,4,4,.4,0),pad(1,6,4,.4,0),pad(2,10,4,.4,0)]
    raw = checkpoint(board_result(pins,{},{}))
    cp = manual_session30.validate(raw,raw[1])
    ids = cp[1].unrouted
    ok, info = route_pending(cp,cp[2],ids,strategy="direct")
    assert info["after"]==2 and len(ok[1].polylines)==2 and info["stats"]["audits"]==1
    raw = checkpoint(board_result(pins + [pad(3,8,4,.4,1)],{},{}))
    cp = manual_session30.validate(raw,raw[1])
    bad, info = route_pending(cp,cp[2],ids,strategy="direct")
    assert not bad and info["status"]=="no_candidate"
    assert not cp[1].polylines and cp[1].stats["routed"]==0


@pytest.mark.parametrize("opts", [dict(connection=True),dict(connection=-1),dict(connection=1,layer=1),
    dict(connection=1,seconds=0),dict(connection=1,seconds=61),dict(connection=1,strategy="ignore"),
    dict(connection=[1]), dict(connection=[],strategy="direct"),dict(connection=[1,1],strategy="direct"),
    dict(connection=1,layer=-1)])
def test_refuses_bad_target(opts):
    cp = pending()
    with pytest.raises(ValueError):
        route_pending(cp, cp[2], **opts)


def test_other_gain_never_counts_as_requested(monkeypatch):
    cp = pending()
    c = cp[1].unrouted[0]
    monkeypatch.setattr("weaveengine.plan.signal_bridge.witnessed",lambda pairs,groups:False)
    checked, report = route_pending(cp, cp[2], c, strategy="direct")
    assert checked is None and report["status"]=="rejected"


def test_no_harmonic_retry_when_neither_search_nor_cost_ran(monkeypatch):
    cp = pending()
    cp[2].recuperacao_local = True
    calls = []
    def inaccessible(*args, **kwargs):
        calls.append(args[2].bounds)
    monkeypatch.setattr("weaveengine.plan.regional._route_window", inaccessible)
    result, report = route_pending(cp, cp[2], cp[1].unrouted[0], strategy="topology")
    assert result is None and report["stats"]["maps"] == 0
    assert len(calls) == len(set(calls)) > 0
    assert sum(report["stats"]["blocked"].values()) == len(calls)
    assert report["stats"]["solves"] == 0


def test_tuning_applies_to_workspace_only(tmp_path,monkeypatch):
    ws, source, rev, _ = setup(tmp_path,monkeypatch)
    base = ws.guide_settings(rev)
    configured = ws.configure(rev, {"via_cost_factor":.8})
    new = configured["revision"]
    assert new!=rev and ws.guide_settings(new)["via_cost_factor"]==.8
    assert ws.active["checkpoint"][2].via_cost_factor == base["via_cost_factor"]
    with pytest.raises(ValueError):
        ws.space(rev)
    with pytest.raises(ValueError):
        ws.configure(new,{"ignore_keepouts":True})
    assert ws.state()["revision"]==new
    assert ws.space(new, net=0)["layers"]
    reset = ws.configure(new,{})["revision"]
    assert ws.guide_settings(reset)==base
    assert not ws.state()["overrides"]
    ws.close()
