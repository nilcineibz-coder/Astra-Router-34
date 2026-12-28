"""Native routing behind MCP. Only the host chooses the source and work directory."""
import copy
import math
import multiprocessing
import shutil
import sys
import tempfile
import threading
import time
from contextlib import redirect_stdout
from pathlib import Path

from weaveengine.io.easyeda_project import NATIVE_SUFFIXES
from weaveengine.io.easyeda_routing import ProjectBoard
from weaveengine.settings import Settings


def _progress(event):
    """Discard geometry, arbitrary logs and provisional topological counts."""
    kind = event["type"]
    if kind == "checkpoint":
        return dict(valid=int(event["valid"]), total=int(event["total"]))
    if kind == "execution":
        return dict(stage=event["stage"][:40], reason=event.get("reason", "")[:80])
    if kind == "search_operation":
        return dict(operation=event["operation"][:80], action=event.get("action", "")[:40])
    if kind == "negotiation_round":
        return dict(operation="negotiation", action="", round=int(event["round"]))


def _preview(event):
    """Keep rough geometry local. A snapshot is never a validated connection count."""
    def point(p):
        x, y = map(float, p)
        if not (math.isfinite(x) and math.isfinite(y)):
            raise ValueError("Coordenada inválida na prévia")
        return [x, y]

    return dict(rough=True, variant=int(event["variant"]), overflow=int(event["overflow"]),
                routed=int(event["routed"]), total=int(event["total"]), rounds=int(event["rounds"]),
                wires=[[int(layer), int(net), [point(p) for p in path]]
                       for layer, net, path in event["wires"]],
                open=[[point(a), point(b)] for a, b in event["open"]],
                vias=[point(p) for p in event["vias"]])


class _LiveFeed:
    """One replaceable picture. A stalled display cannot stall the result pipe."""

    def __init__(self, ctx, callback, wanted):
        self.callback, self.wanted = callback, wanted
        # Advisory single byte, read by the spawned process. No UI or callable
        # is serialized or run in the search process.
        self.enabled = ctx.RawValue("b", 0)
        self.changed = threading.Condition()
        self.progress = self.frame = None
        self.thread = threading.Thread(target=self._run, name="astra-live-feed", daemon=True)

    def update(self, progress, frame=None):
        with self.changed:
            self.progress = progress
            if frame is not None:
                self.frame = frame
            self.changed.notify()

    def _run(self):
        refresh = 0.
        while True:
            now = time.monotonic()
            if now >= refresh:
                try:
                    self.enabled.value = self.wanted is None or bool(self.wanted())
                except Exception:
                    self.enabled.value = 0
                refresh = now + 1.
            with self.changed:
                if self.progress is None:
                    self.changed.wait(max(0., refresh - time.monotonic()))
                    continue
                state, frame = self.progress, self.frame
                self.progress = self.frame = None
            end = state["status"] in ("completed", "failed")
            try:
                self.callback(state, frame if self.enabled.value and not end else None)
            except Exception:
                pass  # Mirroring is optional, never a routing failure.
            if end:
                # The callback may capture this job and the previous checkpoint.
                self.callback = self.wanted = None
                return
            del frame


def _run(source, settings, directory, cancel, sender, live=None):
    """Run in a fresh interpreter with no GUI checkpoint publisher."""
    from weaveengine import accel, parallel, session

    parallel._orphaned()  # also stop if the MCP process exits abnormally
    with sender, redirect_stdout(sys.stderr):
        next_frame = 0.

        def publish(event):
            nonlocal next_frame
            if update := _progress(event):
                sender.send(("progress", update))
            elif (live is not None and live.value and event["type"] == "snapshot"
                  and time.monotonic() >= next_frame):
                next_frame = time.monotonic() + 1.
                try:
                    sender.send(("frame", _preview(event)))
                except Exception:
                    pass  # A malformed optional picture must not reject valid copper.

        try:
            # The engine may write emergency files beside its input. The host
            # supplies a frozen project snapshot, including its selected revision.
            if Path(source).is_symlink() or directory.is_symlink() or directory.is_junction():
                raise ValueError("Link na origem ou na pasta de execução.")
            directory.mkdir(parents=True, exist_ok=True)
            folder = Path(tempfile.mkdtemp(prefix="job-", dir=directory))
            path = folder / ("placa" + Path(source).suffix.lower())
            shutil.copyfile(source, path)
            board = ProjectBoard.select(str(path), source.uid, source.revision)
            if not cancel.is_set():
                sender.send(("progress", dict(compiled=bool(accel.check().compiled))))
            result, design, want = session.route_design(board, settings, events=publish, cancel_event=cancel)
            if (result.violations or not result.stats.get("final_drc_ok")
                    or not result.stats.get("final_accepted")):
                sender.send(("error", "O cobre não passou na validação final."))
                return
            stats = result.stats
            execution = stats["execution"]
            final = dict(status="completed", stage="complete", valid=int(stats["routed"]),
                         total=int(stats["connections"]), cancelled=bool(execution["cancelled"]),
                         reason=execution["search_stop_reason"][:80])
            summary = result.summary()
            summary.kept = None  # the search journal does not belong to the MCP session
            sender.send(("done", (final, (design, summary, settings, want))))
        except Exception as exc:
            # The exception text may contain project content, file paths or a traceback.
            # Keep these diagnostics on the local machine, outside tool responses.
            import traceback
            try:
                with (directory / "erro-local.txt").open("x", encoding="utf-8") as stream:
                    traceback.print_exc(file=stream)
            except OSError:
                pass
            sender.send(("error", f"Falha no roteamento ({type(exc).__name__}). Verifique a revisão e as regras da placa."))


