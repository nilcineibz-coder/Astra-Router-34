"""Binding for a tentative via displacement on the private checkpoint only."""

from weaveengine import _core
from weaveengine.realize import drc
from weaveengine.topo import sites


def _rows(problems):
    return [(v.layer, v.kind, v.wires, v.distance, v.required, v.at) for v in problems]


def repair_via(ctx, lines, violations, wire_net, audit, check):
    if (not violations or not ctx.options.slide or not ctx.board.native_easyeda
            or getattr(ctx.board, "_local_zones", ()) or getattr(ctx, "regional_patches", ())):
        return lines, violations
    board = ctx.board
    original = {p.pad_id for p in board.pads}
    movable = [(pad, s.net, s.centre, board.rules.via_diameter / 2.)
               for pad, s in ctx.layers[0].pmap.sites.items()
               if s.active and pad not in original]
    if not movable:
        return lines, violations
    ends = {w: (c.src, c.dst, c.net_id, c.parent, c.layer)
            for w, c in ctx.conns.items() if c.layer is not None}
    if not lines.keys() <= ends.keys():
        return lines, violations
    before = _rows(violations)
    offers = _core.via_trials34(board.rules.pitch, movable, ends, lines, before)
    audit["via34_offers"] = len(offers)
    for pad, point, patch in offers:
        check()
        marks = [sites.mark(l.pmap, l.state) for l in ctx.layers]
        accepted = False
        try:
            if not ctx.move_via(pad, point):
                continue
            trial = {**lines, **patch}
            work = ctx.board_with_vias()
            after = []
            for layer in ctx.layers:
                check()
                pieces = {w: pts for w, pts in trial.items() if w in ends and ends[w][-1] == layer.index}
                after.extend(drc.check(work, pieces, wire_net, layer.index))
            audit["via34_checked"] = True
            if _core.via_accept34(before, _rows(after)):
                audit["via34_resolved"] = len(violations) - len(after)
                accepted = True
                return trial, after
            # One complete multilayer check per candidate at most.
            break
        finally:
            if not accepted:
                for layer, mark in zip(ctx.layers, marks):
                    sites.undo(layer.pmap, layer.state, *mark)
    return lines, violations
