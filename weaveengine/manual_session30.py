"""Astra 30. Bind interactive edits to the existing SES/DFM audit and project writer.

The search journal describes the previous topology. It is never attached to
the edited geometry. Continuing creates a *new* native source with fixed copper.
"""
import copy
import os
import pickle
import tempfile
import time
from pathlib import Path

from weaveengine import saved_checkpoint
from weaveengine.completion_source41 import is_dsn, supports_completion
from weaveengine.bounded import _counts
from weaveengine.execution import verified_connectivity
from weaveengine.fabrication import assess_result, permits_result
from weaveengine.io.dsn import read_dsn
from weaveengine.plan.context import Connection
from weaveengine.plan.mst import spanning_pairs
from weaveengine.resume import stamp_resume, verify_resume


def manual_file(source):
    # Only the application's private store can supply pickles. Project
    # directories and study/portable files are never deserialized here.
    if getattr(source, "study_folder", None):
        raise ValueError("Open the local project outside the study to edit it.")
    return saved_checkpoint.directory(source) / "manual30.pkl"


def _check_inputs(source, settings):
    if not getattr(source, "uid", None) or getattr(source, "redo", False):
        raise ValueError("Choose a native EasyEDA board and preserve existing copper.")
    if settings.ignore_keepouts:
        raise ValueError("To edit, enable keepouts and reload the board.")
    if settings.native_plane_validation:
        raise ValueError("Local editing does not replace mandatory external plane validation.")


def _limits(result, want):
    rules = result.board.rules
    return max(want[0], rules.electrical_clearance), max(want[1], rules.electrical_edge)


def input_checkpoint(source, settings, checkpoint=None):
    """For an untouched design, begin with zero editable wires, preserving fixed art."""
    if checkpoint is not None:
        design, result, settings, want = checkpoint
        _check_inputs(source, settings)
        if result.native_proof or result.stats.get('native_validation_required'):
            raise ValueError("This editor cannot change externally verified results.")
        if result.violations or not result.stats.get("final_accepted", True):
            raise ValueError("A validated checkpoint is required.")
    else:
        from weaveengine.router import Result
        _check_inputs(source, settings)
        design = read_dsn(source, easyeda_planos=settings.easyeda_planos)
        clear, edge, _ = settings.apply_rules(design, source)
        want = clear, edge
        result = Result(copy.copy(design.board), [], {}, {}, {}, {}, [], [])
    return design, result, settings, _limits(result, want)


def _partitions(result):
    # Plane estimation writes diagnostic stats: never mutate the source.
    if not result.board.native_easyeda and result.board.estimated_planes:
        raise ValueError("DSN plane outlines do not prove copper contact.")
    view = copy.copy(result)
    view.stats = dict(result.stats)
    return verified_connectivity(view)


def require_saved_contacts(prior, current, names):
    """Every approved group must still be connected, even on a net gain.

    Compare with the last approved edit. Explicit operator deletions have
    already produced their own approved partitions in validate().
    """
    from weaveengine._core import preserves_contacts
    from weaveengine.execution import connection_counts

    for net, parts in prior.items():
        groups = [sorted(g) for g in current.get(net, ())]
        if preserves_contacts([sorted(g) for g in parts], groups):
            continue
        for part in parts:
            if not preserves_contacts([sorted(part)], groups):
                pads = sorted(part)
                diff = [sorted(s) for group in groups if (s := set(group).intersection(pads))]
                before = connection_counts(prior)[0]
                after = connection_counts(current)[0]
                raise ValueError(
                    f'Copy rejected. Contact lost on {names.get(net, net)}. Pads {pads} → {diff}. Valid connections {before} → {after}.')


def _pending_pairs(parts, centres):
    """Use the router's contracted tree for both the draft and the audit."""
    if len(parts) < 2:
        return []
    pads, touching = [], set()
    for group in sorted(sorted(g) for g in parts):
        pos = len(pads)
        touching.update((pos, pos + n) for n in range(1, len(group)))
        pads.extend(group)
    return spanning_pairs(pads, centres, touching)


