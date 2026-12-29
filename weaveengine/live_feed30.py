"""Read-only live view of an MCP workspace, scoped to this Windows account and install.

Only bounded drawing data crosses processes. The snapshot files never enter the
router, a project, a resume checkpoint or an MCP response.
"""
from __future__ import annotations

import functools
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import secrets
import threading
import time
import zlib

ROOT = Path(__file__).resolve().parents[1]
CHANNEL = re.compile(r"[a-f0-9]{24}")
PICTURE = re.compile(r"[a-f0-9]{20}\.z")
LIMIT = 64 * 1024 * 1024


def location(root=ROOT):
    account = Path(os.environ.get("LOCALAPPDATA") or Path.home() / ".local/share")
    tag = hashlib.sha256(os.path.normcase(str(Path(root).resolve())).encode()).hexdigest()[:16]
    return account / "Astra41" / "live" / tag


def _safe(p):
    return not p.is_symlink() and not getattr(p, "is_junction", lambda:False)()


def _alive(pid):
    if type(pid) is not int or pid <= 0:
        return False
    if pid == os.getpid():
        return True
    if os.name == "nt":
        import ctypes
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        k.OpenProcess.restype = ctypes.c_void_p
        h = k.OpenProcess(0x100000, False, pid)
        if not h:
            return ctypes.get_last_error() == 5
        try:
            return k.WaitForSingleObject(ctypes.c_void_p(h), 0) == 258
        finally:
            k.CloseHandle(ctypes.c_void_p(h))
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _publish(path, data):
    tmp = path.with_name(path.name + ".part")
    try:
        with tmp.open("xb") as f:
            f.write(data)
        for i in range(5):
            try:
                os.replace(tmp, path)
                return
            except PermissionError:
                if i == 4:
                    raise
                time.sleep(.006)
    finally:
        tmp.unlink(missing_ok=True)


