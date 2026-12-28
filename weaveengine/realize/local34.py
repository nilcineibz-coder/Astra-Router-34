"""Bridge between the local Rust repair and the existing layer DRC."""
from weaveengine.realize import drc


def _rows(issues):
    return [(v.kind, v.wires, v.distance, v.required, v.at) for v in issues]


def repair34(board, lines, violations, wire_net, layer):
    if not board.native_easyeda or not violations:
        return lines, violations
    from weaveengine._core import local34

    verified = None

    def check(patch):
        nonlocal verified
        verified = drc.check(board, {**lines, **patch}, wire_net, layer)
        return _rows(verified)

    rules = board.rules
    stats = getattr(board, "_local34_stats", {})
    changed = local34(lines, wire_net, (rules.trace_width, rules.net_width), rules.pitch,
                      _rows(violations), check, stats)
    board._local34_stats = stats
    # The kernel only returns the last tested patch. An unsuccessful batch
    # must return the original result, not the last diagnostic list.
    if not changed:
        return lines, violations
    return {**lines, **changed}, verified
