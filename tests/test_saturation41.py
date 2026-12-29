"""Window and handoff contracts for the intensive recovery coordinator."""
import multiprocessing
import pickle
import time
from types import SimpleNamespace

import pytest

from tests.test_bounded_routing import board
from weaveengine import bounded, saturation41
from weaveengine.execution import RunControl, RunLimits
from weaveengine.router import Result


def _setup(mode="auto", *, gui=True, deadline=1800, percent=100, stall_minutes=None):
    user = SimpleNamespace(now=0, cancelled=False, events=[])
    control = RunControl(RunLimits(deadline, percent, 1200),
                         clock=lambda: user.now, cancelled=lambda: user.cancelled)
    reply = multiprocessing.get_context("spawn").Value("i", 0) if gui else None
    options = {} if stall_minutes is None else {"stall_minutes": stall_minutes}
    monitor = saturation41.Saturation41(control, user.events.append, mode, 30, reply, **options)
    return monitor, user


def _verified(count=96, **changes):
    stats = dict(bounded_checkpoint=True, routed=count, connections=100)
    stats.update(changes)
    return SimpleNamespace(board=SimpleNamespace(native_easyeda=True), stats=stats,
                           polylines={1: [(0, 0), (1, 1)]}, vias=[], violations=[], native_proof=None)


def _rounds(monitor, variant=0, first=1, n=6):
    for i in range(first, first + n):
        monitor.observe(dict(type="negotiation_round", variant=variant, round=i))


def test_plateau_counts_real_rounds_per_variant_and_only_electrical_progress():
    m, u = _setup()
    u.now = 320
    _rounds(m)
    assert not m.poll()  # no physical checkpoint yet
    m.checkpoint(_verified())
    for v in range(3):
        _rounds(m, v, 200, 5)
        _rounds(m, v, 200, 5)
    u.now = 1220
    m.observe(dict(type="snapshot", variant=1, round=205, routed=99))
    assert not m.poll()
    m.checkpoint(_verified())  # better appearance only
    _rounds(m, 1, 205, 1)
    assert m.poll() and m.requested and m.poll()
    assert [e["action"] for e in u.events] == ["switch"]
    assert m.control.stage == "search" and m.control.optimization_started is None


@pytest.mark.parametrize("mode", ["ask", "auto"])
def test_every_gain_restarts_fifteen_minute_window(mode):
    m, u = _setup(mode, deadline=3600)
    m.checkpoint(_verified(86))
    _rounds(m)
    for u.now in (300, 600, 899.99):
        assert not m.poll() and not u.events
    m.checkpoint(_verified(88))
    _rounds(m, first=7)
    u.now = 1399
    m.checkpoint(_verified(89))
    _rounds(m, first=13)
    for u.now in (1499.99, 1699, 1999, 2298.999):
        assert not m.poll() and not u.events
    m.checkpoint(_verified(89))  # an aesthetic change must not defer recovery
    u.now = 2299
    assert m.poll() == (mode == "auto")
    assert u.events[-1]["reason"] == "stalled"
    if mode == "ask":
        assert m.pending and "15 minutos" in u.events[-1]["text"]
    else:
        assert m.requested


@pytest.mark.parametrize("mode", ["ask", "auto"])
@pytest.mark.parametrize("minutes", [1, 20])
def test_operator_stall_interval_is_independent_of_recovery_budget(mode, minutes):
    m, u = _setup(mode, stall_minutes=minutes)
    m.checkpoint(_verified())
    _rounds(m)
    u.now = 35
    m.checkpoint(_verified(97))
    _rounds(m, first=7)
    u.now = 35 + minutes * 60 - .01
    assert not m.poll() and not u.events
    u.now = 35 + minutes * 60
    assert m.poll() == (mode == "auto")
    assert len(u.events) == 1 and u.events[0]["minutes"] == 30
    if mode == "ask":
        text = u.events[0]["text"]
        assert "1 minutos" not in text
        assert ("1 minuto" if minutes == 1 else "20 minutos") in text
        assert m.pending and not m.requested
    else:
        assert m.requested


def test_interactive_dismiss_new_prompt_rejects_stale_answer():
    m, u = _setup("ask", deadline=3600)
    m.checkpoint(_verified())
    _rounds(m)
    u.now = 900
    assert not m.poll() and m.pending
    old = u.events[-1]["token"]
    u.now = 901
    m.reply.value = old
    m.checkpoint(_verified(97))
    assert not m.poll() and not m.requested
    assert [e["action"] for e in u.events] == ["ask", "dismiss"]
    _rounds(m, first=7)
    u.now = 1801
    assert not m.poll() and m.pending and m.reply.value == 0
    current = u.events[-1]["token"]
    assert current > old
    m.reply.value = old
    assert not m.poll()
    m.reply.value = current
    assert m.poll() and m.requested


def test_declining_covers_the_entire_run():
    m, u = _setup("ask", deadline=3600)
    m.checkpoint(_verified())
    u.now = 905
    _rounds(m)
    assert not m.poll()
    m.reply.value = -u.events[-1]["token"]
    assert not m.poll()
    m.checkpoint(_verified(97))
    u.now = 1840
    _rounds(m, first=7)
    assert not m.poll() and not m.exhausted(_verified(97))
    assert [e["action"] for e in u.events] == ["ask", "declined"]


