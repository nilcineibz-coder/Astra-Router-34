"""Exercise the real Rust collective finish with synthetic copper, no PCB files."""

import numpy as np
import pytest

from weaveengine import _core


def _bundle(*, approve=True, local=True, protected=False, **options):
    events, proposals, audits = [], [], []
    traces = []
    for wire, y in enumerate((0.0, 1.0)):
        path = [(0., y), (.5, y + .5), (1., y), (8., y), (8.5, y + .5), (9., y)]
        if wire:
            path.reverse()
        traces.append((wire, 0, wire, .2, False, False, path, (None, None), None))

    gates = [[[4., -1.], [4., 2.]]]
    if protected:
        # Both shortcuts would leave the original directed corridors.
        gates += [[[.4, y + .25], [.4, y + .65]] for y in (0., 1.)]

    def progress(*args):
        events.append(args)

    def ready():
        # Isolate the first master pass from subsequent legacy sweeps.
        return not any(e[:3] == ("master", 1, "faixas37") for e in events)

    def preview_bundle(*args):
        if not args:
            proposals.clear()
            return True
        edits, holes = args
        assert not holes
        if local:
            proposals.extend(edits)
        return local

    def validate(phase, edits, holes, widths):
        assert phase == 8 and not holes and not widths
        assert not proposals  # Scratch preview has been rolled back.
        assert {wire for wire, _ in edits} == {0, 1}
        for wire, path in edits:
            old = traces[wire][6]
            assert (path[0], path[-1]) == (old[0], old[-1])
            assert len(path) < len(old)
            for (x, y), (xx, yy) in zip(path, path[1:]):
                assert y == yy or abs(yy - y) == pytest.approx(abs(xx - x))
        audits.append(edits)
        return approve

    before, after, phases, _ = _core.humanize(
        traces, [], [], [np.array(gates)], [False, False, True, False, False, False],
        False, .2, .1, 1e-6, ready, lambda *_: False, validate, progress=progress,
        organize=True, reconstruct=True, collective=True, collective_only=True,
        master=preview_bundle, model25=27, **options,
    )
    assert not proposals
    return before, after, events, audits, [(p, n, ok) for p, n, ok, _ in phases]


@pytest.mark.parametrize("approve,local", [(True, True), (False, True), (True, False)])
def test_faixas37_transaction_and_telemetry(approve, local):
    before, after, events, audits, phases = _bundle(faixas37=True, approve=approve, local=local)
    reports = [e for e in events if e[:3] == ("master", 1, "faixas37")]
    assert len(reports) == 1
    _, _, _, tried, accepted, parallel, *_ = reports[0]
    assert tried > 0 and accepted == int(approve and local)
    assert (8, tried, accepted) in phases
    assert len(audits) == int(local)
    assert ("crossings", []) in events
    if accepted:
        assert after[1] < before[1] and after[8] < before[8]
        assert parallel == after[11] >= before[11]
    else:
        assert before == after


def test_faixas37_cannot_skip_directed_gates():
    before, after, events, audits, _ = _bundle(faixas37=True, protected=True)
    assert before == after and not audits
    assert any(e[:3] == ("master", 1, "faixas37") and e[3] > 0 and e[4] == 0 for e in events)


def test_faixas37_disabled_matches_legacy_default():
    # Reject legacy proposals so the synthetic specimen remains unchanged.
    disabled = _bundle(faixas37=False, local=False)
    assert disabled == _bundle(local=False)
    assert not any(e[:3] == ("master", 1, "faixas37") for e in disabled[2])
