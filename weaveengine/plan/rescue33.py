"""Marshal the private sanitation checkpoint and validated contacts to Rust.

The original proposal is sent before this optional branch. Neither the
sanitized topology nor an unverified patch is installed in the live search.
"""
from copy import copy
from time import monotonic

from shapely.errors import GEOSException

from weaveengine import resources
from weaveengine.execution import verified_connectivity
from weaveengine.plan import regional, signal_bridge


def risk(ctx, violations=(), conflicts=(), generation=0):
    from weaveengine._core import risk33

    board = ctx.board
    rules = board.rules
    local = ctx.options.local_rules
    roots = [(w, (c.net_id, c.src, c.dst), c.air_len, rules.drawn(c.net_id),
              c.fails, len(c.layers), len(c.sites))
             for w, c in ctx.conns.items() if c.parent is None and c.routed]
    rows = [(getattr(v, "kind", ""), getattr(v, "layer", 0), group)
            for v, group in zip(violations, conflicts)]
    currents = {net: local.amps.get(name.strip().casefold(), 0.) or 0.
                for net, name in board.net_names.items()} if local else {}
    costs, memory, repeats = risk33(
        roots, rows, rules.trace_width, currents, set(board.plane_nets),
        getattr(ctx, "_retirement_memory33", {}) if rows else {}, generation)
    if rows:
        ctx._retirement_memory33 = memory
    return costs, repeats


def _parts(groups):
    return {net: sorted(sorted(group) for group in parts) for net, parts in groups.items()}


def propose(ctx, base, trials, check, deadline, metrics):
    """Build one bounded additive alternative on the freshly sanitized copper."""
    from weaveengine._core import rescue_queue33

    if not (trials and base.kept and base.board.native_easyeda and ctx.options.regional_recovery):
        return None
    check()
    start = monotonic()
    mem = resources.memory_info()
    by_work = getattr(ctx.options, "gestao38", False)
    remaining = (deadline - start) if deadline is not None else float("inf")
    # Use Rust's task and RAM bounds. Only legacy searches budget seconds per repair.
    selected, seconds = rescue_queue33(
        trials, float("inf") if by_work else remaining,
        mem.used_fraction or 0., mem.commit / mem.commit_limit if mem.commit_limit else 0.,
        mem.available)
    metrics.update(selected=selected, attempted=0, seconds=None if by_work else seconds)
    if not selected:
        return None
    until = start + (remaining if by_work else seconds)

    def within():
        check()
        if monotonic() >= until:
            raise regional.Expired()

    try:
        # The previous checkpoint's partitions may no longer describe this
        # draft, even if the number of routed roots has not changed.
        frozen = copy(base)
        frozen.stats = dict(base.stats)
        before = _parts(verified_connectivity(frozen))
        frozen.stats["checkpoint_pad_groups"] = before
        within()
        extra = signal_bridge.propose(ctx, frozen, check, until, metrics,
                                      focus_roots33=set(selected))
        if extra is None:
            return None
        within()
        extra.stats.pop("checkpoint_pad_groups", None)
        targets = [(c.net_id, c.src, c.dst) for w in selected if (c := base.connections.get(w))]
        extra.stats["_rescue33"] = before, targets
        return extra
    except regional.Expired:
        metrics["timeout33"] = True
    except GEOSException as error:
        metrics["geometry_error33"] = str(error)
    finally:
        metrics["elapsed33"] = monotonic() - start


def accepted(candidate, groups):
    from weaveengine._core import rescue_accept33

    before, targets = candidate.stats.pop("_rescue33")
    return rescue_accept33(before, _parts(groups), targets, candidate.stats.pop("_signal_pairs", ()))
