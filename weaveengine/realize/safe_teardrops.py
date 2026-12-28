"""Decorate an accepted EasyEDA result without risking its bare copper."""
from dataclasses import replace

from shapely.errors import GEOSException

from weaveengine.realize.teardrop import teardrops


def _suspects(candidate, baseline, groups, broad):
    from weaveengine._core import suspect_tapers
    from weaveengine.io.ses import teardrop_tracks
    board = candidate.board
    def partitions(mapping):
        return {net: [list(part) for part in parts] for net, parts in mapping.items()}
    strokes = []
    for wire, polygons in candidate.teardrops.items():
        net = candidate.wire_net[wire]
        for index, polygon in enumerate(polygons):
            for stroke in teardrop_tracks(polygon, board.rules.drawn(net)):
                strokes.append((wire, index, net, candidate.wire_layer[wire], *stroke))
    return suspect_tapers(partitions(baseline), partitions(groups),
                          {p.pad_id: p.shape.bounds for p in board.pads if not p.is_via},
                          [(net, layer) for net, layer, _ in board.pours], strokes, broad)


def decorate(result, settings, want, assess, *, remaining=None):
    if not settings.teardrops:
        return result
    from weaveengine.execution import verified_connectivity
    baseline = None
    board = replace(result.board, pads=[p for p in result.board.pads if not p.is_via] + list(result.vias))
    candidate = replace(result, teardrops={}, stats=dict(result.stats))
    candidate.stats.update(teardrops_in_ses=True, physical_stage="teardrops")
    ends = {**{wire: (c.src, c.dst) for wire, c in result.connections.items()}, **result.wire_pads}
    audit = []
    error = None
    for layer in range(len(board.layers)):
        if remaining is not None and not remaining():
            return result
        lines = {w: points for w, points in result.polylines.items() if result.wire_layer[w] == layer}
        try:
            candidate.teardrops.update(teardrops(board, lines, result.wire_net, ends, layer,
                                                 settings.teardrop_max_length, settings.teardrop_max_width,
                                                 settings.teardrop_breathing, electrical=want, audit=audit, check=remaining))
        except GEOSException as failure:
            error = str(failure)
            break

    # Each record keeps its original index. SES provenance uses the index of
    # the currently written drop, which may shift after a removal.
    records = {}
    for row in audit:
        if row["part"] is not None:
            records.setdefault(row["wire"], []).append(row)
    broad = False
    for _ in range(6):
        if error or not candidate.teardrops or (remaining is not None and not remaining()):
            break
        try:
            measured, dfm = assess(candidate)
        except (GEOSException, ValueError) as failure:
            error = str(failure)
            break
        if measured.ok:
            if baseline is None:
                baseline = verified_connectivity(result)
            try:
                groups = verified_connectivity(candidate)
            except (GEOSException, ValueError) as failure:
                error = str(failure)
                break
            if groups != baseline:
                if not result.board.native_easyeda or result.native_proof is not None:
                    break
                try:
                    removals = _suspects(candidate, baseline, groups, broad)
                except (ImportError, GEOSException, ValueError) as failure:
                    error = str(failure)
                    break
                if not removals:
                    break
                for wire, index in sorted(removals, reverse=True):
                    records[wire].pop(index).update(status="omitted", reason="connectivity_change")
                    candidate.teardrops[wire].pop(index)
                    if not candidate.teardrops[wire]:
                        del candidate.teardrops[wire]
                broad = True
                continue
            candidate.stats["teardrops_in_ses"] = settings.teardrops_in_ses
            candidate.stats["teardrop_report"] = _report(audit)
            if dfm is not None and settings.teardrops_in_ses:
                candidate.stats["dfm"] = dfm
            return candidate
        removals = set()
        for issue in measured.issues:
            drops = [(item["id"], item["part"]) for item in issue["items"] if item["kind"] == "drop"]
            if drops:
                removals.add(max(drops))
        if not removals:
            break
        for wire, index in sorted(removals, reverse=True):
            records[wire].pop(index).update(status="omitted", reason="physical_check")
            candidate.teardrops[wire].pop(index)
            if not candidate.teardrops[wire]:
                del candidate.teardrops[wire]

    # The bare result was independently accepted before decorating.
    for row in audit:
        if row["status"] != "omitted":
            row.update(status="omitted", reason="kept_bare")
    stats = dict(result.stats, teardrop_report=_report(audit))
    if error:
        stats["teardrop_report"]["geometry_error"] = error
    return replace(result, stats=stats)


def _report(audit):
    return dict(full=sum(row["status"] == "full" for row in audit),
                reduced=sum(row["status"] == "reduced" for row in audit),
                omitted=sum(row["status"] == "omitted" for row in audit),
                omitted_at=[row for row in audit if row["status"] == "omitted"])