def _encode(data):
    return json.dumps(data, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode()


def _retire(folder, keep=()):
    if not _safe(folder) or not CHANNEL.fullmatch(folder.name):
        return
    for p in folder.iterdir():
        name = p.name.removesuffix(".part")
        if p.name not in keep and (PICTURE.fullmatch(name) or name in ("now.json", "watch")) and _safe(p):
            try:
                p.unlink(missing_ok=True)
            except OSError:
                pass
    if not keep:
        try:
            folder.rmdir()
        except OSError:
            pass


def channels(root=ROOT):
    out = {}
    path = location(root)
    if not path.is_dir() or not _safe(path):
        return out
    for folder in path.iterdir():
        if not CHANNEL.fullmatch(folder.name) or not _safe(folder):
            continue
        try:
            f = folder / "now.json"
            if not _safe(f) or f.stat().st_size > 32768:
                continue
            row = json.loads(f.read_bytes())
            if not isinstance(row, dict) or row.get("id") != folder.name or row.get("version") != 1:
                continue
            if not _alive(row.get("pid")):
                if type(row.get("pid")) is int:
                    _retire(folder)
                continue
            if (isinstance(row.get("board"), str) and isinstance(row.get("client"), str)
                    and type(row.get("updated")) in (float, int)
                    and all(isinstance(row.get(k), str) and PICTURE.fullmatch(row[k])
                            for k in ("base","original","surface","frame"))):
                out[folder.name] = row
        except (OSError, ValueError, RecursionError):
            continue
    return out


def watching(folder):
    mark = folder / "watch"
    if _safe(folder) and _safe(mark):
        mark.touch(exist_ok=True)


def picture(folder, name):
    if not PICTURE.fullmatch(name) or not _safe(folder) or not _safe(folder / name):
        raise ValueError("Identificador do desenho inválido.")
    with (folder / name).open("rb") as f:
        blob = f.read(LIMIT + 1)
    if len(blob) > LIMIT:
        raise ValueError("Limite do desenho excedido.")
    dec = zlib.decompressobj()
    raw = dec.decompress(blob, LIMIT+1)
    if len(raw) > LIMIT or not dec.eof:
        raise ValueError("Desenho incompleto.")
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("Desenho inválido.")
    return data


def _best_effort(fn):
    @functools.wraps(fn)
    def run(self, *args, **kwargs):
        try:
            with self._lock:
                if not self._closed:
                    return fn(self, *args, **kwargs)
        except Exception as e:
            # No project data, tokens or wire coordinates in the logs.
            if not self._warned:
                logging.getLogger(__name__).warning("Monitor MCP indisponível (%s)", type(e).__name__)
                self._warned = True
    return run


def _counts(cp):
    from weaveengine.execution import connection_counts
    r = cp[1]
    if "checkpoint_pad_groups" in r.stats:
        valid, total = connection_counts(r.stats["checkpoint_pad_groups"])
    else:
        valid, total = r.stats.get("routed", 0), r.stats.get("connections", 0)
    return dict(valid=valid, total=total, vias=len(r.vias)+sum(bool(o.via) for o in r.board.obstacles),
                drc=bool(r.stats.get("final_drc_ok")) and not r.violations)


class LiveFeed:
    """One visual channel per open MCP session, independent of network credentials."""

    def __init__(self, root, transport, client):
        name = re.sub(r"[^\w .()/-]", "", str(client))[:42].strip() or "Cliente MCP"
        self._id = secrets.token_hex(12)
        self.folder = location(root) / self._id
        self._lock = threading.Lock()
        self._client = name + " · " + transport
        self._state = {}
        self._closed = self._warned = False
        self._seq = 0
        self._job = None
        self._last = self._picture_at = 0

    def _write(self, data):
        filename = secrets.token_hex(10) + ".z"
        payload = _encode(data)
        if len(payload) > LIMIT:
            raise ValueError("Limite do desenho excedido.")
        _publish(self.folder / filename, zlib.compress(payload, 1))
        return filename

    def _commit(self, **fields):
        self._seq += 1
        row = dict(self._state, **fields)
        row.update(id=self._id, pid=os.getpid(), client=self._client, version=1,
                   seq=self._seq, updated=time.time())
        _publish(self.folder / "now.json", _encode(row))
        self._state = row
        self._last = time.monotonic()
        keep = {row[k] for k in ("base", "original", "surface", "frame")}
        _retire(self.folder, keep | {"now.json","watch"})

    def _new_board(self, active, phase):
        from weaveengine.live_canvas30 import pack_base, pack_frame
        self.folder.mkdir(parents=True, exist_ok=True)
        self._state = {}
        cp = active["checkpoint"]
        base = self._write(pack_base(cp))
        original = self._write(pack_frame(cp))
        counts = _counts(cp)
        self._commit(phase=phase, board=active["board"][-180:], source=active["origin"],
                     base=base, surface=base, original=original, frame=original,
                     metrics=counts, initial=counts, changes=None, progress={}, preview=None,
                     busy="", error="", note="")

    def _reset(self, phase, **extras):
        state = self._state
        self._commit(surface=state["base"], frame=state["original"], phase=phase,
                     metrics=state["initial"], preview=None, progress={}, changes=None,
                     busy="", note="", error="", **extras)

    def _candidate(self, cp, prior, phase, automatic, progress=None):
        from weaveengine.live_canvas30 import pack_base, pack_frame
        new = pack_frame(cp, previous=prior)
        counts = _counts(cp)
        surface = self._write(pack_base(cp)) if automatic else self._state["base"]
        changes = dict(wires=new.get("delta_wires", 0), vias=new.get("delta_vias", 0),
                       automatic=automatic)
        self._commit(surface=surface, frame=self._write(new), phase=phase, metrics=counts,
                     preview=None, progress=progress or {}, changes=changes, busy="", error="", note="")

    @_best_effort
    def begin(self, method):
        if self._state and method in {"open", "propose", "start", "finish", "save", "route_one", "space", "diagnose","start36"}:
            self._commit(busy=method, error="")

    @_best_effort
    def complete(self, ws, method, result, args):
        if method == "open":
            if result.get("opened"):
                self._new_board(ws.active, "base")
            elif self._state:
                self._commit(busy="")
            return
        if not self._state:
            return
        if method == "save":
            self._job = None
            self._new_board(ws.active, "saved")
        elif method == "discard":
            self._job = None
            self._reset("discarded")
        elif method=="poll36" and "job36" not in result:
            if ws.pending is not None:
                self._candidate(ws.pending["checkpoint"],ws.active["checkpoint"],"proposal",False)
            else:
                self._reset("failed")
        elif method in ("review36","picture36") and not self._state.get("busy"):
            self._commit(note=method,error="")
        elif method in ("propose","finish","route_one") and ws.pending is not None:
            self._job = None
            self._candidate(ws.pending["checkpoint"], ws.active["checkpoint"], "proposal",
                            method == "finish", result.get("job"))
        elif method == "route_one":
            self._reset("failed")
        elif method in ("space", "diagnose", "configure"):
            self._commit(busy="", note=method, error="")
        elif method == "finish" and ws.job is None:
            self._job = None
            self._reset("failed")
        elif method in ("start","finish"):
            self._commit(busy="")
        elif method == "read" and not self._state.get("busy"):
            self._commit(note=str(args[0])[:20], error="")
        elif method == "export_json":
            self._commit(note="json", error="")

    @_best_effort
    def failed(self, ws, method):
        if not self._state:
            return
        if method in ("start", "finish") and ws.job is None and ws.pending is None:
            self._job = None
            self._reset("failed")
        elif method in ("open", "start", "finish", "propose", "save","discard","route_one","space","diagnose","configure","poll36","start36"):
            self._commit(busy="", error=method)

    def _watching(self):
        try:
            return not self._closed and -1 < time.time() - (self.folder / "watch").stat().st_mtime < 5
        except OSError:
            return False

    @_best_effort
    def attach(self, job, prior):
        if not self._state:
            return
        self._job = job
        self._reset("running")
        job.want_live = self._watching
        job.on_live = lambda progress, frame: self._update(job, prior, progress, frame)

    @_best_effort
    def _update(self, job, prior, progress, frame):
        if self._job is not job or not self._state:
            return
        phase = progress.get("status", "running")
        # No arbitrary job messages, command arguments or paths reach the panel.
        keys = ("status","stage","operation","round","valid","total","best","elapsed_seconds","cancelled")
        info = {k:progress[k] for k in keys if k in progress}
        if phase == "completed" and job.checkpoint is not None:
            self._candidate(job.checkpoint, prior, "ready", True, info)
            self._job = None
            return
        if phase == "failed":
            self._reset("failed")
            self._job = None
            return
        now = time.monotonic()
        if frame is not None and self._watching() and now - self._picture_at > .75:
            preview = {k:frame.get(k) for k in ("routed","total","variant","overflow","rounds")}
            self._commit(phase=phase, progress=info, frame=self._write(frame), preview=preview,
                         busy="", error="", note="")
            self._picture_at = now
        elif (now-self._last > .6 or phase != self._state["phase"]
              or info.get("valid") != self._state.get("progress",{}).get("valid")):
            self._commit(phase=phase, progress=info, busy="", error="", note="")

    @_best_effort
    def close(self):
        self._closed = True
        self._job = None
        if self.folder.is_dir():
            _retire(self.folder)