def ensure_references(result, groups):
    """Freeze intent once on a detached draft, before any copper is changed.

    Each entry is (pad_a, pad_b, length_mm, provenance). Reduced/older files
    may have no original endpoints. Keep the fallback explicitly labelled.
    """
    from weaveengine._core import manual_references
    if "manual_references" in result.stats:
        return
    centres = {p.pad_id: p.centre for p in result.board.pads if not p.is_via}
    parts = {int(n): sorted(sorted(g) for g in gs) for n, gs in groups.items()}
    internal = [(n, a, b) for n, gs in parts.items() for g in gs
                for a, b, _ in spanning_pairs(g, centres)]
    bridges = [(n, a, b) for n, gs in parts.items() for a, b, _ in _pending_pairs(gs, centres)]
    refs = manual_references(
        parts, centres, [(v.pad_id, v.net_id) for v in result.vias],
        [(a, b) for _, (a, b) in sorted(result.stats.get("checkpoint_roots", {}).items())],
        [(c.net_id, c.src, c.dst) for _, c in sorted(result.connections.items()) if c.parent is None],
        bool(result.stats.get("manual30")),
        [(result.wire_net[w], a, b) for w, (a, b) in sorted(result.wire_pads.items())
         if w in result.polylines and w in result.wire_net], internal + bridges)
    result.stats = dict(result.stats, manual_references=refs)


def preferred_pairs(result, net, parts, centres):
    """Contract the saved tree over measured copper, on screen and at save."""
    from weaveengine._core import manual_pending
    return manual_pending([sorted(g) for g in parts],
                          result.stats.get("manual_references", {}).get(net, []),
                          _pending_pairs(parts, centres))


def _check_dsn_draft(design, original, candidate, settings):
    """Allow changes to routed copper only. A plane outline is not a fill."""
    from weaveengine.board import drawn_width
    from weaveengine.execution import FrozenRouting

    board = candidate.board
    if (settings.native_plane_validation or original.native_proof is not None
            or original.stats.get("native_validation_required")
            or board.estimated_planes or original.board.estimated_planes):
        raise ValueError("A DSN revision cannot replace external plane verification.")
    if (board.rules != original.board.rules or board.layers != design.board.layers
            or board.unrouted != design.board.unrouted
            or FrozenRouting._fixed(candidate) != FrozenRouting._fixed(design)):
        raise ValueError("Recovery changed DSN rules, layers or fixed geometry.")
    # The DSN audit has no native authorization for local exceptions. Use
    # the approved checkpoint's actual widths, including any class overrides.
    for wire in candidate.polylines:
        net = candidate.wire_net[wire]
        if drawn_width(board, net, wire, candidate.stats) < board.rules.drawn(net) - 1e-9:
            raise ValueError("Unauthorized local neck-down in the DSN.")
    if board.plane_nets:
        # Even a push on a *different* signal must not detach a fanout stub
        # from an unobservable fill. Freeze those tracks and plated contacts.
        def plane_copper(view):
            traces = {w: (view.wire_layer[w], view.wire_net[w], points,
                          drawn_width(view.board, view.wire_net[w], w, view.stats), view.teardrops.get(w))
                      for w, points in view.polylines.items() if view.wire_net[w] in board.plane_nets}
            vias = {v.pad_id: v for v in view.vias if v.net_id in board.plane_nets}
            return traces, vias

        if plane_copper(original) != plane_copper(candidate):
            raise ValueError("Recovery cannot alter access to unfilled planes in the DSN.")


