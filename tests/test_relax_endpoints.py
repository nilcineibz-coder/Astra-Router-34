"""A multi-wire pull uses the two terminal edges of each wire."""
import pytest

from tests.conftest import grid_board
from weaveengine.realize import kernel
from weaveengine.realize.relax import relax
from weaveengine.topo import planar_map
from weaveengine.topo.search import route
from weaveengine.topo.state import TopoState


@pytest.mark.parametrize("backend", ("python", "rust"))
def test_pull_uses_its_own_terminal_edges_for_each_wire(backend, monkeypatch):
    if backend == "rust":
        pytest.importorskip("weaveengine._core")
    board = grid_board(3, seed=5)
    pmap = planar_map.build(board, core_backend=backend)
    state = TopoState(pmap)
    for wire, (src, dst) in enumerate(((1, 7), (0, 4)), 1):
        state.insert(wire, route(pmap, state, src, dst).steps)
    assert len(set(state.path_endpoints(1) + state.path_endpoints(2))) == 4

    pull = kernel.pull
    batch_sizes = []

    def record(ptr, *args):
        batch_sizes.append(len(ptr) - 1)
        return pull(ptr, *args)

    monkeypatch.setattr(kernel, "pull", record)
    lines = relax(state, board)

    assert batch_sizes[0] == 2
    # Captured from the frozen router at bdcf5c5 on the same two routes.
    assert lines == {
        1: [(5.590387131131393, 15.884900567554103),
            (15.886713, 16.776356),
            (25.087521718471862, 15.147882375856204)],
        2: [(5.245803389779403, 5.483573978521458),
            (15.886713433996627, 15.297949106273844)],
    }
