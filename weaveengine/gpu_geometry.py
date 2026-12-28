"""Optional CUDA distance prefilter; exact DRC and connectivity remain on CPU.

Disabled mode never imports CuPy or initializes CUDA. Any unavailable backend,
allocation or computation failure returns control to the complete CPU oracle.
"""
from contextlib import contextmanager
from contextvars import ContextVar
import time

import numpy as np

_enabled = ContextVar("gpu_geometry_enabled", default=False)
_backend = None
_failure = None
_metrics = dict(batches=0, pairs=0, rejected=0, seconds=0.0)
MIN_PAIRS = 64
MAX_BYTES = 128 * 1024 * 1024  # scratch per process; excludes driver context


@contextmanager
def scope(enabled):
    token = _enabled.set(bool(enabled))
    try:
        yield
    finally:
        _enabled.reset(token)


def enabled():
    return _enabled.get()


def status():
    return dict(_metrics, backend="CUDA" if _backend is not None and _failure is None else "CPU",
                fallback_reason=_failure, device=getattr(_backend, "name", None))


_SOURCE = r'''
__device__ double point_segment(double x, double y, double ax, double ay, double bx, double by) {
    double dx=bx-ax, dy=by-ay, den=dx*dx+dy*dy;
    double t=den>0 ? ((x-ax)*dx+(y-ay)*dy)/den : 0;
    t=fmax(0.0,fmin(1.0,t)); dx=x-ax-t*dx; dy=y-ay-t*dy;
    return dx*dx+dy*dy;
}
extern "C" __global__ void distances(const double* xy, const long long* offsets,
    const long long* a, const long long* b, double* result, int n) {
    int i=blockDim.x*blockIdx.x+threadIdx.x;
    if(i>=n) return;
    double best=1.0e300;
    for(long long p=offsets[a[i]]; p+1<offsets[a[i]+1]; ++p) {
        double ax=xy[2*p], ay=xy[2*p+1], bx=xy[2*p+2], by=xy[2*p+3];
        for(long long q=offsets[b[i]]; q+1<offsets[b[i]+1]; ++q) {
            double cx=xy[2*q], cy=xy[2*q+1], dx=xy[2*q+2], dy=xy[2*q+3];
            double ux=bx-ax, uy=by-ay, vx=dx-cx, vy=dy-cy;
            double den=ux*vy-uy*vx;
            if(fabs(den)>1.0e-30) {
                double t=((cx-ax)*vy-(cy-ay)*vx)/den;
                double s=((cx-ax)*uy-(cy-ay)*ux)/den;
                if(t>=0 && t<=1 && s>=0 && s<=1) { best=0; break; }
            }
            best=fmin(best,point_segment(ax,ay,cx,cy,dx,dy));
            best=fmin(best,point_segment(bx,by,cx,cy,dx,dy));
            best=fmin(best,point_segment(cx,cy,ax,ay,bx,by));
            best=fmin(best,point_segment(dx,dy,ax,ay,bx,by));
        }
        if(best==0) break;
    }
    result[i]=sqrt(best);
}
'''


