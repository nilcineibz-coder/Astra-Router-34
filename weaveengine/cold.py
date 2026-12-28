"""Run-owned storage for routing data that is rarely read."""
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
import os
import pickle
import struct
import tempfile
import threading
import time


_directory = ContextVar("routing_cold_directory", default=None)
_handles = ContextVar("routing_cold_handles", default=None)
_offset = struct.Struct("<Q")
_header = struct.Struct("<IQ")
_buffer = 64 * 1024


def directory():
    return _directory.get()


@contextmanager
def scope(path):
    token = _directory.set(Path(path) if path else None)
    handles = []
    handle_token = _handles.set(handles)
    try:
        yield
    finally:
        try:
            for handle in reversed(handles):
                handle.close()
        finally:
            _handles.reset(handle_token)
            _directory.reset(token)


@contextmanager
def run_folder():
    temp = None
    if os.name == "nt":
        local = Path(os.environ["LOCALAPPDATA"])
        temp = local / "Temp" if local.drive.casefold() == "c:" else Path("C:/Windows/Temp")
    root = tempfile.TemporaryDirectory(prefix="weave-cold-", dir=temp)
    try:
        yield root.name
    finally:
        # On cancellation the orphaned workers can still be closing their
        # handles while the owning process unwinds.
        for attempt in range(30):
            try:
                root.cleanup()
                break
            except PermissionError:
                if attempt == 29:
                    raise
                time.sleep(.1)


def _temporary(prefix, folder=None):
    fd, path = tempfile.mkstemp(prefix=prefix, dir=folder or directory())
    os.close(fd)
    return Path(path)


@dataclass(frozen=True)
class Stored:
    path: Path

    def load(self):
        with self.path.open("rb") as stream:
            return pickle.load(stream)

    def remove(self):
        self.path.unlink(missing_ok=True)


def save(value, prefix="checkpoint-", *, folder=None):
    path = _temporary(prefix, folder)
    try:
        with path.open("wb") as stream:
            pickle.dump(value, stream, protocol=5)
    except BaseException:
        path.unlink(missing_ok=True)
        raise
    note_write(path, folder=folder)
    return Stored(path)


def spill_workspace(layers, folder):
    """Back the live search tables with files, preserving layout and values."""
    written = 0
    for layer in layers:
        tables = layer.pmap.__dict__.get("_kernel_tables")
        if tables is None:
            continue
        for workspace in (tables, getattr(tables, "reach", None)):
            if workspace is not None:
                written += _spill_arrays(workspace, folder)
    pool = getattr(layers[0].pmap, "_search_buffers", None) if layers else None
    if pool is not None and (idle := pool.take_idle()) is not None:
        try:
            written += _spill_arrays(idle[2], folder)
        finally:
            pool.put_idle(idle)
    return written


def _spill_arrays(workspace, folder):
    import numpy as np
    import shutil

    written = 0
    for name in list(vars(workspace)):
        array = getattr(workspace, name)
        if not isinstance(array, np.ndarray) or isinstance(array, np.memmap) or array.nbytes < _buffer:
            continue
        if shutil.disk_usage(folder).free < array.nbytes:
            raise OSError("Espaço livre insuficiente para transferir a tabela de busca")
        path = _temporary("search-array-", folder)
        mapped = None
        try:
            mapped = np.memmap(path, dtype=array.dtype, mode="w+", shape=array.shape)
            np.copyto(mapped, array)
            mapped.flush()
        except (OSError, MemoryError):
            if mapped is not None:
                mapped._mmap.close()
            path.unlink(missing_ok=True)
            raise
        setattr(workspace, name, mapped)
        bytes_written = array.nbytes
        del array
        note_write(path, "workspace", folder=folder)
        written += bytes_written
    return written


def _read_entry(stream, position):
    stream.seek(position)
    _, count = _header.unpack(stream.read(_header.size))
    return pickle.loads(stream.read(count))


def note_write(path, kind="writes", *, folder=None):
    if folder := (folder or directory()):
        with (Path(folder) / f"{kind}-{os.getpid()}.bin").open("ab") as counter:
            counter.write(_offset.pack(Path(path).stat().st_size))


@dataclass(frozen=True)
class ForwardLog:
    data: Path
    offsets: Path
    length: int

    def __len__(self):
        return self.length

    def iter_from(self, start=0):
        with self.data.open("rb", buffering=_buffer) as data, self.offsets.open("rb", buffering=_buffer) as index:
            index.seek(start * _offset.size)
            for _ in range(start, self.length):
                yield _read_entry(data, _offset.unpack(index.read(_offset.size))[0])

    def __iter__(self):
        return self.iter_from()


def store_forward(log, folder, lane):
    """Stream a portable layer history to the normal disk journal representation."""
    data = folder / f"layer-{lane}.data"
    index = folder / f"layer-{lane}.offsets"
    count = 0
    with data.open("xb", buffering=_buffer) as entries, index.open("xb", buffering=_buffer) as positions:
        for entry in log:
            payload = pickle.dumps(entry, protocol=5)
            positions.write(_offset.pack(entries.tell()))
            entries.write(_header.pack(lane, len(payload)))
            entries.write(payload)
            count += 1
    return ForwardLog(data, index, count)


