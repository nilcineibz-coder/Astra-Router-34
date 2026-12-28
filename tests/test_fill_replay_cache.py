import copy
import pickle
from time import monotonic
from types import SimpleNamespace

import pytest

from weaveengine import cold, parallel, router
from weaveengine.board import Board, Pad, Rules
from weaveengine.execution import verified_connectivity
from weaveengine.plan import checkpoint_fill as fill
from weaveengine.plan.context import Context, Options
from weaveengine.plan.path import find, place
from weaveengine.topo import sites


def test_partial_mesh_resumes_without_rewriting_checkpoint_history(tmp_path, monkeypatch):
    board = Board.rectangle(30, 20, Rules(.2, .2), layers=["L1"])
    board.native_easyeda = True
    board.pads = [Pad.circle(i, x, y, .4, net) for i, (x, y, net) in
                  enumerate(((2, 4, 0), (15, 4, 0), (2, 10, 1), (15, 10, 1), (2, 16, 2), (15, 16, 2)))]
    opts = Options(vias=False, demand=False, regional_recovery=True, regional_changed_rounds=2)
    ctx = Context(board, router._layers(board, 1), [(0, 0, 1), (1, 2, 3), (2, 4, 5)], options=opts, workers=1)
    ctx.variant, ctx.resume_maps, ctx.route_started = 1, [], monotonic()
    with cold.scope(tmp_path):
        seed = copy.copy(ctx)
        seed.layers = parallel.park(ctx.layers)
        ctx.fill_seed = parallel.park(seed)
        cold.bind(ctx.layers)
        layer = ctx.layers[0]
        pmap = layer.pmap
        tri = max(range(pmap.num_triangles), key=lambda t: sites.room(pmap, t, sites.incentre(pmap, t)))
        via = sites.create(pmap, layer.state, tri, sites.incentre(pmap, tri), 200, settle=False)
        assert sites.move(pmap, layer.state, via, (via.centre[0] + .001, via.centre[1]))
        assert place(ctx, ctx.conns[1], find(ctx, ctx.conns[1], hard_cap=True), hard_cap=True)
        base = router._draft(ctx, *router._realize(ctx))
        groups = verified_connectivity(base)
        base.stats["checkpoint_pad_groups"] = {net: [sorted(part) for part in parts] for net, parts in groups.items()}
        data = cold.save(base.summary())
        runtime = SimpleNamespace(folder=tmp_path, workers={0:0, 1:1}, updates=[],
                                  commands={"fill_best": (1, str(data.path))})
        candidates = []
        observer = SimpleNamespace(runtime=runtime, deadline=None, check=lambda: None,
                                   publish=lambda candidate, until: candidates.append(candidate) or True)
        try:
            fill.try_fill(ctx, observer)
            ctx.rounds += 2
            original = fill.CheckedLog.iter_from
            def first_only(self, start):
                yield next(iter(original(self, start)))
                raise fill.SliceEnd()
            with monkeypatch.context() as patch:
                patch.setattr(fill.CheckedLog, "iter_from", first_only)
                fill.try_fill(ctx, observer)
            assert runtime.updates[-1]["replayed"] == 1 and not observer.fill_cache[2]
            partial = observer.fill_cache[1].path
            ctx.rounds += 1
            fill.try_fill(ctx, observer)
            assert candidates and observer.fill_cache[2] and not partial.exists()
            assert runtime.updates[-1]["cache"] == "partial"
            assert runtime.updates[-1]["replayed"] == len(base.kept["logs"][0]) - 1
            update = runtime.updates[-1]
            assert update["preparation_seconds"] + update["work_seconds"] + update["publish_seconds"] == pytest.approx(
                update["seconds"], abs=1e-8)
            # Publishing the candidate must outlive the per-slice directory.
            published = pickle.loads(pickle.dumps(candidates[0].kept))
            assert all(isinstance(log, fill.PublishedLog) for log in published["logs"])
            cold.detach(published)
            assert isinstance(published["logs"][0], list) and published["logs"][0][0]["kind"] == "site"
            assert "row" not in published["logs"][0][0]
            with monkeypatch.context() as patch:
                patch.setattr(router, "_adopt", lambda *_: pytest.fail("ready mesh replayed"))
                ctx.rounds += 2
                fill.try_fill(ctx, observer)
            assert runtime.updates[-1]["cache"] == "ready" and runtime.updates[-1]["replayed"] == 0
            assert observer.fill_cache is None
            assert not list(tmp_path.glob("fill-map-*"))
        finally:
            fill.clear_cache(observer)
            seed.layers.remove()
            ctx.fill_seed.remove()


def test_superseding_checkpoint_discards_parked_mesh_before_next_due_round(tmp_path):
    old = cold.save("old mesh", folder=tmp_path)
    observer = SimpleNamespace(fill_cache=("old", old, False),
                               runtime=SimpleNamespace(commands={"fill_best": (30, "new")}, workers={0:1}))
    ctx = SimpleNamespace(variant=0, rounds=1, options=SimpleNamespace(regional_changed_rounds=10))
    fill.try_fill(ctx, observer)
    assert observer.fill_cache is None and not old.path.exists()


def test_published_branch_of_branch_keeps_single_archive_and_seeks_tail(tmp_path):
    changed = [{"kind": "flip", "e": edge} for edge in range(4)]
    layer = SimpleNamespace(pmap=SimpleNamespace(_site_log=changed[:1]))
    with cold.scope(tmp_path):
        cold.bind([layer])
        original = layer.pmap._site_log.portable()
        first = fill.BranchJournal(1)
        first.prefix, first.suffix = original, changed[1:3]
        second = fill.BranchJournal(3)
        second.prefix, second.suffix = first.portable(), changed[3:]
        published = pickle.loads(pickle.dumps(second.portable()))
        assert (published.data, published.offsets) == (original.data, original.offsets)
        assert len(published) == 4
        assert list(published.iter_from(2)) == changed[2:]
        assert list(published.iter_from(4)) == []
        result = {"logs": [published]}
        cold.detach(result)
    assert result == {"logs": [changed]}


def test_portable_memory_branch_preserves_compact_deletion():
    branch = fill.BranchJournal(1)
    branch.prefix = [{"kind": "delete", "pad": 7}]
    branch.suffix = [{"kind": "move", "pad": 8, "to": (2, 3), "from": (1, 2)}]
    assert branch.portable() == [{"kind": "delete", "pad": 7},
                                 {"kind": "move", "pad": 8, "to": (2, 3)}]
