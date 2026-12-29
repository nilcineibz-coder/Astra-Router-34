"""Default to the bundled native backend for the portable desktop build."""
import os
import sys

os.environ.setdefault("WEAVEENGINE_CORE_BACKEND", "rust")
if "--self-test" in sys.argv and sys.stdout is None:
    # The windowed exe has no console. Only the explicit self-test writes a diagnostic log.
    import tempfile
    sys.stdout = sys.stderr = tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", prefix="Astra41-test-", suffix=".log", delete=False, buffering=1)