@dataclass(frozen=True)
class Rewind:
    position: int


class MapArchive:
    """One append-only archive per routing context. Indexes track active branches."""

    def __init__(self):
        self.path = _temporary(f"map-{os.getpid()}-")
        self.writer = self.path.open("wb", buffering=_buffer)
        self.position = self.flushed = 0
        self.lock = threading.RLock()

    def append(self, lane, value):
        data = pickle.dumps(value, protocol=5)
        with self.lock:
            position = self.position
            self.writer.write(_header.pack(lane, len(data)))
            self.writer.write(data)
            self.position += _header.size + len(data)
            return position

    def flush(self):
        self.writer.flush()
        self.flushed = self.position

    def scan(self):
        """Read the physical history in write order, including rewound branches."""
        with self.lock:
            self.flush()
            end = self.position
        with self.path.open("rb", buffering=_buffer) as stream:
            while stream.tell() < end:
                lane, size = _header.unpack(stream.read(_header.size))
                yield lane, pickle.loads(stream.read(size))

    def close(self):
        self.writer.close()


class MapJournal:
    def __init__(self, archive, lane):
        self.archive = archive
        self.lane = lane
        self.offsets = _temporary(f"index-{os.getpid()}-")
        self.index = self.offsets.open("r+b", buffering=_buffer)
        self.reader = archive.path.open("rb", buffering=_buffer)
        self.length = 0

    def __len__(self):
        return self.length

    def append(self, entry):
        with self.archive.lock:
            position = self.archive.append(self.lane, entry)
            offset = self.length * _offset.size
            if self.index.tell() != offset:
                self.index.seek(offset)
            self.index.write(_offset.pack(position))
            self.length += 1

    def pop(self):
        with self.archive.lock:
            if not self.length:
                raise IndexError("pop from empty map journal")
            self.length -= 1
            self.index.seek(self.length * _offset.size)
            position = _offset.unpack(self.index.read(_offset.size))[0]
            if position >= self.archive.flushed:
                self.archive.flush()
            entry = _read_entry(self.reader, position)
            self.archive.append(self.lane, Rewind(position))
            return entry

    def portable(self):
        with self.archive.lock:
            self.archive.flush()
            self.index.flush()
            offsets = _temporary(f"mark-{os.getpid()}-")
            with self.offsets.open("rb", buffering=_buffer) as src, offsets.open("wb", buffering=_buffer) as dst:
                remaining = self.length * _offset.size
                while remaining:
                    block = src.read(min(remaining, _buffer))
                    if not block:
                        raise EOFError("map journal index")
                    dst.write(block)
                    remaining -= len(block)
            return ForwardLog(self.archive.path, offsets, self.length)

    def __iter__(self):
        with self.archive.lock:
            self.archive.flush()
            self.index.flush()
            yield from ForwardLog(self.archive.path, self.offsets, self.length)

    def close(self):
        self.index.close()
        self.reader.close()


def bind(layers):
    """Open the journals only after a worker has its own copy of the layers."""
    if not directory() or isinstance(layers[0].pmap.__dict__.get("_site_log"), MapJournal):
        return
    archive = MapArchive()
    _handles.get().append(archive)
    for lane, layer in enumerate(layers):
        mapping = layer.pmap.__dict__
        prior = mapping.get("_site_log", ())
        journal = mapping["_site_log"] = MapJournal(archive, lane)
        _handles.get().append(journal)
        for entry in prior:
            journal.append(entry)


def detach(kept):
    """Remove run-local references before returning a portable session result."""
    if kept and any(isinstance(log, ForwardLog) for log in kept["logs"]):
        from weaveengine.topo.sites import forward_entry
        kept["logs"] = [[forward_entry(entry) for entry in log] if isinstance(log, ForwardLog) else log
                        for log in kept["logs"]]


def disk_report():
    totals = {}
    if directory():
        for path in directory().iterdir():
            family = path.name.split("-", 1)[0]
            try:
                totals[family] = totals.get(family, 0) + path.stat().st_size
            except FileNotFoundError:
                continue
    return totals


def write_report(disk=None):
    """Cumulative payload written, including checkpoints already superseded."""
    disk = disk if disk is not None else disk_report()
    def sum_writes(kind):
        result = 0
        if directory():
            for path in directory().glob(f"{kind}-*.bin"):
                try:
                    data = path.read_bytes()
                except FileNotFoundError:
                    continue
                result += sum(value for (value,) in _offset.iter_unpack(data[:len(data) // _offset.size * _offset.size]))
        return result

    return dict(snapshots=sum_writes("writes"), journal=disk.get("map", 0), saved_indexes=disk.get("mark", 0),
                parked_layers=sum_writes("writepark"))
