"""Latest validated routing for a board, in the application's private data directory."""
from contextlib import closing, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
import hashlib
import os
from pathlib import Path
import pickle
import shutil
import sqlite3
import tempfile
import uuid
import weakref

from weaveengine import cold
from weaveengine.filelock import FileLock
from weaveengine.resume import stamp_resume, verify_resume


_publisher = ContextVar("routing_checkpoint_publisher", default=None)


@contextmanager
def capture(source, settings, owner, notify):
    """Scope persistence to the GUI's coordinator process."""
    identity = stamp_resume({}, None, source, settings) if owner else None
    best = -1

    def publish(design, result, want, *, final=False):
        nonlocal best
        valid = result.stats.get("routed", 0)
        if valid < best:
            return False
        try:
            if write(source, settings, design, result, want, owner, final=final, identity=identity):
                best = valid
                notify(dict(type="checkpoint_saved", valid=valid))
                return True
        except Exception as error:
            notify(dict(type="note", text=f"Could not save the checkpoint to disk. {error}"))
        return False
    publish.owner = owner
    publish.identity = identity
    token = _publisher.set(publish if owner else None)
    try:
        yield
    finally:
        _publisher.reset(token)


def publisher():
    return _publisher.get()


def directory(source):
    # Each experiment has a separate checkpoint namespace. Standard GUI sessions
    # continue to use the per-project directory in the user's local profile.
    if getattr(source, "study_folder", None):
        return Path(source.study_folder) / "checkpoint"
    path = os.path.normcase(os.path.realpath(source))
    key = hashlib.sha256((path + "\0" + getattr(source, "uid", "")).encode()).hexdigest()
    local = Path(os.environ.get("LOCALAPPDATA") or os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share")
    if os.name == "nt":
        # A redirected profile can exceed MAX_PATH once board and generation IDs are added.
        absolute = str(local.resolve())
        if not absolute.startswith("\\\\?\\"):
            local = Path("\\\\?\\UNC\\" + absolute[2:] if absolute.startswith("\\\\") else "\\\\?\\" + absolute)
    return local / "WeaveEngine" / "checkpoints" / key


@contextmanager
def _locked(folder, *, timeout=120):
    folder.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(folder / "index.sqlite", timeout=timeout)) as db:
        with db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("CREATE TABLE IF NOT EXISTS current (id INTEGER PRIMARY KEY, owner TEXT, bundle TEXT)")
            yield db


def _collect(folder, current):
    """Called under the index lock; the OS releases reader locks even after a crash."""
    for bundle in folder.glob("saved-*"):
        if bundle.name == current or not bundle.is_dir():
            continue
        for reader in bundle.glob("reader-*"):
            lock = FileLock(reader)
            if not lock.try_acquire():
                break
            lock.release()
        else:
            shutil.rmtree(bundle, ignore_errors=True)


def _release(bundle, lock, pid):
    if pid != os.getpid():  # a forked descendant does not own its parent's lock
        return
    lock.release()
    try:
        Path(lock.path).unlink(missing_ok=True)
        # A reader may die while this same thread is already publishing. A
        # busy index can be cleaned on its next load or publication.
        if bundle.is_dir():
            with _locked(bundle.parent, timeout=0) as db:
                row = db.execute("SELECT bundle FROM current WHERE id=1").fetchone()
                _collect(bundle.parent, row[0] if row else None)
    except (OSError, sqlite3.Error):
        pass


class _Reader:
    """A live result keeps its generation, journal cursors and native proof."""
    def __init__(self, bundle):
        self.bundle = bundle
        lock = FileLock(bundle / ("reader-" + uuid.uuid4().hex))
        if not lock.try_acquire():
            raise OSError("Could not lock the checkpoint for reading")
        self.finalizer = weakref.finalize(self, _release, bundle, lock, os.getpid())

    def __deepcopy__(self, memo):
        return self

    def __reduce__(self):
        return _attach_reader, (self.bundle,)


def _attach_reader(bundle):
    with _locked(bundle.parent):
        return _Reader(bundle)


class _ReadState(dict):
    """Keep ordinary dict semantics for legacy consumers and transport by spawn."""


@dataclass(frozen=True)
class _ReadLog(cold.ForwardLog):
    reader: _Reader


def _pins(folder, prefix):
    pinned = {}

    def pin(path):
        if path not in pinned:
            target = folder / f"{prefix}-{len(pinned)}"
            try:
                os.link(path, target)
            except OSError:
                shutil.copyfile(path, target)
            pinned[path] = target
        return pinned[path]
    return pin


