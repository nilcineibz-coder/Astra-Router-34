import gc
import multiprocessing
import pickle
from types import SimpleNamespace

from weaveengine import cold, saved_checkpoint
from weaveengine.board import Board
from weaveengine.router import Result
from weaveengine.settings import Settings


def _held_cursor(log, ready, go, answer):
    ready.set()
    if go.wait(15):
        answer.put(list(log.iter_from(len(log) - 2)))


def test_portable_logs_open_lazily_and_a_spawned_reader_pins_its_generation(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    source = tmp_path / "placa.dsn"
    source.write_text("identidade")
    settings, design = Settings(), SimpleNamespace(fabrication=None)
    r = Result(Board.rectangle(3, 3), [], {}, {}, {}, {}, [], [])
    entries = [dict(kind="flip", e=i) for i in range(8000)] + [dict(kind="delete", pad=123)]
    r.kept = dict(maps=[1], snapshot={"portable": True}, logs=[entries])
    r.stats.update(bounded_checkpoint=True, routed=1)
    owner = saved_checkpoint.begin(source)
    assert saved_checkpoint.write(source, settings, design, r, None, owner)
    with monkeypatch.context() as patch:
        patch.setattr(cold.ForwardLog, "iter_from", lambda *_: (_ for _ in ()).throw(AssertionError("leitura prematura")))
        _, restored, _, _ = saved_checkpoint.load(source)
        assert len(pickle.dumps(restored.kept)) < 10000
        log = restored.kept["logs"][0]
        assert isinstance(log, cold.ForwardLog) and len(log) == len(entries)
    old = log.data.parent
    ctx = multiprocessing.get_context("spawn")
    ready, go, answer = ctx.Event(), ctx.Event(), ctx.Queue()
    child = ctx.Process(target=_held_cursor, args=(log, ready, go, answer))
    child.start()
    try:
        assert ready.wait(12)
        r.kept["logs"] = [[dict(kind="flip", e=42)]]
        assert saved_checkpoint.write(source, settings, design, r, None, owner)
        assert list(log.iter_from(len(log)-1)) == [entries[-1]]
        cold.detach(restored.kept)
        assert restored.kept["logs"][0][-1] == entries[-1]
        del restored, log
        gc.collect()
        assert old.exists()
        go.set()
        assert answer.get(timeout=15) == entries[-2:]
        child.join(timeout=10)
        assert child.exitcode == 0
    finally:
        go.set()
        if child.is_alive():
            child.terminate()
        child.join()
        answer.close()
    _, current, _, _ = saved_checkpoint.load(source)
    assert list(current.kept["logs"][0]) == [dict(kind="flip", e=42)] and not old.exists()
