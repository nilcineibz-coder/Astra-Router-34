from types import SimpleNamespace
import pytest
from tests.test_bounded_routing import board, valid
from weaveengine import router, session
from weaveengine.execution import RunLimits, RunControl
from weaveengine.plan.context import Options
from weaveengine.settings import Settings


@pytest.mark.parametrize("cached", [True, False])
def test_resume_no_improvement_recovers_gates(monkeypatch, cached):
    b = board()
    b.native_easyeda = True
    r = SimpleNamespace(stats={}, kept={"snapshot": [1], "maps": [1], "logs": [[1]]})
    ctl = RunControl(RunLimits(60,100,60))
    ctl.stop_search()
    gates = ([(1,2)],)
    if cached:
        r.kept["geometry_gates"] = gates
    calls = []
    def replay(board_, **kw):
        assert board_ is b and kw["_finish_only"] and kw["resume"] is r.kept
        calls.append(kw)
        return gates
    monkeypatch.setattr(router, "route_board", replay)
    events = []
    for _ in range(2):
        session._ensure_finish_gates(r,SimpleNamespace(board=b),Settings(),ctl,events.append)
    assert r.stats["_finish_gates"] is gates
    assert len(calls)==int(not cached)
    assert events[-1]["source"] == ("checkpoint" if cached else "journal")


def test_budget_closed_never_reconstructs():
    r = SimpleNamespace(stats={}, kept={"snapshot":[1],"maps":[1],"logs":[1]})
    ctl = RunControl(RunLimits(60,100,0))
    ctl.stop_search()
    session._ensure_finish_gates(r,None,None,ctl,pytest.fail)
    assert not r.stats


def test_candidate_verdicts():
    events = []
    def audit(candidate):
        if len(candidate.polylines)==1:
            return False
        return valid(candidate)
    result = router.route_board(board(), options=Options(portfolio=1,global_selection=False),
        workers=1,search_control=RunControl(RunLimits(60,100,0)),
        validate_checkpoint=audit,events=events.append)
    verdicts = [e for e in events if e["type"]=="checkpoint_sanitation" and e["published"]]
    assert len(verdicts)==result.stats["bounded_candidates"]
    assert sum(e["decision"]=="retained" for e in verdicts)==result.stats["bounded_accepted"]>0
    assert any(e["decision"]=="validation_failed" for e in verdicts)