def validate(checkpoint, candidate, deleted_nets=(), prior=None):
    """Return a publishable, detached display snapshot, or fail without changing either input."""
    from weaveengine._core import preserves_contacts
    design, original, settings, want = checkpoint
    if settings.ignore_keepouts:
        raise ValueError("Editing requires all keepouts to be enabled.")
    if not (design.board.native_easyeda == original.board.native_easyeda == candidate.board.native_easyeda):
        raise ValueError("The proposal does not match the loaded board format.")
    if candidate.native_proof or candidate.stats.get('native_validation_required'):
        raise ValueError("A local check cannot replace external verification.")
    if not candidate.board.native_easyeda:
        _check_dsn_draft(design, original, candidate, settings)
    want = _limits(candidate, want)
    result = copy.copy(candidate)
    result.stats = dict(candidate.stats)
    result.layers, result.kept = [], None
    result.board = copy.copy(candidate.board)
    result.board.pads = [p for p in candidate.board.pads if not p.is_via] + list(result.vias)
    result.stats.pop("_fanout_details", None)
    result.stats.pop("execution", None)
    result.stats.pop("native_validation", None)
    result.stats.pop("checkpoint_roots", None)
    result.stats.pop("plane_before_recovery", None)
    result.stats.pop("plane_recovered", None)
    result.stats.pop("humanization", None)
    result.stats.pop("teardrop_report", None)
    result.stats.pop("checkpoint_pad_groups", None)
    result.stats.pop("plane_islands", None)
    if result.board.native_easyeda:
        result.stats.pop("plane_left", None)
    else:
        # Match the SES writer exactly. assess_result re-reads the session and
        # compares its electrical partitions with this same in-memory copper.
        result.stats["teardrops_in_ses"] = settings.teardrops_in_ses
    result.stats.pop("bounded_checkpoint", None)
    result.stats.pop("unreachable", None)
    result.stats.pop("buried_pads", None)
    result.wire_pads = {k: pair for k, pair in candidate.wire_pads.items() if k in result.polylines}
    measured, dfm = assess_result(design, result, settings, want)
    if not permits_result(result, measured, dfm):
        reasons = list(measured.additional_problems) + list(measured.connectivity_errors)
        raise ValueError("Internal DRC failed. " + " · ".join(dict.fromkeys(reasons[:4] or
                         ["Check clearances, widths, vias, contacts and board outline."])))
    groups = verified_connectivity(result)
    if prior is None:
        prior = _partitions(original)
    if "manual_references" not in result.stats:
        # Headless callers can submit a cut without preparing GUI origins.
        # Recover intent from the untouched input, never from the edited board.
        baseline = copy.copy(original)
        ensure_references(baseline, prior)
        result.stats["manual_references"] = baseline.stats["manual_references"]
    for net, parts in prior.items():
        if net not in deleted_nets and not preserves_contacts(
                [sorted(g) for g in parts], [sorted(g) for g in groups.get(net, ())]):
            name = design.net_names.get(net, str(net))
            raise ValueError(f'The edit breaks a connection on {name}. Undo the edit or review the section.')
    valid, total = _counts(result, groups)
    # Keep original references where possible. The MST supplies missing
    # evidence only. Never reuse stale open connection IDs.
    centres = {p.pad_id: p.centre for p in result.board.pads if not p.is_via}
    result.connections = {}
    index = max(result.polylines, default=0) + 1
    for net, parts in sorted(groups.items()):
        for a, b, length in preferred_pairs(result, net, parts, centres):
            result.connections[index] = Connection(index, net, a, b, air_len=length)
            index += 1
    result.unrouted = list(result.connections)
    if len(result.unrouted) != total - valid:
        raise ValueError("Open connection count does not match measured connectivity.")
    result.stats.update(manual30=True, final_drc_ok=True, final_accepted=True,
                        checkpoint_pad_groups={n: sorted(sorted(g) for g in gs) for n, gs in groups.items()},
                        dfm=dfm)
    return design, result, settings, want


