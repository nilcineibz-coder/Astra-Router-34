"""Versioned fabrication policy; project targets are distinct from fab limits.

This is a local, partial DFM check, not a JLCDFM certification. Dimensions are
millimetres. The profile covers conventional rigid FR4, through vias and 1/2 oz
copper. The copper selection is the maximum on any layer (conservative).
"""
import math
from dataclasses import asdict, dataclass

CAPABILITIES = "https://jlcpcb.com/capabilities/pcb-capabilities"
MASK_GUIDE = "https://jlcpcb.com/blog/tssop-package-guide"
REVISION = "jlcpcb-fr4-2026-12-06"
COLORS = {"green": "Verde", "red": "Vermelha", "yellow": "Amarela", "blue": "Azul",
          "purple": "Roxa", "black": "Preta", "white": "Branca"}
GRADES = {"good": "Bom", "reasonable": "Razoável", "bad": "Ruim"}
RULE_LABELS = {"trace_width": "Largura das trilhas", "clearance": "Afastamento do cobre",
               "via_diameter": "Diâmetro das vias", "via_drill": "Furo das vias", "edge_clearance": "Cobre até a borda"}


def describe_change(change):
    previous = "não informado" if change["original_mm"] is None else f"{change['original_mm']:g}"
    return f"{change['label']}: {previous} → {change['effective_mm']:g} mm"


@dataclass(frozen=True)
class Limits:
    trace_width: float
    clearance: float
    via_drill: float
    via_annulus: float
    edge_clearance: float
    mask_pad_gap: float
    via_hole_spacing: float = .20
    mask_bridge: float = .10
    mask_to_track: float = .09

    @property
    def via_diameter(self):
        return self.via_drill + 2 * self.via_annulus


def limits(settings, layers, *, recommended=False):
    """No HDI/BGA exceptions or unqualified copper weights are guessed."""
    if not 1 <= layers <= 32:
        raise ValueError("O perfil JLCPCB exige entre 1 e 32 camadas de cobre.")
    if settings.copper_weight not in ("1oz", "2oz") or settings.solder_mask_color not in COLORS:
        raise ValueError("Cobre ou cor de máscara fora do perfil JLCPCB implementado.")
    heavy = settings.copper_weight == "2oz"
    width = (.16 if layers <= 2 else .15) if heavy else (.10 if layers <= 2 else .09)
    # Pad-to-trace remains >= .10 even on multilayer; the engine currently has
    # one clearance. Do not use the .09 trace-to-trace limit for every object.
    clearance = max(width, .10)
    dark = settings.solder_mask_color in ("black", "white")
    mask_gap = .20 if heavy else ((.15 if dark else .13) if recommended else (.13 if dark else .10))
    # .20 copper / .30 drill / .60 diameter are OUR conservative targets.
    # Only the minimums, .20 preferred drill and .075 preferred via annulus
    # are published capabilities; do not call our targets JLCDFM thresholds.
    return Limits(max(width, .20) if recommended else width,
                  max(clearance, .20) if recommended else clearance,
                  .30 if recommended or layers == 1 else .15, .15 if recommended else (.10 if layers == 1 else .05),
                  .40 if settings.edge_process == "vcut" else (.30 if recommended else .20),
                  mask_gap, via_hole_spacing=.30 if recommended else .20)


def classify(value, minimum, target):
    if not math.isfinite(value) or value < minimum - 1e-9:
        return "bad"
    return "good" if value >= target - 1e-9 else "reasonable"


def _item(name, value, floor, target, source=CAPABILITIES):
    return {"item": name, "measured_mm": value, "minimum_mm": floor, "target_mm": target,
            "grade": classify(value, floor, target), "minimum_source": CAPABILITIES,
            "target_source": source if source == MASK_GUIDE else "Alvo conservador do projeto WeaveEngine"}


