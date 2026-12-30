"""Eligibility for the local, audited completion pass shared by both readers."""
from pathlib import Path


def is_dsn(source):
    return (source is not None and not getattr(source, "uid", None)
            and Path(source).suffix.lower() == ".dsn")


def supports_completion(source, settings):
    """Never replace a required external proof with an internal SES audit."""
    return (bool(getattr(source, "uid", None) or is_dsn(source))
            and not getattr(source, "redo", False)
            and not getattr(source, "study_folder", None)
            and not settings.ignore_keepouts
            and not settings.native_plane_validation)


def require_dsn_identity(opened, current):
    """Settings can change in the menu, but the board and its rules must match."""
    if not opened or any(opened[key] != current[key] for key in ("dsn_sha256", "rules_sidecar_sha256")):
        raise ValueError("The DSN or its rules have changed. Reopen the board before continuing.")


def can_recover_copper(result):
    """A DSN outline is not a fill. Don't wait for a timer for planes alone."""
    board = result.board
    if board.native_easyeda:
        return True
    if getattr(board, "estimated_planes", False):
        return False
    groups = result.stats.get("checkpoint_pad_groups")
    if not groups and board.plane_nets:
        # Older final results can lack the checkpoint cache. Only a mixed
        # board needs an electrical audit to distinguish signal and plane work.
        if not board.nets():
            return False
        from weaveengine.execution import copper_connectivity
        groups = copper_connectivity(result)
    return not groups or any(net not in board.plane_nets and len(parts) > 1
                             for net, parts in groups.items())
