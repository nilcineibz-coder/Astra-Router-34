import pickle
import pytest

from tests.test_bounded_routing import board, valid
from weaveengine.execution import RunControl, RunLimits
from weaveengine.plan.context import Options, Context, decompose
from weaveengine.router import _layers, route_board
from weaveengine.topo.costs import CostParams


@pytest.mark.parametrize("backend", ["python", "rust"])
def test_portable_pricing(backend):
    core = pytest.importorskip("weaveengine._core")
    original = board()
    layers = _layers(original, 1, backend)
    context = Context(original, layers, decompose(original, layers)[0],
                      CostParams.for_map(layers[0].pmap), Options(agenda_precos_adaptativa=True))

    context.params.pres_growth = 1.8

    def advance():
        price, (state, increments, stagnant) = core.update_prices(
            context.params.pres_fac, context.params.pres_growth, 6350., 1., 3, [((0, 0), 1)], context.pricing_state)
        context.params.pres_fac = price
        context.pricing_state = state
        layers[0].state.hist[0] += increments[0][1]
        return price, state, stagnant, layers[0].state.hist[0]

    for _ in range(3):
        advance()
    saved = pickle.loads(pickle.dumps(context.snapshot(portable=True, compact=True)))
    assert saved['pricing'][2][1] == 1
    expected = advance()
    assert expected[2]
    context.params.pres_growth = 1.5
    context.restore(saved)
    assert advance() == expected


@pytest.mark.parametrize("backend", ["python", "rust"])
def test_private_checkpoint(backend):
    pytest.importorskip("weaveengine._core")
    options = Options(portfolio=1, global_selection=False, core_backend=backend,
                      agenda_precos_adaptativa=True, saneamento_ponderado=True,
                      legalizar_antes_checkpoint=True)
    seen = []
    route_board(board(), options=options, workers=1, search_control=RunControl(RunLimits(60, 50, 3)),
                validate_checkpoint=valid, events=seen.append)
    records = [event for event in seen if event["type"] == "checkpoint_sanitation" and event["retained"]]
    assert records and records[-1]["rule"] == "weighted"
    assert records[-1]["valid_signal"] == 4
    assert records[-1]["valid_plane"] == 0


@pytest.mark.parametrize("backend", ["python", "rust"])
def test_sanitation_restores_overflow(backend):
    import threading
    from weaveengine.bounded import SearchObserver
    from weaveengine.plan.path import find
    from weaveengine.plan.ripup import weighted_retirements
    from types import SimpleNamespace
    import numpy as np

    pytest.importorskip("weaveengine._core")
    original = board()
    layers = _layers(original, 1, backend)
    options = Options(portfolio=1, core_backend=backend, saneamento_ponderado=True,
                      legalizar_antes_checkpoint=True, smooth=False, teardrops=False)
    context = Context(original, layers, decompose(original, layers)[0],
                      CostParams.for_map(layers[0].pmap), options, workers=1)
    for connection in list(context.conns.values()):
        assert context.commit(connection, find(context, connection, hard_cap=True))
    ids = sorted(context.conns)
    assert weighted_retirements(context, [SimpleNamespace(wires=(ids[0], other))
                                          for other in ids[1:]]) == [ids[0]]
    state = layers[0].state
    gate = next(edge for edge, load in enumerate(state.load) if load > 0)
    state.cap[gate] = 0
    before = context.snapshot(portable=True)
    observer = SearchObserver(None, threading.Event(), None, 0, 4)
    records = []
    observer.publish = lambda result: records.append(result.stats["_sanitation"]) or True
    observer(context, "finished")
    assert records[0]["evicted"] > 0
    np.testing.assert_equal(context.snapshot(portable=True), before)
