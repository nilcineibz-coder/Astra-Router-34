from time import monotonic
from types import SimpleNamespace
from queue import Queue
from threading import Event

import pytest
from shapely.geometry import box

from weaveengine import cold, router
from weaveengine.board import Board, Pad, Rules
from weaveengine.execution import connection_counts, verified_connectivity
from weaveengine.fabrication import assess_result
from weaveengine.io.dsn import Design
from weaveengine.plan import checkpoint_fill, regional, signal_bridge
from weaveengine.plan.context import Context, Options
from weaveengine.plan.path import find, place
from weaveengine.settings import Settings


def prepared(layers):
    board = Board.rectangle(32, 22, Rules(.2, .2), layers=[f"face-{i}" for i in range(layers)])
    board.native_easyeda = True
    board.net_names = {7: "bus_x"}
    board.pads = [Pad.circle(pid, x, y, .4, 7) for pid, x, y in
                  ((21, 8, 8), (42, 20, 8), (50, 12, 15), (65, 18, 15))]
    opts = Options(vias=False, demand=False, regional_recovery=True, regional_changed_rounds=2)
    ctx = Context(board, router._layers(board, 1), [(7, 21, 42), (7, 50, 21), (7, 42, 65)],
                  options=opts, workers=1)
    ctx.variant, ctx.resume_maps, ctx.route_started = 3, [], monotonic()
    assert place(ctx, ctx.conns[1], find(ctx, ctx.conns[1], hard_cap=True), hard_cap=True)
    base = router._draft(ctx, *router._realize(ctx)).summary()
    base.stats["checkpoint_pad_groups"] = {n: [sorted(g) for g in groups]
                                           for n, groups in verified_connectivity(base).items()}
    return ctx, base


@pytest.mark.parametrize("layers", [2, 4, 6])
def test_frozen_contact_batch_round_trips_without_loading_a_full_mesh(tmp_path, layers):
    ctx, base = prepared(layers)
    old = verified_connectivity(base)
    design = Design("small", ctx.board, net_ids={"bus_x": 7})
    before = base.kept["snapshot"]["next"]
    if layers == 4:  # A legacy mixed checkpoint, with a physical-only fanout entry.
        base.stats["fanout_wires"] = [99]
        base.kept["lines"][99] = [(1., 1.), (2., 2.)]
    saved = cold.save(base, folder=tmp_path)
    runtime = SimpleNamespace(folder=tmp_path, workers={3: (123, 0)}, updates=[],
                              commands={"fill_best": (1, str(saved.path))})
    sent = []
    parent = SimpleNamespace(runtime=runtime, deadline=None, check=lambda: None,
                             publish=lambda c, until: sent.append(cold.save(c.summary(), folder=tmp_path)) or True)
    checkpoint_fill.try_fill(ctx, parent)
    assert not sent
    ctx.rounds += 2
    checkpoint_fill.try_fill(ctx, parent)
    assert len(sent) == 1 and runtime.updates[-1]["replayed"] == 0
    candidate = sent.pop().load()
    after = verified_connectivity(candidate)
    assert regional.improves(old, after) and connection_counts(after) == (3, 3)
    assert signal_bridge.witnessed(candidate.stats["_signal_pairs"], after)
    assert not signal_bridge.witnessed(candidate.stats["_signal_pairs"], old)
    assert candidate.polylines[1] == base.polylines[1]
    assert not candidate.violations and len(candidate.board.pads) == 4
    assert assess_result(design, candidate, Settings(fabrication_profile="original"), (.2, .2))[0].ok
    assert not getattr(ctx, "regional_patches", ())
    assert ctx.unrouted == {2, 3} and base.kept["snapshot"]["next"] == before
    assert candidate.kept["key"][:2] == (0, 0)
    assert candidate.kept["snapshot"]["next"][0] > max(candidate.polylines)
    router._adopt(ctx, candidate.kept)
    assert not ctx.unrouted and regional.locked_roots(ctx) == {2, 3}
    assert 99 not in candidate.kept["lines"]
    assert candidate.kept["key"] == router._key(ctx, candidate.kept["lines"], [])
    restored = router._draft(ctx, *router._realize(ctx))
    assert restored.polylines == candidate.polylines and verified_connectivity(restored) == after
    router._adopt(ctx, base.kept)
    assert ctx.unrouted == {2, 3} and not regional.locked_roots(ctx)