def report(design, settings, measured=None):
    """Grade only verified items; missing data remains explicit, never 'good'."""
    board, rules = design.board, design.board.rules
    count = len(board.layers) + len(board.unrouted)
    floor, target = limits(settings, count), limits(settings, count, recommended=True)
    items = []
    widths = [rules.drawn(n) for n in board.net_names] or [rules.trace_width]
    items.append(_item("Largura mínima configurada", min(widths), max(floor.trace_width, rules.electrical_min_width),
                       max(target.trace_width, rules.electrical_min_width)))
    if rules.electrical_min_width > floor.trace_width:
        items[-1]["minimum_source"] = "Mínimo elétrico importado (mais restritivo que o limite de fabricação)"
    items.append(_item("Afastamento configurado", rules.clearance - rules.margin, floor.clearance, target.clearance))
    edge = rules.clearance if rules.edge_clearance is None else rules.edge_clearance
    items.append(_item("Cobre até a borda configurado", edge - rules.margin, floor.edge_clearance, target.edge_clearance))
    items.append(_item("Furo das vias configurado", rules.via_drill, floor.via_drill, target.via_drill))
    items.append(_item("Anel das vias configurado", (rules.via_diameter - rules.via_drill) / 2,
                       floor.via_annulus, target.via_annulus))
    pending = ["Gerbers finais, furos de pads, empilhamento, impedância, serigrafia e regras especiais não certificados.",
               "A cor da máscara deve ser repetida no pedido de fabricação; o formato SES não a transporta."]
    if measured is not None:
        for title, metric, low, high in (
            ("Trilha a trilha no SES", "track_to_track", floor.clearance, target.clearance),
            ("Trilha a pad no SES", "track_to_pad", floor.clearance, target.clearance),
            ("Via a cobre no SES", "via_to_copper", floor.clearance, target.clearance),
            ("Trilha a borda no SES", "track_to_edge", floor.edge_clearance, target.edge_clearance),
            ("Via a borda no SES", "via_to_edge", floor.edge_clearance, target.edge_clearance)):
            value = getattr(measured, metric)
            if value != math.inf:
                items.append(dict(_item(title, value, low, high), origin="generated",
                                  locations=getattr(measured, "locations", {}).get(metric, [])))
        actual_widths = [w for values in measured.widths.values() for w in values]
        if actual_widths:
            items.append(dict(_item("Largura mínima no SES", min(actual_widths), floor.trace_width, target.trace_width),
                              origin="generated", locations=getattr(measured, "locations", {}).get("width", [])))
    else:
        pending.append("Geometria das trilhas: verificar o SES exportado.")
    # Pad-to-pad is a separate fabrication rule; a permissive mask colour is
    # not permission to place different-net SMD copper below this spacing.
    smd = [p for p in board.pads if not p.is_via and p.layers is not None and len(p.layers) == 1]
    if smd:
        import shapely
        tree = shapely.STRtree([p.shape for p in smd])
        nearest = math.inf
        locations = []
        minimum, recommended = max(.15, floor.clearance), max(.20, target.clearance)
        for i, pad in enumerate(smd):
            for j in tree.query(pad.shape.buffer(recommended)):
                other = smd[j]
                if j <= i or pad.layers != other.layers or (pad.net_id >= 0 and pad.net_id == other.net_id):
                    continue
                gap = pad.shape.distance(other.shape)
                nearest = min(nearest, gap)
                if board.native_easyeda and gap < recommended:
                    locations.append(dict(pads=[pad.name, other.name],
                                          nets=[board.net_names.get(pad.net_id), board.net_names.get(other.net_id)],
                                          layer=(board.layers + board.unrouted)[next(iter(pad.layers))],
                                          at=[pad.centre, other.centre], measured_mm=gap,
                                          grade=classify(gap, minimum, recommended)))
        if nearest != math.inf:
            items.append(dict(_item("Cobre entre pads SMD de redes distintas", nearest, minimum, recommended),
                              origin="original", locations=locations))
    # Imported openings are checked separately from copper pad spacing. A
    # copper gap is NOT a mask bridge when the apertures have an expansion.
    openings = board.mask_openings
    if openings:
        import shapely
        tree = shapely.STRtree([o[0] for o in openings])
        smallest = math.inf
        for i, (shape, layer, name) in enumerate(openings):
            for j in tree.query(shape.buffer(max(target.mask_pad_gap, target.mask_bridge))):
                if j <= i or openings[j][1] != layer or openings[j][2] == name:
                    continue
                smallest = min(smallest, shape.distance(openings[j][0]))
        if smallest != math.inf:
            items.append(dict(_item("Ponte entre aberturas de máscara importadas", smallest, floor.mask_bridge, target.mask_bridge), origin="original"))
    pending.append("Máscara: cobertura parcial das aberturas importadas; conferir Gerbers no JLCDFM.")
    if board.native_fill_status or board.native_fills:
        pending.append("Planos importados: preenchimento em cache não usado como prova de conexão; "
                       "recalcular e verificar a cópia nativa no KiCad.")
    # Colour-specific published values refer to spacing BETWEEN PADS intended
    # to retain a mask dam; do not silently apply them as copper clearances.
    pads = [p for p in board.pads if not p.is_via and p.mask_layers]
    if pads:
        import shapely
        tree = shapely.STRtree([p.shape for p in pads])
        nearest = math.inf
        for i, pad in enumerate(pads):
            for j in tree.query(pad.shape.buffer(target.mask_pad_gap)):
                other = pads[j]
                if j <= i or not pad.mask_layers.intersection(other.mask_layers) or pad.name == other.name:
                    continue
                nearest = min(nearest, pad.shape.distance(other.shape))
        if nearest != math.inf:
            items.append(dict(_item("Espaço entre pads para manter ponte de máscara", nearest,
                                    floor.mask_pad_gap, target.mask_pad_gap, MASK_GUIDE), origin="original"))
    worst = max((x["grade"] for x in items), key={"good": 0, "reasonable": 1, "bad": 2}.get)
    if measured is not None and not measured.ok:
        worst = "bad"
    layer_names = [*board.layers, *board.unrouted]
    names = lambda nets: sorted(board.net_names.get(net, str(net)) for net in nets)
    policies = [{"layer": layer_names[index], "routable": index < len(board.layers),
                 "allowed_nets": None if rule.allowed_nets is None else names(rule.allowed_nets),
                 "forbidden_nets": names(rule.forbidden_nets), "preferred_nets": names(rule.preferred_nets),
                 "preference_factor": rule.preference_factor}
                for index, rule in sorted(board.layer_constraints.items())]
    return {"profile": REVISION, "scope": "Verificação local parcial; não equivale à aprovação JLCDFM",
            "grade": worst, "label": GRADES[worst], "solder_mask_color": settings.solder_mask_color,
            "copper_weight": settings.copper_weight, "layers": count, "require_good": settings.require_good_dfm,
            "accepted_checked_items": worst == "good" or (worst == "reasonable" and not settings.require_good_dfm),
            "certified_for_manufacturing": False, "items": items, "pending": pending,
            "layer_policies": policies,
            "native_fills": {"cached_islands": len(board.native_fills), "used_for_connectivity": False,
                             "requires_native_validation": bool(board.native_fill_status or board.native_fills)},
            "minimums": asdict(floor), "targets": asdict(target),
            "target_origin": "Alvos conservadores do WeaveEngine; não são limiares oficiais do JLCDFM",
            "sources": [CAPABILITIES, MASK_GUIDE], "verified_on": "2026-12-06"}


