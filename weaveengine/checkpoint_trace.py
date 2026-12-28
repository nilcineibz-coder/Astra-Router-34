"""Optional per-process checkpoint audit for bounded benchmark runs."""
import os
import time
from functools import lru_cache

_DIRECTORY = os.environ.get("WEAVEENGINE_CHECKPOINT_TRACE")


@lru_cache(maxsize=1)
def _stream(pid):
    return open(os.path.join(_DIRECTORY, f"{pid}.tsv"), "a", encoding="ascii", buffering=1)


def trace(variant, phase, action, deadline):
    if _DIRECTORY:
        # The deadline controller can terminate a variant between observations.
        # Each completed line must therefore survive abrupt process exit.
        try:
            print(time.perf_counter_ns(), time.time_ns(), time.monotonic(), deadline,
                  variant, phase, action, sep="\t", file=_stream(os.getpid()))
        except OSError:
            pass  # A broken measurement destination must not change routing.

