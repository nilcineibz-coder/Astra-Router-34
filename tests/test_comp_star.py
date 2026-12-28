from types import SimpleNamespace

import pytest

from tests.test_bounded_routing import board
from tests.test_configuration_tab import app
from weaveengine.app import SettingsDialog
from weaveengine.board import Component, Pad
from weaveengine.plan import commit
from weaveengine.plan.comp_star import ranks, ordered
from weaveengine.plan.context import Options
from weaveengine.router import route_board
from weaveengine.settings import Settings


def test_order_picker_roundtrip(app, tmp_path):
    path = str(tmp_path / 'project.json')
    editor = SettingsDialog(Settings(), path, embedded=True)
    assert editor.settings().ordem_ligacoes == "comp_star_v2"
    editor.writers["ordem_ligacoes"]("comp_star")
    editor.settings().save(path)
    assert Settings.load(path).options().comp_star
    editor.writers["ordem_ligacoes"]("comp_star_v2")
    assert editor.settings() == Settings()
    editor.deleteLater()


@pytest.mark.parametrize('enabled', [False, True])
def test_board_commit_order(monkeypatch, enabled):
    pcb = board()
    pcb.pads[1] = Pad.circle(1, 26, 5, .5, 0)
    # Hub pins are all to the left of the footprint origin. Their polar
    # angles decrease from bottom to top, with the first connection uniquely shortest.
    pcb.components.append(Component('U1', x=5, y=12, pads=[0, 2, 4, 6]))
    for i in range(4):
        pcb.components.append(Component(f'J{i}', x=27, y=5 + 5*i, pads=[2*i + 1]))
    seen = []
    original = commit.place
    def record(ctx, conn, path):
        seen.append(conn.wire_id)
        return original(ctx, conn, path)
    monkeypatch.setattr(commit, 'place', record)
    result = route_board(pcb, options=Options(comp_star=enabled, global_selection=False, portfolio=1),
                         workers=1)
    assert seen == ([1, 4, 3, 2] if enabled else [1, 2, 3, 4])
    assert result.complete


def test_anonymous_and_single_footprint_cover_every_wire():
    pcb = board()
    positions = {p.pad_id: p.centre for p in pcb.pads}
    conns = {i: SimpleNamespace(parent=None, src=i*2, dst=i*2+1, net_id=i, air_len=24) for i in range(4)}
    rank = ranks(pcb, conns, positions)
    pcb.components = [Component('u1', pads=list(positions))]
    assert ranks(pcb, conns, positions) == rank
    assert set(rank) == set(conns)
    ctx = SimpleNamespace(comp_star_rank=rank, conns=conns)
    assert ordered(ctx, reversed(conns)) == sorted(conns, key=rank.get)


def test_negotiation_keeps_star_order_after_failed_first_pass(monkeypatch):
    from weaveengine.plan import ripup
    pcb = board()
    pcb.pads[1] = Pad.circle(1, 26, 5, .5, 0)
    pcb.components = [Component('U1', x=5, y=12, pads=[0, 2, 4, 6])]
    pcb.components.extend(Component(f'J{i}', x=27, y=5+5*i, pads=[2*i+1]) for i in range(4))
    monkeypatch.setattr(commit, 'place', lambda *args: False)
    batches = []
    original = ripup.route_batch
    def record(ctx, todo):
        batches.append(list(todo))
        yield from original(ctx, todo)
    monkeypatch.setattr(ripup, 'route_batch', record)
    result = route_board(pcb, options=Options(comp_star=True, global_selection=False, portfolio=1), workers=1)
    assert batches[0] == [1, 4, 3, 2]
    assert result.complete