def apply_profile(design, settings, *, relaxed=False):
    """Apply general fabrication rules while retaining explicit class floors."""
    if relaxed and settings.require_good_dfm:
        raise ValueError("O limite mínimo Bom está ativo; relaxamento não permitido.")
    board, rules = design.board, design.board.rules
    selected = limits(settings, len(board.layers) + len(board.unrouted), recommended=not relaxed)
    original = {n: getattr(rules, n) for n in ("trace_width", "clearance", "via_diameter", "via_drill", "edge_clearance")}
    rules.trace_width = max(settings.trace_width or selected.trace_width, selected.trace_width, rules.electrical_min_width)
    rules.clearance = max(settings.clearance or selected.clearance, selected.clearance, rules.electrical_clearance)
    rules.edge_clearance = max(settings.edge_clearance or selected.edge_clearance, selected.edge_clearance,
                               rules.electrical_edge)
    rules.via_drill = max(settings.via_drill or selected.via_drill, selected.via_drill, rules.electrical_via_drill)
    rules.via_diameter = max(settings.via_diameter or selected.via_diameter,
                             rules.via_drill + 2 * max(selected.via_annulus, rules.electrical_via_annulus),
                             rules.electrical_via_diameter)
    # Explicit widths may encode impedance as well as current. Preserve them
    # exactly; the DFM report will expose any conflict with the selected target.
    rules.net_width = dict(rules.net_width)
    rules.net_drawn = {}  # no previous relaxation may leak into a fresh attempt
    # Whole-net narrowing must not undercut the selected target or an electrical
    # class. Local neck-down needs a separate length/current-aware implementation.
    rules.min_width = max(selected.trace_width, rules.electrical_min_width)
    rules.protect_class_widths = True
    if board.native_easyeda:
        rules.via_hole_spacing = max(rules.via_hole_spacing,
                                    limits(settings, len(board.layers) + len(board.unrouted)).via_hole_spacing)
    rules.via_clearance = max(rules.via_clearance,
                              max(.20, rules.electrical_hole_clearance) - (rules.via_diameter - rules.via_drill) / 2)
    for pad in board.pads:
        if pad.mask_layers:
            pad.clearance = max(pad.clearance, pad.mask_expansion + selected.mask_to_track)
    changes = [{"rule": n, "label": RULE_LABELS[n], "original_mm": v, "effective_mm": getattr(rules, n)}
               for n, v in original.items() if v != getattr(rules, n)]
    design.fabrication = {"profile": REVISION, "relaxed": relaxed, "changes": changes}
    return [f"DFM JLCPCB: máscara {COLORS[settings.solder_mask_color]}, {settings.copper_weight}; "
            + ("limite Razoável permitido" if relaxed else "alvo Bom"),
            *["  " + describe_change(c) for c in changes]]


