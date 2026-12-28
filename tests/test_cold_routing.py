from pathlib import Path
from random import Random
from types import SimpleNamespace

import pytest

from tests.conftest import grid_board
from tests.test_sites import fingerprint, roomy_triangles
from weaveengine import cold
from weaveengine.topo import planar_map, sites
from weaveengine.topo.state import TopoState


def test_append_only_journal_with_nested_rollback_and_retained_branches(tmp_path):
    rng = Random(201)
    memory, snapshots = [], []
    undone = 0
    with cold.scope(tmp_path):
        archive = cold.MapArchive()
        left, right = (cold.MapJournal(archive, lane) for lane in range(2))
        try:
            for i in range(6000):
                if i % 71 == 0:
                    snapshots.append((list(memory), left.portable()))
                if len(memory) > 5 and rng.random() < .31:
                    count = rng.randint(1, 5)
                    undone += count
                    for _ in range(count):
                        assert left.pop() == memory.pop()
                else:
                    entry = (i, rng.random())
                    memory.append(entry)
                    left.append(entry)
                right.append(i)
            history = [entry for lane, entry in archive.scan() if lane == 0]
            assert sum(isinstance(entry, cold.Rewind) for entry in history) == undone
            assert len(history) == len(memory) + 2 * undone
            assert list(left) == memory
            assert list(right) == list(range(6000))
            for earlier, disk in snapshots:
                assert list(disk) == earlier
                assert list(disk.iter_from(len(earlier) // 2)) == earlier[len(earlier) // 2:]
        finally:
            left.close()
            right.close()
            archive.close()


@pytest.mark.parametrize("backend", ["python", "rust"])
def test_disk_site_operations_match_memory_and_portable_replay(tmp_path, backend):
    board = grid_board(5, seed=7)
    maps = [planar_map.build(board, core_backend=backend) for _ in range(3)]
    states = [TopoState(pmap) for pmap in maps]
    rng = Random(9)
    with cold.scope(tmp_path):
        cold.bind([SimpleNamespace(pmap=maps[1])])
        marks = []
        for choice in range(320):
            if choice % 8 == 0:
                saved = getattr(states[1], "export_compact", states[1].export)()
                marks.append((len(sites.log(maps[0])), states[0].snapshot(), cold.save(saved)))
            if marks and choice % 17 == 0:
                length, original, stored = marks.pop()
                for pmap, state, snapshot in zip(maps, states, (original, stored.load())):
                    sites.rewind(pmap, length)
                    state.restore(snapshot)
                    state.resize()
                    sites.clear_free(pmap, state)
            elif maps[0].sites and rng.random() < .48:
                pad = rng.choice(list(maps[0].sites))
                if rng.random() < .65:
                    changes = [sites.delete(pmap, state, pmap.sites[pad])
                               for pmap, state in zip(maps[:2], states)]
                else:
                    x, y = maps[0].sites[pad].centre
                    changes = [sites.move(pmap, state, pmap.sites[pad], (x + .12, y - .09))
                               for pmap, state in zip(maps[:2], states)]
                assert changes[0] == changes[1]
            else:
                triangles = list(roomy_triangles(maps[0], 4, seed=choice))
                if triangles:
                    triangle = triangles[0]
                    centre = sites.incentre(maps[0], triangle)
                    for pmap, state in zip(maps[:2], states):
                        sites.create(pmap, state, triangle, centre)
            assert states[0].epoch == states[1].epoch
            assert len(sites.log(maps[0])) == len(sites.log(maps[1]))
            assert fingerprint(maps[0]) == fingerprint(maps[1])
        portable = sites.forward_log(maps[1])
        sites.replay(maps[2], portable)
        assert fingerprint(maps[2]) == fingerprint(maps[0])
        kept = {"logs": [portable]}
        cold.detach(kept)
        assert kept["logs"][0] == sites.forward_log(maps[0])


def test_temporary_folder_is_removed_on_success_and_error():
    for fail in (False, True):
        try:
            with cold.run_folder() as path, cold.scope(path):
                assert cold.save({"resultado": 7}).load() == {"resultado": 7}
                if fail:
                    raise ValueError("erro sintético")
        except ValueError:
            assert fail
        assert not Path(path).exists()


def test_product_checkpoint_round_trip_and_cleanup(tmp_path):
    from tests.test_easyeda_output import partial_project
    from weaveengine.session import route_design
    from weaveengine.settings import Settings

    source = partial_project(tmp_path / "board.eprj2")
    settings = Settings(workers=2, global_selection=False, connection_target=100,
                        search_time_limit=1, optimization_time_limit=0, fabrication_profile="original", teardrops=False)
    plain, _, _ = route_design(source, settings)
    settings.dados_frios_ssd = True
    events = []
    result, _, _ = route_design(source, settings, events=events.append)
    assert result.stats["final_accepted"] and result.complete
    assert result.polylines == plain.polylines
    assert result.kept and all(isinstance(log, list) for log in result.kept["logs"])
    memory = [event for event in events if event["type"] == "checkpoint_memory"]
    assert len(memory) == sum(event["type"] == "checkpoint" for event in events)
    assert memory[0]["phase"] == "baseline" and memory[0]["controller_private_mib"] > 0
    assert any(event["disco_bytes"] for event in memory[1:])
    assert not Path(result.stats["memory_control"]["scratch_directory"]).exists()


def test_fanout_reports_exact_via_keepout_and_recovery(tmp_path):
    from shapely.geometry import box
    from tests.test_easyeda_orphans import plane_board, route

    board = plane_board([(5, 5, 0), (14, 5, 0)], [(1, box(3, 3, 8, 8))])
    board.native_easyeda = True
    board.no_via = [box(2, 2, 9, 9)]
    result = route(board, fanout_prioritario=True)
    rows = {row["pad"]: row for row in result.stats["priority_fanout"]}
    assert any(failure["rule"] == "via_keepout" and failure["object"] == "0"
               for failure in rows[0]["rejections"])
    assert rows[1]["detail"] == "beyond_reach"
    assert rows[1]["recovery_terminals"]


@pytest.mark.parametrize("backend", ["python", "rust"])
def test_ssd_resumes_from_portable_checkpoint(tmp_path, backend):
    import numpy as np
    from weaveengine.plan.context import Options
    from weaveengine.router import route_board

    board = grid_board(4)
    # This small artificial board has one common net. The original topology
    # can be restored exactly, even with the new storage location.
    for pad in board.pads:
        pad.net_id = 1
    options = Options(core_backend=backend, portfolio=1, ripup=False, refine=False,
                      global_selection=False, smooth=False, teardrops=False)
    original = route_board(board, options=options, workers=1)
    with cold.scope(tmp_path):
        resumed = route_board(board, options=options, workers=1, resume=original.kept)
        cold.detach(resumed.kept)
        assert resumed.polylines == original.polylines
        for prior, stored in zip(original.kept["snapshot"]["states"], resumed.kept["snapshot"]["states"]):
            assert {i: row for i, row in enumerate(prior[0]) if row} == stored[0]
            np.testing.assert_array_equal(np.asarray(prior[1]), stored[1])
            assert list(prior[2]) == list(stored[2])
            for wire in prior[2]:
                np.testing.assert_array_equal(prior[2][wire], stored[2][wire])
            np.testing.assert_array_equal(prior[3], stored[3])