def test_only_real_destination_copper_can_be_an_anchor(monkeypatch):
    ctx, base = prepared(2)
    pads = {p.pad_id: p for p in base.board.pads}
    contacts = list(signal_bridge._contacts(base, pads[50], pads[21], box(0, 0, 32, 22), 80, lambda: None))
    assert {p.pad_id for p, kind in contacts if kind == "pad"} == {42}
    assert any(kind == "trace" for p, kind in contacts)
    # Simulate an inaccessible original pad. The local map, all subsequent
    # attempts and the final electrical check still operate on real copper.
    route = regional._route_window
    def unavailable(live, result, area, pairs, *args):
        if pairs[0][-1] in (21, 42):
            return None
        return route(live, result, area, pairs, *args)
    monkeypatch.setattr(regional, "_route_window", unavailable)
    c = signal_bridge.propose(ctx, base, lambda: None, monotonic()+30, {"attempted": 0})
    assert c and c.stats["regional_patches"][0]["signal_contact"] == "trace"
    assert signal_bridge.witnessed(c.stats["_signal_pairs"], verified_connectivity(c))
    assert not signal_bridge.retained_contacts(c, verified_connectivity(base))
    assert {p.pad_id for p in c.board.pads} == set(pads)


def test_existing_via_at_the_end_of_a_window_is_not_a_dead_end():
    ctx, base = prepared(2)
    base.vias = [Pad.circle(90, 12, 8, .3, 7, is_via=True)]
    choices = dict((p.pad_id, kind) for p, kind in signal_bridge._contacts(
        base, base.board.pads[2], base.board.pads[0], base.board.outline, 100, lambda: None))
    assert choices[90] == "via"
    raw = regional._route_window(ctx, base, base.board.outline, [(7, 50, 90)], [], frozenset(),
                                 (), 0, lambda: None, 100)
    assert raw and not raw[1] and any(90 in ends for *_, ends in raw[0])


def test_single_worker_observer_without_seed_rechecks_after_memory_relief(tmp_path):
    from weaveengine.bounded import SearchObserver
    ctx, base = prepared(2)
    base.stats.update(retirement_violations=12, checkpoint_memory={"variant": 55},
                      checkpoint_roots={w: (c.src, c.dst) for w, c in ctx.conns.items()})
    saved = cold.save(base, folder=tmp_path)
    obs = SearchObserver(Queue(), Event(), None, 100, 3)
    obs.runtime = SimpleNamespace(folder=tmp_path, workers={}, updates=[],
                                  commands={"fill_best": (1, str(saved.path))})
    obs.regional_recovery = True
    obs.last_key = obs.revision(ctx)
    obs.last_probe = monotonic()
    obs(ctx, "rip-up")
    ctx.rounds += 2
    obs.requested_memory_mode = "spill"
    obs.next_memory_poll = float("inf")
    obs.memory_mode = "spill"
    obs.next_spill = float("inf")
    obs(ctx, "rip-up")
    assert obs.messages.empty()
    obs.requested_memory_mode = None
    obs(ctx, "rip-up")
    tag, payload = obs.messages.get_nowait()
    result = payload.load()
    assert tag == "candidate" and result.stats["checkpoint_roots"] == base.stats["checkpoint_roots"]
    assert result.stats["search_variant"] == 3 and "retirement_violations" not in result.stats
    assert result.stats.get("checkpoint_memory", {}).get("variant") != 55
    assert ctx.unrouted == {2, 3}


def test_no_bridge_for_disabled_feature_other_formats_repaired_or_expired(monkeypatch):
    ctx, base = prepared(2)
    monkeypatch.setattr(regional, "_route_window", lambda *a: pytest.fail("unexpected map"))
    def run():
        return signal_bridge.propose(ctx, base, lambda: None, monotonic()+10, {"attempted": 0})
    base.board.native_easyeda = False
    assert run() is None
    base.board.native_easyeda = True
    ctx.options.regional_recovery = False
    assert run() is None
    ctx.options.regional_recovery = True
    assert signal_bridge.propose(ctx, base, lambda: None, monotonic()-1, {"attempted": 0}) is None
    base.stats["physical_repairs"] = [{"removed": [{"kind": "trace", "id": 1}]}]
    assert run() is None
