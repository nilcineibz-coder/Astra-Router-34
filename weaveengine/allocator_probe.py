"""Read CPython's allocator counters without printing over the event stream."""
import os
import re
import sys
import tempfile
from threading import Lock


_capture = Lock()


def _count(pattern, output):
    match = re.search(pattern, output, re.MULTILINE)
    return int(match[1].replace(",", "")) if match else None


def allocator_report():
    stats = getattr(sys, "_debugmallocstats", None)
    mode = os.environ.get("PYTHONMALLOC", "default")
    if stats is None:
        return {"mode": mode, "available": False}
    # CPython writes to C stderr, independently of sys.stderr.
    with _capture, tempfile.TemporaryFile() as stream:
        original = os.dup(2)
        try:
            os.dup2(stream.fileno(), 2)
            stats()
        finally:
            os.dup2(original, 2)
            os.close(original)
        stream.seek(0)
        report = stream.read().decode("ascii", errors="replace")
    arenas = _count(r"^# arenas allocated current\s*=\s*([0-9,]+)", report)
    occupied = _count(r"^# bytes in allocated blocks\s*=\s*([0-9,]+)", report)
    pools = re.search(r"^\s*([0-9,]+) unused pools?\s*\*\s*([0-9,]+) bytes\s*=\s*([0-9,]+)",
                      report, re.MULTILINE)
    return {"mode": mode, "available": arenas is not None,
            "current_arenas": arenas, "allocated_block_bytes": occupied,
            "unused_pools": int(pools[1].replace(",", "")) if pools else None,
            "unused_pool_bytes": int(pools[3].replace(",", "")) if pools else None}