@pytest.mark.parametrize("flag", ["cancel", "expired", "safety", "native", "no_copper",
                                  "complete", "goal", "unverified", "drc", "rejected", "resource"])
def test_no_switch_without_valid_pending_work(flag):
    m, u = _setup("auto", percent=99)
    seed = _verified()
    if flag == "cancel":
        u.cancelled = True
    elif flag == "expired":
        u.now = 1800
    elif flag == "safety":
        seed.stats["memory_safety"] = True
    elif flag == "native":
        seed.stats["native_validation_required"] = True
    elif flag == "no_copper":
        seed.polylines.clear()
    elif flag == "complete":
        seed.stats["routed"] = 100
    elif flag == "goal":
        seed.stats["routed"] = 99
    elif flag == "unverified":
        seed.stats["bounded_checkpoint"] = False
    elif flag == "drc":
        seed.violations.append(1)
    elif flag == "rejected":
        seed.stats["final_accepted"] = False
    elif flag == "resource":
        seed.stats["resource_limited"] = True
    assert not m.exhausted(seed) and not m.requested and not u.events
    assert m.control.stage == "search"


@pytest.mark.parametrize("decision", ["yes", "time", "cancel", "silent", "headless"])
def test_exhaustion_only_waits_for_interactive_jobs(monkeypatch, decision):
    m, u = _setup("ask", gui=decision != "headless", deadline=0 if decision == "silent" else 1400)
    m.checkpoint(_verified())
    u.now = 900
    clock = [0.]
    def wait(seconds):
        assert 0 < seconds <= .101
        assert clock[0] < 60
        clock[0] += seconds
        if decision == "yes":
            m.reply.value = u.events[-1]["token"]
        elif decision == "time":
            u.now = 1400
        elif decision == "cancel":
            u.cancelled = True
        elif decision == "headless":
            pytest.fail("no GUI")
    monkeypatch.setattr(saturation41, "monotonic", lambda: clock[0])
    monkeypatch.setattr(saturation41, "sleep", wait)
    assert m.exhausted(_verified()) == (decision == "yes")
    assert not m.pending
    if decision == "silent":
        assert m.declined and clock[0] == pytest.approx(60)
    elif decision == "headless":
        assert not u.events
    else:
        assert [e["action"] for e in u.events] == ["ask", "switch" if decision == "yes" else "dismiss"]


@pytest.mark.parametrize("mode", ["auto", "ask"])
@pytest.mark.parametrize("minutes", [1, 15, 22])
def test_no_early_handoff_even_when_general_work_ends(monkeypatch, mode, minutes):
    m, u = _setup(mode, stall_minutes=minutes)
    m.checkpoint(_verified())
    ready_at = minutes * 60
    u.now = ready_at - .5
    assert not m.poll(exhausted=True) and not u.events
    def tick(delta):
        if u.events[-1]["action"] == "ask":
            assert u.now == ready_at
            m.reply.value = u.events[-1]["token"]
        else:
            assert u.events[-1]["action"] == "waiting"
            u.now += delta
    monkeypatch.setattr(saturation41, "sleep", tick)
    assert m.exhausted(_verified())
    assert u.now == ready_at and u.events[0]["ready_at"] == ready_at
    text = u.events[0]["text"]
    assert "1 minutos" not in text
    assert ("1 minuto" if minutes == 1 else f"{minutes} minutos") in text
    assert u.events[-1]["action"] == "switch"


def test_exhaustion_respects_stop_and_insufficient_budget(monkeypatch):
    m, u = _setup(deadline=900)
    assert not m.exhausted(_verified())
    assert [e["action"] for e in u.events] == ["skipped"]
    m, u = _setup()
    monkeypatch.setattr(saturation41, "sleep", lambda _: setattr(u, "cancelled", True))
    assert not m.exhausted(_verified())
    assert [e["action"] for e in u.events] == ["waiting"]


def _round_worker(pcb, kwargs, messages, stop, deadline, target, total, directory, runtime, ack, lock):
    proposal = Result(pcb, [], {}, {0: [(3, 5), (27, 5)]}, {0: 0}, {0: 0}, [], [],
                      stats={"search_variant": 0}, wire_pads={0: (0, 1)})
    messages.put(("candidate", pickle.dumps(proposal)))
    for i in range(1, 7):
        messages.put(("event", pickle.dumps(dict(type="negotiation_round", variant=0, round=i))))
    if not stop.wait(8):
        messages.put(("error", "Coordinator did not stop after a plateau"))


def test_bounded_handoff_returns_validated_copper_before_humanization(monkeypatch, tmp_path):
    monkeypatch.setattr(bounded, "_worker", _round_worker)
    monkeypatch.setattr(bounded, "monitor", lambda *args: None)
    m, u = _setup()
    u.now = time.monotonic()
    m.control.search_started = u.now
    m.control.saturation41 = m
    pcb = board()
    pcb.native_easyeda = True
    def observe(event):
        if event["type"] == "negotiation_round":
            u.now += 150
    result = bounded._route_bounded(pcb, m.control, lambda x: True, tmp_path, workers=1, events=observe)
    assert result.stats["routed"] == 1 and result.stats["bounded_checkpoint"]
    assert m.requested and len(u.events) == 1
    assert m.control.stage == "search" and m.control.optimization_started is None
