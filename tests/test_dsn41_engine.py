"""Individual routing on a parsed Specctra design with actual SES audits."""
from copy import copy

import pytest

from weaveengine import intensive40
from weaveengine.execution import connection_counts, verified_connectivity
from weaveengine.io.dsn import read_dsn
from weaveengine.layer_policy import LayerConstraint
from weaveengine.manual30 import ManualEditor
from weaveengine.router import Result
from weaveengine.settings import Settings


DSN = """(pcb signal.dsn
  (resolution um 10)
  (unit um)
  (structure
    (layer F.Cu (type signal))
    (layer B.Cu (type signal))
    (boundary (rect pcb 0 0 20000 10000))
    (via Via_650:300_um)
    (rule (width 200) (clearance 200)))
  (placement (component TP (place A 3000 5000 front 0)
                           (place B 17000 5000 front 0)))
  (library
    (image TP (pin Round 1 0 0))
    (padstack Round (shape (circle F.Cu 850)) (attach off))
    (padstack Via_650:300_um (shape (circle F.Cu 650))
                             (shape (circle B.Cu 650)) (attach off)))
  (network (net SIG (pins A-1 B-1))
           (class Wide SIG (rule (width 350) (clearance 200))))
  (wiring))
"""


def dsn_case(tmp_path, text=DSN, profile="jlcpcb"):
    path = tmp_path / "signal.dsn"
    path.write_text(text, encoding="utf-8")
    design = read_dsn(str(path))
    settings = Settings(recuperacao_local=True, fabrication_profile=profile)
    clear, edge, _ = settings.apply_rules(design, str(path))
    result = Result(copy(design.board), [], {}, {}, {}, {}, [], [])
    valid, total = connection_counts(verified_connectivity(result))
    result.stats.update(routed=valid, connections=total, final_drc_ok=True, final_accepted=True)
    return design, result, settings, (clear, edge)


def test_recover_dsn_signal(tmp_path):
    cp = dsn_case(tmp_path)
    saved, logs = [], []
    final = intensive40.run(cp, 10, saved.append, logs.append, lambda: False, parallel=1)
    assert len(saved) == 1 and saved[0] is final, logs
    assert connection_counts(verified_connectivity(final[1])) == (1, 1)
    assert final[1].stats["final_drc_ok"] and not final[1].violations
    assert final[1].board.rules.drawn(0) == pytest.approx(.35)
    assert not cp[1].polylines and not cp[1].vias
    assert not final[1].board.native_easyeda


@pytest.mark.parametrize("profile", ["original", "jlcpcb"])
def test_dsn_dogbone_with_original_or_generated_stack(tmp_path, profile):
    cp = dsn_case(tmp_path, DSN.replace("17000 5000 front", "17000 5000 back"), profile)
    assert bool(cp[0].via_shapes) == (profile == "original")
    saved, logs = [], []
    final = intensive40.run(cp, 10, saved.append, logs.append, lambda: False, parallel=2, push=False)
    result = final[1]
    assert len(saved) == 1 and result.stats["intensive40"]["lane"] == "escape", logs
    assert len(result.vias) == 1 and set(result.wire_layer.values()) == {0, 1}
    assert connection_counts(verified_connectivity(result)) == (1, 1)
    assert not logs[0]["neck"] and not result.stats.get("local_necks")
    assert not cp[1].polylines and not cp[1].vias


def test_dsn_blind_stack_cannot_create_through_contact(tmp_path):
    text = DSN.replace("17000 5000 front", "17000 5000 back").replace("(shape (circle B.Cu 650))", "")
    cp = dsn_case(tmp_path, text, "original")
    saved = []
    assert intensive40.run(cp, 10, saved.append, lambda row: None, lambda: False, parallel=1) is cp
    assert not saved and cp[2].use_vias and cp[2].slide_vias


def test_dsn_reserved_layer_cannot_bypass_a_keepout(tmp_path):
    text = DSN.replace("(boundary", '(keepout "" (rect F.Cu 9000 0 11000 10000)) (boundary')
    cp = dsn_case(tmp_path, text)
    cp[0].board.layer_constraints[1] = LayerConstraint(allowed_nets=frozenset())
    saved = []
    assert intensive40.run(cp, 10, saved.append, lambda row: None, lambda: False, parallel=1) is cp
    assert not saved


def test_dsn_zone_is_not_a_proven_connection(tmp_path):
    text = DSN.replace("(boundary", "(plane SIG (rect F.Cu 1000 1000 19000 9000)) (boundary")
    cp = dsn_case(tmp_path, text)
    assert cp[0].board.plane_nets == {0}
    saved, logs = [], []
    assert intensive40.run(cp, 10, saved.append, logs.append, lambda: False) is cp
    assert not saved and logs[-1]["jobs"] == 0 and logs[-1]["valid"] == 0


def test_dsn_class_cannot_be_narrowed_by_a_local_exception(tmp_path):
    cp = dsn_case(tmp_path)
    editor = ManualEditor(*cp)
    offer = dict(lines=[(0, .2, [(3, 5), (17, 5)])], vias=[], moves={}, necks={0: 0})
    with pytest.raises(ValueError, match="neck-down"):
        intensive40.apply(editor, 0, offer)
    assert not editor.result.polylines