class CudaDistances:
    def __init__(self):
        # Wheels put DLLs/headers next to the module; frozen builds preserve
        # that layout. Register only our bundled directories, never system paths.
        import os
        import sys
        from pathlib import Path
        self.dll_handles = []
        if getattr(sys, 'frozen', False):
            root = Path(sys._MEIPASS) / 'nvidia'
            if root.is_dir():
                for folder in root.glob('*/bin'):
                    self.dll_handles.append(os.add_dll_directory(str(folder)))
                os.environ.setdefault('CUDA_PATH', str(root / 'cuda_runtime'))
        import cupy as cp
        self.cp = cp
        self.pool = cp.cuda.MemoryPool()
        self.pool.set_limit(size=MAX_BYTES)
        device = cp.cuda.runtime.getDeviceProperties(cp.cuda.Device().id)
        self.name = device['name'].decode() if isinstance(device['name'], bytes) else device['name']
        self.kernel = cp.RawKernel(_SOURCE, 'distances', options=('--std=c++11',))
        # Verify both separation and intersection on the actual backend.
        xy = np.array([[0., 0.], [1., 0.], [0., 2.], [1., 2.], [.5, -1.], [.5, 1.]])
        got = self.distances(xy, np.array([0, 2, 4, 6]), np.array([0, 0]), np.array([1, 2]))
        if not np.allclose(got, [2., 0.], atol=1e-10, rtol=0):
            raise RuntimeError('CUDA distance self-test failed')

    def distances(self, xy, offsets, a, b):
        cp = self.cp
        # Transfer geometry once per batch, then process bounded groups of pairs.
        if xy.nbytes + offsets.nbytes + min(len(a), 4096) * 24 > MAX_BYTES // 2:
            raise MemoryError('GPU geometry exceeds the per-process scratch budget')
        out = np.empty(len(a), dtype=np.float64)
        try:
            with cp.cuda.using_allocator(self.pool.malloc):
                points = cp.asarray(xy, dtype=cp.float64)
                starts = cp.asarray(offsets, dtype=cp.int64)
                for at in range(0, len(a), 4096):
                    aa = cp.asarray(a[at:at+4096], dtype=cp.int64)
                    bb = cp.asarray(b[at:at+4096], dtype=cp.int64)
                    distances = cp.empty(len(aa), dtype=cp.float64)
                    self.kernel(((len(aa)+127)//128,), (128,),
                                (points, starts, aa, bb, distances, np.int32(len(aa))))
                    out[at:at+len(aa)] = cp.asnumpy(distances)
                    del aa, bb, distances
                del points, starts
            return out
        finally:
            self.pool.free_all_blocks()


def filter_pairs(polylines, a, b, threshold):
    """Return conservative candidate pairs, or None to use the full CPU path."""
    global _backend, _failure
    if not enabled() or len(a) < MIN_PAIRS or _failure is not None:
        return None
    started = time.perf_counter()
    try:
        offsets = np.cumsum([0, *map(len, polylines)], dtype=np.int64)
        xy = np.asarray([point for line in polylines for point in line], dtype=np.float64)
        if not np.isfinite(xy).all() or not np.isfinite(threshold) or abs(xy).max(initial=0) > 1e6:
            return None
        if _backend is None:
            _backend = CudaDistances()
        distances = _backend.distances(xy, offsets, a, b)
        # Near the boundary keep the pair for GEOS; never round into acceptance.
        epsilon = 1e-7 * (1 + abs(xy).max(initial=0))
        keep = ~np.isfinite(distances) | (distances <= max(0., threshold) + epsilon)
        _metrics['batches'] += 1
        _metrics['pairs'] += len(a)
        _metrics['rejected'] += int((~keep).sum())
        return a[keep], b[keep]
    except Exception as error:
        _failure = f'{type(error).__name__}: {error}'
        if _backend is not None:
            try:
                _backend.pool.free_all_blocks()
            except Exception:
                pass  # even a damaged CUDA context must fall back to CPU
        return None
    finally:
        _metrics['seconds'] += time.perf_counter() - started


def self_test(output):
    """Release probe: actual GPU distances plus exact CPU DRC equivalence."""
    import json
    from pathlib import Path
    from weaveengine.board import Board, Rules
    from weaveengine.realize.drc import check
    board = Board.rectangle(100, 100, Rules(.2, .2))
    lines = {i: [(10., 10. + i * .3), (80., 40. + i * .3)] for i in range(80)}
    lines[80] = [(50., 5.), (50., 90.)]
    nets = {i: i for i in lines}
    with scope(False):
        cpu = check(board, lines, nets)
    with scope(True):
        accelerated = check(board, lines, nets)
    signature = lambda values: sorted((v.kind, v.wires, round(v.distance, 8), round(v.required, 8)) for v in values)
    report = dict(status(), cpu_equal=signature(cpu) == signature(accelerated), violations=len(cpu))
    report['passed'] = report['cpu_equal'] and report['batches'] > 0 and report['fallback_reason'] is None
    Path(output).write_text(json.dumps(report, indent=2), encoding='utf-8')
    return 0 if report['passed'] else 1
