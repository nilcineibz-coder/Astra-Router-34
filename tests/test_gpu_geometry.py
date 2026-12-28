import sys

import numpy as np
import pytest
import shapely

from weaveengine import gpu_geometry as gpu
from weaveengine.board import Board, Rules
from weaveengine.realize.drc import check
from weaveengine.settings import Settings


def test_disabled_gpu_never_initializes_backend(monkeypatch):
    def forbidden():
        raise AssertionError('disabled backend initialized')
    monkeypatch.setattr(gpu, 'CudaDistances', forbidden)
    with gpu.scope(False):
        assert gpu.filter_pairs([], np.arange(100), np.arange(100), .2) is None


def test_missing_cuda_falls_back_and_records_reason(monkeypatch):
    monkeypatch.setattr(gpu, '_backend', None)
    monkeypatch.setattr(gpu, '_failure', None)
    monkeypatch.setattr(gpu, 'MIN_PAIRS', 1)
    def absent():
        raise RuntimeError('no CUDA device')
    monkeypatch.setattr(gpu, 'CudaDistances', absent)
    with gpu.scope(True):
        assert gpu.filter_pairs([[(0., 0.), (1., 1.)]], np.array([0]), np.array([0]), .2) is None
    assert 'no CUDA device' in gpu.status()['fallback_reason']


def test_gpu_setting_round_trip(tmp_path):
    file = tmp_path / 'settings.json'
    Settings(gpu_compute=True).save(str(file))
    restored = Settings.load(str(file))
    assert restored.gpu_compute and restored.options().gpu_compute
    assert not Settings().gpu_compute


def test_gpu_compute_checkbox_is_independent_of_drawing(tmp_path):
    import os
    os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
    from PySide6.QtWidgets import QApplication
    from weaveengine.app import SettingsDialog
    app = QApplication.instance() or QApplication([])
    editor = SettingsDialog(Settings(), str(tmp_path / 'settings.json'), embedded=True)
    editor.controls['gpu_compute'].setChecked(True)
    assert editor.settings().gpu_compute
    assert not editor.settings().gpu_drawing
    editor.controls['gpu_compute'].setChecked(False)
    assert not editor.settings().gpu_compute
    editor.deleteLater()


def test_device_failure_including_cleanup_keeps_cpu_fallback(monkeypatch):
    class Broken:
        name = 'broken device'
        def __init__(self):
            self.pool = self
        def distances(self, *args):
            raise RuntimeError('device failed')
        def free_all_blocks(self):
            raise RuntimeError('cleanup failed')
    monkeypatch.setattr(gpu, '_backend', Broken())
    monkeypatch.setattr(gpu, '_failure', None)
    monkeypatch.setattr(gpu, 'MIN_PAIRS', 1)
    with gpu.scope(True):
        assert gpu.filter_pairs([[(0., 0.), (1., 1.)]], np.array([0]), np.array([0]), .2) is None
    assert 'device failed' in gpu.status()['fallback_reason']


@pytest.fixture
def cuda_backend(monkeypatch):
    # Explicit hardware test: missing CUDA skips locally, release checks assert use.
    try:
        backend = gpu.CudaDistances()
    except Exception as error:
        pytest.skip(f'CUDA unavailable: {error}')
    monkeypatch.setattr(gpu, '_backend', backend)
    monkeypatch.setattr(gpu, '_failure', None)
    return backend


def test_real_gpu_distances_match_cpu_with_degenerate_and_crossing_segments(cuda_backend):
    rng = np.random.default_rng(27)
    lines = [rng.uniform(-20, 20, size=(5, 2)).tolist() for _ in range(35)]
    lines += [[[0., 0.], [0., 0.]], [[0., 0.], [4., 0.]], [[2., 0.], [6., 0.]],
              [[2., -1.], [2., 1.]], [[0., 1e-8], [4., 1e-8]]]
    a, b = np.triu_indices(len(lines), 1)
    offsets = np.cumsum([0, *map(len, lines)], dtype=np.int64)
    xy = np.asarray([p for line in lines for p in line])
    actual = cuda_backend.distances(xy, offsets, a, b)
    geometries = shapely.linestrings(np.asarray(lines[:35]))
    geoms = [shapely.LineString(line) for line in lines]
    expected = np.array([geoms[i].distance(geoms[j]) for i, j in zip(a, b)])
    np.testing.assert_allclose(actual, expected, atol=1e-9, rtol=1e-9)


def test_real_gpu_drc_equals_cpu_and_rejects_no_near_threshold_pairs(cuda_backend):
    board = Board.rectangle(100, 100, Rules(.2, .2))
    # Expanded bounding boxes overlap; many diagonal lines are actually far apart.
    lines = {i: [(10., 10. + i * .3), (80., 40. + i * .3)] for i in range(80)}
    lines[80] = [(50., 5.), (50., 90.)]
    nets = {i: i for i in lines}
    with gpu.scope(False):
        expected = check(board, lines, nets)
    before = gpu.status()['pairs']
    with gpu.scope(True):
        actual = check(board, lines, nets)
    assert gpu.status()['pairs'] > before
    assert gpu.status()['fallback_reason'] is None
    key = lambda v: (v.kind, v.wires, round(v.distance, 8), round(v.required, 8))
    assert sorted(map(key, actual)) == sorted(map(key, expected))