def sync_via_padstack(design, previous, *, force=False):
    """The exported padstack must describe the geometry actually routed."""
    rules = design.board.rules
    if force or previous != (rules.via_diameter, rules.via_drill):
        design.via_shapes = []
        last = len(design.board.layers) + len(design.board.unrouted) - 1
        design.via_padstack = f"Via[0-{last}]_{rules.via_diameter * 1000:g}:{rules.via_drill * 1000:g}_um"


def permits_result(result, measured, dfm):
    """Electrical rules are mandatory; the EasyEDA DFM grade is informative."""
    return (measured.ok and not result.violations
            and (dfm is None or result.board.native_easyeda or dfm["accepted_checked_items"]))


def measure_result(design, result, path, settings, want, *, sources=None):
    """Re-read the exported copper against the widths actually selected."""
    import copy
    from weaveengine.io.check import measure, session_connectivity
    from weaveengine.execution import copper_connectivity, connection_counts
    checked = copy.copy(design)
    checked.board = copy.copy(design.board)
    checked.board.rules = result.board.rules
    local = checked.board.native_easyeda and settings.relaxamento_congestionado and not settings.require_good_dfm
    with_dfm = settings.fabrication_profile == "jlcpcb" or local
    necks = {}
    access = (checked.board.native_easyeda and settings.narrow_to_reach and settings.recuperacao_local
              and settings.fabrication_profile == "jlcpcb" and result.stats.get("local_necks"))
    if local or access:
        from shapely.geometry import LineString
        from weaveengine.plan.local_rules import LocalRules
        policy = LocalRules.for_board(settings, checked.board)
        if local:
            checked.board._local_rules = policy
            checked.board._local_zones = getattr(result.board, "_local_zones", ())
        for wire, spec in result.stats.get("local_necks", {}).items():
            if wire not in result.polylines:
                continue
            layer = result.wire_layer[wire]
            name = checked.net_names[result.wire_net[wire]]
            if spec.get("access_bom"):
                from shapely.geometry import Point
                pad = next((p for p in checked.board.pads if p.pad_id == spec["pad"]), None)
                line = LineString(result.polylines[wire])
                if (not access or spec["level"] != 0 or pad is None or pad.net_id != result.wire_net[wire]
                        or not pad.on(layer) or result.wire_net[wire] not in checked.board.rules.escape_widths
                        or pad.shape.distance(Point(line.coords[0]))+line.length > policy.neck_reach+1e-6):
                    continue
            elif not local:
                continue
            necks[wire] = dict(net=name, layer_name=checked.board.layers[layer],
                               path=LineString(result.polylines[wire]), maximum_mm=policy.neck_reach,
                               width_mm=max(spec["width_mm"], policy.minimum_width(name, layer, spec["level"]),
                                            checked.board.rules.escape_widths.get(result.wire_net[wire], 0.)))
    if sources is not None:
        advisory = {}
        if with_dfm:
            layers = len(checked.board.layers) + len(checked.board.unrouted)
            floor = limits(settings, layers)
            target = limits(settings, layers, recommended=True)
            advisory = {metric: (floor.clearance, target.clearance)
                        for metric in ("track_to_track", "track_to_pad", "via_to_copper")}
            advisory.update({metric: (floor.edge_clearance, target.edge_clearance)
                             for metric in ("track_to_edge", "via_to_edge")})
            advisory["width"] = (floor.trace_width, target.trace_width)
            advisory["drill_to_drill"] = (floor.via_hole_spacing, target.via_hole_spacing)
        measured = measure(checked, path, *want, sources=sources, advisory=advisory, necks=necks)
    else:
        measured = measure(checked, path, *want)
    # A valid in-memory connection must survive SES rounding, padstack layer
    # spans and the exact teardrop tracks written to the file.
    ses_partitions = None
    try:
        ses_partitions = session_connectivity(checked, result, path)
        if ses_partitions != copper_connectivity(result):
            measured.connectivity_errors.append("A conectividade do SES difere do cobre validado em memória.")
            for kind, wire, part, net, layer, at in (sources or {}).get("collapsed", ()):
                measured.issues.append(dict(rule="collapsed_trace", items=[dict(
                    kind=kind, id=wire, part=part, net=design.net_names.get(net, str(net)), layer=layer, at=at)]))
    except ValueError as error:
        measured.connectivity_errors.append(str(error))
    dfm = report(checked, settings, measured) if with_dfm else None
    if dfm is not None:
        from weaveengine.io.check import read_session, read_session_via_sizes
        import shapely
        from shapely.geometry import LineString, Point
        wires, vias = read_session(path)
        # Spacing between drilled vias also applies to vias of the SAME net.
        # SES has no drill field; this uses the selected drill, encoded in our
        # generated padstack name, which the target CAD must confirm on import.
        if len(vias) > 1:
            points = [Point(x, y) for _, x, y in vias]
            tree = shapely.STRtree(points)
            closest = math.inf
            locations = []
            drill = checked.board.rules.via_drill
            drills = ([drill_mm for _, drill_mm in read_session_via_sizes(path, drill)]
                      if local else [drill] * len(vias))
            reach = max(drills) + .30
            for i, point in enumerate(points):
                for j in tree.query(point.buffer(reach)):
                    if j > i:
                        gap = point.distance(points[j]) - (drills[i] + drills[j]) / 2
                        if gap < closest:
                            closest = gap
                            locations = [dict(net=vias[k][0], at=tuple(vias[k][1:])) for k in (i, j)]
            if closest != math.inf:
                dfm["items"].append(dict(_item("Entre furos das vias exportadas", closest, .20, .30),
                                         origin="generated", locations=locations))
        openings = checked.board.mask_openings
        if openings and wires:
            tree = shapely.STRtree([o[0] for o in openings])
            net_for_pad = {p.name: p.net_id for p in checked.board.pads}
            layers = {name: i for i, name in enumerate(checked.board.layers + checked.board.unrouted)}
            smallest = math.inf
            for name, layer, width, points in wires:
                if len(points) < 2:
                    continue
                copper = LineString(points).buffer(width / 2)
                for j in tree.query(copper.buffer(.09)):
                    aperture, side, pad_name = openings[j]
                    pad_net = net_for_pad.get(pad_name, -1)
                    if side != layers.get(layer) or (pad_net >= 0 and pad_net == checked.net_ids.get(name)):
                        continue
                    smallest = min(smallest, copper.distance(aperture))
            if smallest != math.inf:
                dfm["items"].append(dict(_item("Máscara importada até trilha de outra rede", smallest, .09, .09), origin="generated"))
        dfm["grade"] = max((x["grade"] for x in dfm["items"]), key={"good": 0, "reasonable": 1, "bad": 2}.get)
        problems = list(measured.additional_problems)
        if measured.wrong_width:
            problems.append("Larguras abaixo das regras das redes: " + ", ".join(sorted(set(measured.wrong_width))))
        if measured.crossings:
            problems.append(f"{measured.crossings} cruzamentos entre redes diferentes.")
        if measured.vias_in_keepout or measured.track_to_keepout < -1.1e-3:
            problems.append("Cobre em área proibida.")
        if result.violations:
            problems.append(f"O motor ainda reporta {len(result.violations)} violações geométricas.")
        dfm["problems"] = problems
        if not measured.ok or result.violations:
            dfm["grade"] = "bad"
        dfm["advisory"] = checked.board.native_easyeda
        dfm["label"] = ("Abaixo de Razoável" if dfm["advisory"] and dfm["grade"] == "bad" else GRADES[dfm["grade"]])
        for entry in dfm["items"]:
            entry.setdefault("origin", "configuration")
        if dfm["advisory"]:
            dfm["generated_findings"] = measured.dfm_locations
        if local:
            from weaveengine.plan.local_rules import zone_report
            dfm["local_zones"] = [dict(zone, severity="aviso") for zone in zone_report(result.board)]
            dfm["local_necks"] = [dict(spec, wire=wire, severity="aviso")
                                  for wire, spec in result.stats.get("local_necks", {}).items()
                                  if wire in result.polylines]
        dfm["accepted_checked_items"] = dfm["grade"] == "good" or (dfm["grade"] == "reasonable" and not settings.require_good_dfm)
        dfm["electrical_pass"] = measured.ok and not result.violations
        dfm["routing_complete"] = result.complete
        dfm["connectivity_verified"] = not measured.connectivity_errors
        dfm["connectivity_verified_scope"] = "ses_against_in_memory_tracks_vias_and_fixed_copper"
        ses_valid, ses_total = connection_counts(ses_partitions) if ses_partitions is not None else (None, None)
        dfm["ses_connectivity"] = dict(valid=ses_valid, total=ses_total,
                                       complete=ses_partitions is not None and ses_valid == ses_total and not measured.connectivity_errors,
                                       verified=not measured.connectivity_errors,
                                       scope="ses_and_imported_fixed_copper", contains_planes=False)
        proof = getattr(result, "native_proof", None)
        if proof is not None:
            dfm["native_checkpoint"] = dict(proof.summary(), matches_result=proof.matches_result(result))
            dfm["routing_complete_scope"] = "native_checkpoint"
            dfm["routing_complete_note"] = ("A conclusão considera os planos da cópia KiCad validada. "
                                             "O SES não contém esses planos; consulte ses_connectivity para sua conectividade sem planos.")
        else:
            dfm["routing_complete_scope"] = "ses_and_imported_fixed_copper"
        dfm["execution"] = result.stats.get("execution")
        dfm["connections"] = result.stats.get("connections", 0)
        dfm["routed"] = result.stats.get("routed", 0)
        dfm["rule_changes"] = design.fabrication.get("changes", [])
        dfm["relaxed"] = design.fabrication.get("relaxed", False)
    return measured, dfm