class RoutingJob:
    """One bounded search, with a single in-memory, validated output for the host."""

    def __init__(self, source: ProjectBoard, settings: Settings, directory: Path,
                 minutes: int, workers: int, optimization_minutes: int = 0):
        if (not isinstance(source, ProjectBoard) or not getattr(source, "uid", None)
                or not getattr(source, "revision", None) or source.redo
                or Path(source).suffix.lower() not in NATIVE_SUFFIXES):
            raise ValueError("Selecione uma placa EasyEDA preservando o cobre existente.")
        if settings.ignore_keepouts or settings.native_plane_validation:
            raise ValueError("A busca EasyEDA exige áreas proibidas ativas e validação interna.")
        if (type(minutes) is not int or minutes < 1 or type(optimization_minutes) is not int
                or optimization_minutes < 0 or type(workers) is not int or not 1 <= workers <= 6):
            raise ValueError("Use minutos inteiros, busca positiva, otimização não negativa e 1 a 6 trabalhadores.")
        run = copy.deepcopy(settings)
        run.execution_mode = "phased"
        run.search_time_limit = minutes
        run.optimization_time_limit = optimization_minutes
        run.workers = workers
        run.validate()
        self._args = source, run, directory
        self._lock = threading.Lock()
        self._state = dict(status="running", stage="starting", operation="", action="",
                           valid=0, total=0, best=0, reason="", cancelled=False)
        self._started = self._ended = None
        self._reader = None
        self.checkpoint = None
        self.on_live = self.want_live = self._live = None

    def start(self):
        if self._started is not None:
            raise RuntimeError("Esta execução já foi iniciada.")
        ctx = multiprocessing.get_context("spawn")
        self._cancel = ctx.Event()
        receiver, sender = ctx.Pipe(duplex=False)
        if self.on_live is not None:
            try:
                self._live = _LiveFeed(ctx, self.on_live, self.want_live)
            except (OSError, RuntimeError, MemoryError):
                self._live = None
            self.on_live = self.want_live = None
        signal = self._live.enabled if self._live else None
        self._process = ctx.Process(target=_run, args=(*self._args, self._cancel, sender, signal), daemon=False)
        self._started = time.monotonic()
        try:
            self._process.start()
            if self._live:
                try:
                    self._live.thread.start()
                except (OSError, RuntimeError, MemoryError):
                    self._live = None
                else:
                    self._live.update(self.poll())
            # A synchronous pipe must be drained even if the client never polls.
            self._reader = threading.Thread(target=self._receive, args=(receiver,), daemon=True)
            self._reader.start()
        except BaseException:
            receiver.close()
            if self._process.pid is not None:
                self._process.terminate()
                self._process.join()
            self._reader = None
            self._state.update(status="failed", error="Não foi possível iniciar o roteador.")
            self._ended = time.monotonic()
            if self._live:
                self._live.update(self.poll())
            raise
        finally:
            sender.close()

    def _receive(self, receiver):
        checkpoint = None
        error = "O processo de roteamento terminou sem resultado validado."
        try:
            with receiver:
                while True:
                    kind, message = receiver.recv()
                    if kind == "done":
                        final, checkpoint = message
                        break
                    if kind == "error":
                        error = message
                        break
                    if kind == "progress":
                        with self._lock:
                            self._state.update(message)
                            self._state["best"] = max(self._state["best"], self._state["valid"])
                    if self._live:
                        self._live.update(self.poll(), message if kind == "frame" else None)
                    del message
        except (EOFError, OSError):
            pass
        finally:
            self._process.join()
            with self._lock:
                self._ended = time.monotonic()
                if checkpoint is None or self._process.exitcode != 0:
                    self._state.update(status="failed", error=error)
                else:
                    self._state.update(final, best=max(final["valid"], self._state["best"]))
                    self.checkpoint = checkpoint
            if self._live:
                self._live.update(self.poll())
                self._live.thread.join(timeout=2.)

    def poll(self) -> dict:
        with self._lock:
            if self._started is None:
                raise RuntimeError("A execução ainda não foi iniciada.")
            return dict(self._state, elapsed_seconds=round((self._ended or time.monotonic()) - self._started, 2))

    def stop(self):
        with self._lock:
            if self._started is not None and self._state["status"] == "running":
                self._state.update(status="stopping")
                self._cancel.set()
                if self._live:
                    elapsed = round(time.monotonic() - self._started, 2)
                    self._live.update(dict(self._state, elapsed_seconds=elapsed))

    def close(self):
        """Allow final validation before falling back to termination on host shutdown."""
        if self._reader is None:
            return
        self.stop()
        self._reader.join(timeout=15)
        if self._reader.is_alive():
            if self._process.is_alive():
                self._process.terminate()
            self._reader.join(timeout=3)
            if self._process.is_alive():
                self._process.kill()
            self._reader.join()
        self._process.close()
        self._reader = None