def _check_dsn_revision(source, checked):
    """A detached recovery is exportable as SES, never an EasyEDA editor state."""
    design, result, settings, want = checked
    stats = result.stats
    if (not supports_completion(source, settings) or design.board.native_easyeda
            or result.board.native_easyeda or result.native_proof is not None
            or not (stats.get("intensive40") or stats.get("completion41"))
            or not stats.get("manual30") or not stats.get("final_drc_ok")
            or not stats.get("final_accepted") or result.violations or result.kept is not None):
        raise ValueError("A DSN revision requires a validated recovery with all restrictions enabled.")
    from weaveengine.execution import connection_counts
    _check_dsn_draft(design, result, result, settings)
    expected = {net: frozenset(frozenset(part) for part in parts)
                for net, parts in stats.get("checkpoint_pad_groups", {}).items()}
    if (not expected or _partitions(result) != expected
            or connection_counts(expected) != (stats.get("routed"), stats.get("connections"))):
        raise ValueError("DSN contacts differ from the validated revision.")
    return design, result, settings, _limits(result, want)


def store_manual(source, checked):
    """Atomic replacement in the private profile, separate from the automatic checkpoint."""
    design, result, settings, want = checked
    if is_dsn(source):
        checked = _check_dsn_revision(source, checked)
    else:
        _check_inputs(source, settings)
    if not (result.stats.get("manual30") and result.stats.get("final_drc_ok")
            and result.stats.get("final_accepted") and not result.violations and result.kept is None
            and "checkpoint_pad_groups" in result.stats):
        raise ValueError("Edit has no final validation.")
    if not is_dsn(source):
        require_saved_contacts(result.stats["checkpoint_pad_groups"], _partitions(result), design.net_names)
    target = manual_file(source)
    target.parent.mkdir(parents=True, exist_ok=True)
    identity = stamp_resume({}, None, source, settings)
    fd, tmp = tempfile.mkstemp(prefix=".manual30-", dir=target.parent)
    try:
        with os.fdopen(fd, 'wb') as f:
            pickle.dump((identity, checked), f, protocol=5)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, target)
    finally:
        Path(tmp).unlink(missing_ok=True)
    return target


def load_manual(source, *, newest=True):
    target = manual_file(source)
    if not target.is_file():
        return None
    if newest:
        # A later validated automatic job takes precedence on reopening.
        if any(p.stat().st_mtime_ns > target.stat().st_mtime_ns
               for p in target.parent.glob("saved-*/routing.pkl")):
            return None
    with target.open('rb') as f:
        identity, checked = pickle.load(f)
    _, result, settings, _ = checked
    verify_resume(source, settings, identity)
    if not result.stats.get("manual30") or result.kept is not None:
        raise ValueError("Edit incompatible with the current version.")
    if is_dsn(source):
        return _check_dsn_revision(source, checked)
    return input_checkpoint(source, settings, checked)


def new_source(source, checked, settings, folder=None):
    """Rebuild through a validated native export. No geometry can silently vanish."""
    from weaveengine.io.easyeda_output import save_routing
    from weaveengine.settings import project_path
    _check_inputs(source, settings)
    stats = checked[1].stats
    if (not stats.get("manual30") or not stats.get("final_accepted")
            or not stats.get("final_drc_ok") or checked[1].violations
            or "checkpoint_pad_groups" not in stats):
        raise ValueError("Apply the validated edit first.")
    original = Path(source)
    path = Path(folder or original.parent)
    tag = time.strftime("%Y%m%d-%H%M%S")
    target = path / f"{original.stem}.manual-{tag}{original.suffix}"
    i = 1
    while target.exists():
        i += 1
        target = path / f"{original.stem}.manual-{tag}-{i}{original.suffix}"
    # Check the actual continuation rules while the native file is still
    # temporary. A failed repour must not leave a published copy on disk.
    saved = save_routing(source, target, checked, continuation_settings=settings)
    settings.save(project_path(saved))
    return saved
