"""Backend selection shared by GUI, CLI and spawned workers."""
import os


def backend(value=None):
    if value is None:
        value = os.environ.get("WEAVEENGINE_CORE_BACKEND", "python")
    if value not in ("python", "rust"):
        raise ValueError(f"Unknown WeaveEngine core backend: {value!r}")
    return value