def assess_result(design, result, settings, want):
    """Validate a candidate without committing any user output."""
    import os
    import tempfile
    from weaveengine.io.ses import write_ses
    with tempfile.TemporaryDirectory(prefix="weaveengine-dfm-") as directory:
        path = os.path.join(directory, "candidate.ses")
        if result.board.native_easyeda:
            sources = {}
            write_ses(design, result, path, teardrops=result.stats.get("teardrops_in_ses", settings.teardrops_in_ses),
                      sources=sources)
            return measure_result(design, result, path, settings, want, sources=sources)
        write_ses(design, result, path, teardrops=settings.teardrops_in_ses)
        return measure_result(design, result, path, settings, want)


def export_checked(design, result, path, settings, want):
    """Reject an unacceptable candidate before replacing an existing SES.

    The report carries the SES hash, so a stale sidecar cannot attest to a
    different file after an interrupted two-file publication.
    """
    import hashlib
    import os
    import tempfile
    from weaveengine.io.atomic import write_json
    from weaveengine.io.ses import write_ses
    destination = os.path.abspath(path)
    fd, temporary = tempfile.mkstemp(prefix=".weaveengine-dfm-", suffix=".ses", dir=os.path.dirname(destination))
    os.close(fd)
    try:
        if result.board.native_easyeda:
            sources = {}
            write_ses(design, result, temporary,
                      teardrops=result.stats.get("teardrops_in_ses", settings.teardrops_in_ses), sources=sources)
            measured, dfm = measure_result(design, result, temporary, settings, want, sources=sources)
        else:
            write_ses(design, result, temporary, teardrops=settings.teardrops_in_ses)
            measured, dfm = measure_result(design, result, temporary, settings, want)
        if (dfm is None or result.board.native_easyeda) and (not measured.ok or result.violations):
            problems = "; ".join(measured.additional_problems) or "violações das regras originais"
            raise ValueError("Validação do SES reprovada: " + problems + ". O SES anterior foi preservado.")
        if dfm is not None:
            with open(temporary, "rb") as stream:
                dfm["ses_sha256"] = hashlib.file_digest(stream, "sha256").hexdigest()
            if not permits_result(result, measured, dfm):
                rejected = destination + ".rejected.dfm.json"
                write_json(rejected, dfm)
                raise ValueError(f"DFM {dfm['label']}: fora da exigência selecionada. "
                                 f"O SES anterior foi preservado. Detalhes: {rejected}")
        os.replace(temporary, destination)
        if dfm is not None:
            write_json(destination + ".dfm.json", dfm)
        return measured, dfm
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
