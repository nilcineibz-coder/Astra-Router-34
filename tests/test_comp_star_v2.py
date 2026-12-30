import json
from dataclasses import replace
from types import SimpleNamespace

import pytest

from weaveengine.board import Component
from weaveengine.plan.comp_star import Band, length_band, ordered, ranks
from weaveengine.plan.context import Connection, Options
from weaveengine.resume import stamp_resume, verify_resume
from weaveengine.settings import Settings


@pytest.fixture
def arrangement():
    positions = {0: (1, 0), 1: (0, 1), 2: (-1, 0), 3: (0, -1),
                 4: (8, 0), 5: (0, 13), 6: (-38, 0), 7: (0, -50)}
    board = SimpleNamespace(components=[Component("U1", pads=[0, 1, 2, 3])])
    connections = {
        10: Connection(10, 0, 0, 4, air_len=6.0),
        20: Connection(20, 1, 1, 5, air_len=25.0),
        30: Connection(30, 2, 2, 6, air_len=25.01),
        40: Connection(40, 3, 3, 7, air_len=49.0),
        50: Connection(50, 4, 0, 4, air_len=6.01),
        60: Connection(60, 5, 1, 5, air_len=5.5),
    }
    return board, connections, positions


def test_legacy_ranks_match_fixed_angular_order_and_v2_preserves_positions(arrangement):
    board, connections, positions = arrangement
    legacy = ranks(board, connections, positions)
    assert legacy == {60: 0, 20: 1, 30: 2, 40: 3, 10: 4, 50: 5}
    v2 = ranks(board, connections, positions, limits=(6, 25))
    assert {wire: row.position for wire, row in v2.items()} == legacy
    assert {wire: row.band for wire, row in v2.items()} == {
        10: Band.LOCAL, 20: Band.MEDIUM, 30: Band.LONG, 40: Band.LONG,
        50: Band.MEDIUM, 60: Band.LOCAL,
    }


@pytest.mark.parametrize(("length", "band"), [(6, Band.LOCAL), (6.000001, Band.MEDIUM),
                                               (25, Band.MEDIUM), (25.000001, Band.LONG)])
def test_band_includes_upper_bound(length, band):
    assert length_band(length, 6, 25) == band


def test_v2_preserves_phase_priority_for_long_groups_and_moves_retries(arrangement):
    board, connections, positions = arrangement
    rank = ranks(board, connections, positions, limits=(6, 25))
    connections[101] = Connection(101, 2, 2, 6, air_len=1, parent=30)
    connections[102] = Connection(102, 2, 2, 6, parent=30)
    connections[103] = Connection(103, 0, 0, 4, air_len=100, parent=10)
    ctx = SimpleNamespace(connection_order="comp_star_v2", comp_star_rank=rank, conns=connections)
    ids = [103, 102, 101, 50, 40, 30, 20, 10, 60]
    assert ordered(ctx, iter(ids)) == [60, 10, 103, 20, 50, 30, 101, 102, 40]
    phase_key = {30: 7, 40: 2, 101: 1, 102: 0}.__getitem__
    assert ordered(ctx, ids, key=phase_key) == [60, 10, 103, 20, 50, 40, 30, 101, 102]
    assert ordered(ctx, [102, 40, 101], key=phase_key) == [101, 102, 40]
    connections[60].fails = 1
    connections[20].search_deferred = True
    connections[40].ordering_failed = True
    assert ordered(ctx, ids, key=phase_key) == [10, 103, 60, 50, 20, 30, 101, 102, 40]


@pytest.mark.parametrize(("old", "mode"), [(True, "comp_star"), (False, "arrependimento")])
def test_settings_load_legacy_roundtrip_and_fingerprint(tmp_path, old, mode):
    path = tmp_path / "profile.json"
    path.write_text(json.dumps({"comp_star": old}), encoding="utf-8")
    settings = Settings.load(path)
    assert settings.ordem_ligacoes == mode
    settings.save(path)
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["ordem_ligacoes"] == mode and "comp_star" not in data

    source = tmp_path / "test.dsn"
    source.write_text("fixture")
    state = stamp_resume({}, None, source, settings)
    saved = state["resume_settings"]
    for key in ("ordem_ligacoes", "limite_local_mm", "limite_medio_mm"):
        del saved[key]
    saved["comp_star"] = old
    verify_resume(source, settings, state)
    with pytest.raises(ValueError, match="have changed"):
        verify_resume(source, replace(settings, limite_local_mm=4), state)


def test_new_default_and_native_scope_and_ranges(tmp_path):
    assert Settings.load(tmp_path / "new.json").ordem_ligacoes == "comp_star_v2"
    board = SimpleNamespace(native_easyeda=False)
    assert Settings().options().connection_order(board) == "arrependimento"
    assert Options(comp_star=True).connection_order(board) == "comp_star"
    board.native_easyeda = True
    assert Settings().options().connection_order(board) == "comp_star_v2"
    for lower, upper in [(0.99, 25), (31, 50), (6, 4.9), (6, 100.1), (10, 10), (20, 10)]:
        with pytest.raises(ValueError):
            Settings(limite_local_mm=lower, limite_medio_mm=upper).validate()


def test_commit_uses_the_phase_regret_for_long_connections(monkeypatch):
    from weaveengine.plan import commit
    from weaveengine.plan.comp_star import StarRank

    def candidates(second_score):
        return [SimpleNamespace(path=SimpleNamespace(gates=[]), score=score, layer=0) for score in (0, second_score)]

    for mode, expected in [("comp_star", [1, 2]), ("comp_star_v2", [2, 1])]:
        conns = {w: Connection(w, w, 2 * w, 2 * w + 1, air_len=30) for w in (1, 2)}
        rank = {1: 0, 2: 1}
        if mode == "comp_star_v2":
            rank = {w: StarRank(i, Band.LONG) for w, i in rank.items()}
        ctx = SimpleNamespace(connection_order=mode, comp_star_rank=rank, conns=conns, unrouted=set(conns),
                              options=Options(ripup=False), params=SimpleNamespace(batch=8, pres_fac=1),
                              layers=[SimpleNamespace(state=None)], workers=1, search_observer=None,
                              report=lambda *args: None)
        seen = []
        monkeypatch.setattr(commit, "_place_task", lambda *args: None)
        monkeypatch.setattr(commit, "place", lambda ctx, conn, _route: seen.append(conn.wire_id) or False)
        commit.commit_all(ctx, {1: candidates(2), 2: candidates(7)}, {})
        assert seen == expected
        assert all(c.ordering_failed == (mode == "comp_star_v2") and c.fails == 0 for c in conns.values())
