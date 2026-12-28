"""Real memory measurement and the measured fallback of allocation admission."""
import os

from weaveengine import memprobe
from weaveengine.resources import process_memory, tree_bytes

GIB = 1024 ** 3


def test_tree_bytes_measures_this_process():
    total, count = tree_bytes()
    assert count >= 1
    assert total > 10 * 1024 * 1024  # a Python process with NumPy loaded


def test_tree_report_shape():
    out = memprobe.tree_report()
    assert out["processos"] >= 1 and out["arvore_mib"] > 0


def test_private_and_working_set_measure_process():
    private, resident = process_memory()
    assert resident is not None and resident > 0
    if os.name == "nt":
        assert private is not None and private > 0


def test_size_any_counts_arrays_and_geometry():
    import numpy as np
    from shapely.geometry import Point
    arr = np.zeros(1_000_000)
    assert memprobe.size_any(arr) >= arr.nbytes
    big = Point(0, 0).buffer(1, quad_segs=2000)
    assert memprobe.size_any({"g": big}) > memprobe.size_any({"g": Point(0, 0)})


def test_parked_object_round_trips():
    from weaveengine import parallel
    parked = parallel.park({"layers": [1, 2, 3]})
    try:
        assert os.path.exists(parked.path)
        assert parked.load() == {"layers": [1, 2, 3]}
    finally:
        parked.remove()
    assert not os.path.exists(parked.path)