def freeze_logs(logs, folder):
    """Retain immutable log cursors or stream a previously portable history."""
    pin = _pins(folder, "journal")
    return [cold.ForwardLog(pin(log.data), pin(log.offsets), len(log))
            if isinstance(log, cold.ForwardLog) else cold.store_forward(log, folder, lane)
            for lane, log in enumerate(logs)]


def begin(source):
    """Only the most recently started run for this board can publish checkpoints."""
    owner = uuid.uuid4().hex
    with _locked(directory(source)) as db:
        db.execute("INSERT INTO current VALUES(1,?,NULL) ON CONFLICT(id) DO UPDATE SET owner=excluded.owner", (owner,))
    return owner


def write(source, settings, design, result, want, owner, *, final=False, identity=None):
    state = result.kept
    if not state or not state.get("maps") or not state.get("snapshot") or result.violations:
        return False
    if not (result.stats.get("final_accepted") if final else result.stats.get("bounded_checkpoint")):
        return False
    folder = directory(source)
    bundle = None
    try:
        with _locked(folder) as db:
            row = db.execute("SELECT owner,bundle FROM current WHERE id=1").fetchone()
            if row is None or row[0] != owner:
                return False
            bundle = Path(tempfile.mkdtemp(prefix="saved-", dir=folder))
            pin = _pins(bundle, "resource")

            def display(item):
                view = item.summary()
                view.kept = None
                view.stats = dict(view.stats)
                if isinstance(ref := view.stats.get("_fanout_details"), cold.Stored):
                    view.stats["_fanout_details"] = cold.Stored(pin(ref.path))
                if proof := view.native_proof:
                    src = Path(proof.artifact_dir)
                    dest = bundle / ("proof-" + proof.identity_sha256)
                    if not dest.is_dir():
                        shutil.copytree(src, dest)
                    view.native_proof = replace(proof, artifact_dir=str(dest))
                    view.stats["native_validation"] = view.native_proof.summary()
                return view

            visible = display(result)
            baseline = display(state["validated_result"]) if final and "validated_result" in state else visible
            saved = dict(state, **(identity or stamp_resume({}, None, source, settings)))
            saved["validated_result"] = baseline
            saved["relaxed"] = bool((design.fabrication or {}).get("relaxed"))
            # Keep the backing archive and the immutable index at this exact
            # cursor. New appends in the running worker cannot change that view.
            saved["logs"] = freeze_logs(state["logs"], bundle)
            with (bundle / "routing.pkl").open("xb") as stream:
                pickle.dump((design, visible, settings, want, saved), stream, protocol=5)
                stream.flush()
                os.fsync(stream.fileno())
            db.execute("UPDATE current SET bundle=? WHERE id=1", (bundle.name,))
    except BaseException:
        if bundle is not None:
            shutil.rmtree(bundle, ignore_errors=True)
        raise
    # Commit the pointer before collecting the old generation. An interrupted
    # transaction must never roll back to a directory that was already erased.
    with _locked(folder) as db:
        current, = db.execute("SELECT bundle FROM current WHERE id=1").fetchone()
        _collect(folder, current)
    return True


def load(source, *, owner=None):
    """Read only a checkpoint created by this application in its own data store."""
    folder = directory(source)
    if not (folder / "index.sqlite").exists():
        return None
    with _locked(folder) as db:
        row = db.execute("SELECT bundle,owner FROM current WHERE id=1").fetchone()
        if row is None or row[0] is None or (owner is not None and row[1] != owner):
            return None
        bundle = folder / row[0]
        reader = _Reader(bundle)
        _collect(folder, row[0])
    with (bundle / "routing.pkl").open("rb") as stream:
        design, result, settings, want, state = pickle.load(stream)
    # An old pickle inherits today's class default unless we recover the
    # original setting explicitly, before verification and the GUI resume prompt.
    if getattr(source, "uid", None) and "balanceamento_camadas" not in vars(settings):
        settings.balanceamento_camadas = False
    verify_resume(source, settings, state)
    result.kept = _ReadState(state)
    result.kept.reader = reader
    result.kept["logs"] = [_ReadLog(log.data, log.offsets, len(log), reader)
                           if isinstance(log, cold.ForwardLog) else log for log in state["logs"]]
    for item in (result, state["validated_result"]):
        if ref := item.stats.pop("_fanout_details", None):
            rejections = ref.load()
            for row in item.stats.get("priority_fanout", ()):
                if row["pad"] in rejections:
                    row["rejections"] = rejections[row["pad"]]
    return design, result, settings, want
