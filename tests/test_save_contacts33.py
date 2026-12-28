"""Publication guard. The operator may still explicitly reopen a connection."""
from pathlib import Path

import pytest

from tests.test_easyeda_copper_roundtrip import checkpoint, project
from tests.test_manual_session30 import setup_case
from tests.test_mcp_workspace30 import setup
from weaveengine.io.easyeda_output import save_routing
from weaveengine.manual30 import ManualEditor
from weaveengine.manual_session30 import (manual_file, require_saved_contacts,
                                          store_manual, validate)


def test_reject_even_if_total_increases():
    before = {7: [[1, 2], [3], [4]]}
    after = {7: [[1, 3, 4], [2]]}
    with pytest.raises(ValueError, match=r"BUS.*1, 2.*1 → 2"):
        require_saved_contacts(before, after, {7: "BUS"})
    require_saved_contacts(before, {7: [[2, 1, 4], [3]]}, {7: "BUS"})


def test_stale_manual_copy_fails_but_approved_deletion_can_be_saved(tmp_path, monkeypatch):
    source, case = setup_case(tmp_path, monkeypatch, True)
    checked = validate(case, case[1])
    editor = ManualEditor(*case)
    assert editor.commit(editor.delete(7, 0))
    removed = validate(case, editor.result, editor.deleted_nets)
    checked[1].polylines = {}
    with pytest.raises(ValueError, match="Perda de contato"):
        store_manual(source, checked)
    assert not manual_file(source).exists()
    assert store_manual(source, removed).is_file()


@pytest.mark.parametrize("portable", [False, True])
def test_lost_contact_never_published(tmp_path, portable):
    source = project(tmp_path, portable)
    case = checkpoint(source)
    checked = validate(case, case[1])
    net = case[0].net_ids["GND"]
    groups = checked[1].stats["checkpoint_pad_groups"][net]
    assert len(groups) > 1
    checked[1].stats["checkpoint_pad_groups"][net] = [sum(groups, [])]
    target = tmp_path / ("candidate" + Path(source).suffix)
    with pytest.raises(ValueError, match="Perda de contato"):
        save_routing(source, target, checked)
    assert not target.exists()


def test_mcp_compares_current_revision_before_creating_a_copy(tmp_path, monkeypatch):
    ws, _, rev, action = setup(tmp_path, monkeypatch)
    trial = ws.propose(rev, [action])
    ws.pending["checkpoint"][1].stats["checkpoint_pad_groups"] = {}
    with pytest.raises(ValueError, match="Perda de contato"):
        ws.save(rev, trial["proposal"]["id"])
    assert not ws.out.exists()
