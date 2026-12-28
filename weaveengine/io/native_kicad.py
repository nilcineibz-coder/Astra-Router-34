"""Export into a new native KiCad copy, refill zones and run real KiCad DRC."""
import hashlib
import json
import math
import os
import re
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time

from shapely.geometry import Polygon
from shapely.ops import unary_union

from weaveengine.fabrication import export_checked
from weaveengine.io.atomic import write_json


class NativeExportCancelled(ValueError):
    pass


class NativeDeadlineExceeded(NativeExportCancelled):
    pass


def budget_cancel(cancel=None, deadline=None):
    """Compose cancellation with one absolute deadline, never a renewed budget."""
    if deadline is not None and (type(deadline) not in (int, float) or not math.isfinite(deadline)):
        raise ValueError("O prazo nativo deve ser um instante monotônico finito")
    def stopped():
        if deadline is not None and time.monotonic() >= deadline:
            raise NativeDeadlineExceeded("A validação nativa excedeu o prazo da fase; checkpoint não admitido")
        return cancel is not None and (cancel() if callable(cancel) else cancel.is_set())
    return stopped


ESSENTIAL_CHECKS = ("annular_width", "clearance", "copper_edge_clearance", "drill_out_of_range", "hole_clearance",
                    "invalid_outline", "item_on_disabled_layer", "items_not_allowed", "shorting_items",
                    "track_width", "tracks_crossing", "unconnected_items", "zones_intersect")


def _source_revision(source, provenance):
    expected = provenance.get("source_sha256")
    related = provenance.get("source_related_sha256")
    if not expected or not isinstance(related, dict) or any(suffix not in related for suffix in (".kicad_pro", ".kicad_dru")):
        raise ValueError("Reabra o DSN com a placa KiCad e suas regras ao lado antes de exportar uma cópia nativa")
    actual = {str(source): _hash(source)}
    if actual[str(source)] != expected:
        raise ValueError("A placa KiCad mudou desde a importação do DSN; reabra e roteie a revisão atual")
    for suffix in (".kicad_pro", ".kicad_dru"):
        path = source.with_suffix(suffix)
        actual[str(path)] = _hash(path) if path.is_file() else None
        if actual[str(path)] != related[suffix]:
            raise ValueError(f"As regras {suffix} mudaram desde a importação do DSN; reabra o projeto")
    return actual


def _hash(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _cancelled(cancel):
    if cancel is not None and (cancel() if callable(cancel) else cancel.is_set()):
        raise NativeExportCancelled("Exportação nativa cancelada; a placa original foi preservada")


def _run(args, timeout, cancel):
    _cancelled(cancel)
    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    process = subprocess.Popen([str(arg) for arg in args], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                               text=True, encoding="utf-8", errors="replace", creationflags=flags)
    started = time.monotonic()
    try:
        while True:
            _cancelled(cancel)
            try:
                stdout, stderr = process.communicate(timeout=.2)
                return process.returncode, stdout, stderr
            except subprocess.TimeoutExpired:
                if time.monotonic() - started >= timeout:
                    raise ValueError(f"KiCad excedeu o tempo máximo de {timeout:g} segundos")
    finally:
        if process.poll() is None:
            process.kill()
            process.communicate()


def _tools(overrides):
    options = dict(overrides or {})
    if set(options) - {"python", "cli", "timeout"}:
        raise ValueError("Opções desconhecidas para as ferramentas KiCad")
    cli = options.get("cli") or shutil.which("kicad-cli")
    if not cli and os.name == "nt":
        installations = sorted((Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "KiCad").glob("*/bin/kicad-cli.exe"),
                               key=lambda path: tuple(int(part) for part in re.findall(r"\d+", path.parent.parent.name)), reverse=True)
        cli = str(installations[0]) if installations else None
    if not cli or not Path(cli).is_file():
        raise ValueError("Instale o KiCad com kicad-cli para exportar uma cópia nativa")
    python = options.get("python")
    if not python:
        sibling = Path(cli).with_name("python.exe" if os.name == "nt" else "python3")
        python = str(sibling) if sibling.is_file() else shutil.which("python3")
    if not python or not Path(python).is_file():
        raise ValueError("Python do KiCad com pcbnew não foi encontrado")
    timeout = options.get("timeout", 180.0)
    if type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("O tempo máximo das ferramentas KiCad deve ser positivo e finito")
    return dict(cli=str(cli), python=str(python), timeout=float(timeout))


def _regions(board, regions):
    if not isinstance(regions, (list, tuple)):
        raise ValueError("As regiões nativas devem ser uma lista")
    output = []
    for row in regions:
        if not isinstance(row, dict) or set(row) - {"layer", "net", "outline", "holes", "priority", "connection"}:
            raise ValueError("Região nativa inválida ou com campos desconhecidos")
        if row.get("layer") not in board.layers + board.unrouted:
            raise ValueError(f"Camada desconhecida na região: {row.get('layer')}")
        if row.get("net") not in board.net_names.values():
            raise ValueError(f"Rede desconhecida na região: {row.get('net')}")
        matches = [net for net, name in board.net_names.items() if name == row["net"]]
        if len(matches) != 1:
            raise ValueError(f"Rede ambígua na região: {row['net']}")
        policy = board.layer_constraints.get((board.layers + board.unrouted).index(row["layer"]))
        if policy and (matches[0] in policy.forbidden_nets or (policy.allowed_nets and matches[0] not in policy.allowed_nets)):
            raise ValueError(f"A política da camada {row['layer']} não permite a rede {row['net']}")
        priority = row.get("priority", 0)
        if type(priority) is not int or not 0 <= priority <= 2147483647:
            raise ValueError("Prioridade da região deve ser um inteiro não negativo")
        connection = row.get("connection", "thermal")
        if connection not in ("thermal", "solid"):
            raise ValueError("Conexão da região deve ser thermal ou solid")
        def ring(points):
            if not isinstance(points, (list, tuple)) or len(points) < 3:
                raise ValueError("O contorno da região precisa de pelo menos três pontos")
            result = []
            for pair in points:
                if not isinstance(pair, (list, tuple)) or len(pair) != 2 or any(
                        type(value) not in (int, float) or not math.isfinite(value) for value in pair):
                    raise ValueError("Coordenadas inválidas na região nativa")
                result.append([float(pair[0]), float(pair[1])])
            if result[0] == result[-1]:
                result.pop()
            return result
        outline = ring(row.get("outline"))
        holes = row.get("holes", [])
        if not isinstance(holes, (list, tuple)):
            raise ValueError("Os recortes da região devem ser uma lista de contornos")
        holes = [ring(points) for points in holes]
        shape = Polygon(outline, holes)
        if not shape.is_valid or shape.is_empty or shape.area <= 0:
            raise ValueError("A região nativa possui contorno cruzado, degenerado ou recorte inválido")
        if not board.outline.buffer(1e-6).covers(shape):
            raise ValueError("A região nativa ultrapassa o contorno da placa")
        output.append(dict(layer=row["layer"], net=row["net"], outline=outline, holes=holes,
                           priority=priority, connection=connection))
    return output


def _expected(design):
    return dict(pads=[dict(name=pad.name, pad_id=pad.pad_id, net=design.net_names.get(pad.net_id, ""), position=list(pad.centre))
                      for pad in design.board.pads if not pad.is_via],
                components=[dict(ref=component.reference, position=[component.x, component.y], rotation=component.rotation)
                            for component in design.board.components])


def _check_dsn_pair(design, fresh_path):
    """A fresh native DSN proves parity even when the old DSN was already stale."""
    from weaveengine.io.dsn import read_dsn
    current = read_dsn(str(fresh_path), layers=list(design.board.layers))
    before, after = design.board, current.board
    if set(before.layers + before.unrouted) != set(after.layers + after.unrouted):
        raise ValueError("As camadas físicas do DSN diferem da placa KiCad atual")
    def same_shape(first, second):
        return first.buffer(.002).covers(second) and second.buffer(.002).covers(first)
    if not same_shape(before.outline, after.outline):
        raise ValueError("O contorno da placa mudou desde a exportação do DSN")
    def groups(project):
        board = project.board
        layers = board.layers + board.unrouted
        grouped = {}
        for pad in board.pads:
            if not pad.is_via:
                key = (pad.name, project.net_names.get(pad.net_id, ""), tuple(sorted(name for i, name in enumerate(layers) if pad.on(i))))
                grouped.setdefault(key, []).append(pad.shape)
        return grouped
    expected, actual = groups(design), groups(current)
    if set(expected) != set(actual):
        raise ValueError("Pads, redes ou camadas dos pads diferem entre o DSN e a placa KiCad atual")
    for key, shapes in expected.items():
        choices = list(actual[key])
        if len(choices) != len(shapes):
            raise ValueError(f"Quantidade de pads mudou desde o DSN: {key[0]}")
        for shape in shapes:
            match = next((i for i, candidate in enumerate(choices) if same_shape(shape, candidate)), None)
            if match is None:
                raise ValueError(f"Geometria do pad difere da placa KiCad atual: {key[0]}")
            choices.pop(match)
    components = {component.reference: component for component in current.board.components}
    if set(components) != {component.reference for component in before.components}:
        raise ValueError("Os componentes do DSN diferem da placa KiCad atual")
    for component in before.components:
        other = components[component.reference]
        angle = (component.rotation - other.rotation + 180) % 360 - 180
        if component.side != other.side or abs(angle) > .001 or math.dist((component.x, component.y), (other.x, other.y)) > .002:
            raise ValueError(f"Posição, rotação ou lado do componente difere do DSN: {component.reference}")
    return dict(pads=sum(map(len, expected.values())), components=len(components), tolerance_mm=.002, fresh_dsn_sha256=_hash(fresh_path))


def _fixed_ids(source, design):
    """Match DSN fixed copper to native UUIDs, even if native locked is false."""
    from weaveengine.io.dsn import parse_sexpr, _child, _children, _shape
    root = parse_sexpr(source.read_text(encoding="utf-8"))
    layer_rows = [row for row in (_child(root, "layers") or [])[1:] if isinstance(row, list)]
    aliases = {row[1]: row[3] if len(row) > 3 else row[1] for row in layer_rows if len(row) >= 3 and str(row[1]).endswith(".Cu")}
    physical = sorted(aliases, key=lambda name: (0, 0) if name == "F.Cu" else
                      ((2, 0) if name == "B.Cu" else (1, int(re.search(r"\d+", name).group()))))
    net_names = {row[1]: row[2] for row in _children(root, "net") if len(row) >= 3}
    native = []
    for item in root[1:]:
        if not isinstance(item, list) or not item or item[0] not in ("segment", "via", "arc"):
            continue
        uuid, net = _child(item, "uuid"), _child(item, "net")
        if not uuid or not net:
            continue
        name = net_names.get(net[1], net[1])
        if item[0] == "via":
            at, size, layers = _child(item, "at"), _child(item, "size"), _child(item, "layers")
            if not at or not size or not layers or any(layer not in physical for layer in layers[1:]):
                continue
            begin, end = sorted([physical.index(layers[1]), physical.index(layers[-1])])
            on = {aliases[layer] for layer in physical[begin:end + 1]}
            shape = _shape(["circle", "", size[1], at[1], str(-float(at[2]))], 1)[0]
        elif item[0] == "segment":
            start, end, width, layer = (_child(item, key) for key in ("start", "end", "width", "layer"))
            if not all((start, end, width, layer)):
                continue
            on = {aliases.get(layer[1], layer[1])}
            shape = _shape(["path", "", width[1], start[1], str(-float(start[2])), end[1], str(-float(end[2]))], 1)[0]
        else:
            continue  # An unsupported fixed arc must fail the geometry correspondence check below.
        native.append(dict(uuid=uuid[1], net=name, layers=on, shape=shape, via=item[0] == "via"))
    protected = set()
    layers = design.board.layers + design.board.unrouted
    for obstacle in design.board.obstacles:
        if obstacle.net_id < 0 or obstacle.copper:
            continue
        for index, layer in enumerate(layers):
            if not obstacle.on(index):
                continue
            matches = [item for item in native if item["net"] == design.net_names.get(obstacle.net_id)
                       and layer in item["layers"] and item["via"] == obstacle.via
                       and obstacle.shape.buffer(.002).covers(item["shape"])]
            if not matches or not unary_union([item["shape"] for item in matches]).buffer(.002).covers(obstacle.shape):
                raise ValueError(f"Cobre fixo do DSN não corresponde à placa KiCad: rede {design.net_names.get(obstacle.net_id)}, camada {layer}")
            protected.update(item["uuid"] for item in matches)
    return sorted(protected)


def _policies(board):
    names = board.layers + board.unrouted
    return [dict(layer=names[layer], allowed=None if constraint.allowed_nets is None else
                 [board.net_names[net] for net in sorted(constraint.allowed_nets)],
                 forbidden=[board.net_names[net] for net in sorted(constraint.forbidden_nets)])
            for layer, constraint in sorted(board.layer_constraints.items())]


def _final_fill_check(board_path, design, settings, verified):
    """Measure the saved, freshly refilled copper; configured minima are not evidence."""
    if settings.fabrication_profile != "jlcpcb":
        return dict(violations=[], coverage_issues=[], scope="Perfil original; limites JLCPCB não aplicados")
    import shapely
    from weaveengine.io.kicad import read_kicad
    from weaveengine.fabrication import limits
    native = read_kicad(str(board_path.with_suffix(".dsn")))
    if native is None:
        return dict(violations=[], coverage_issues=["Não foi possível ler o cobre preenchido final"])
    issues = list(native.fill_status.get("issues", []))
    if native.fill_status.get("skipped_polygons") or native.fill_status.get("unfilled_zones"):
        issues.append("Parte dos planos finais não possui preenchimento interpretado")
    threshold = limits(settings, len(design.board.layers + design.board.unrouted)).mask_to_track
    by_layer = {}
    for net, canonical, shape in native.fills:
        layer = native.layer_names.get(canonical, canonical)
        by_layer.setdefault(layer, []).append((net, shape))
    trees = {layer: shapely.STRtree([shape for _, shape in values]) for layer, values in by_layer.items()}
    openings = [(row["pad"], row["net"], row["layer"], Polygon(row["outline"], row["holes"])) for row in verified["mask_apertures"]]
    pad_names = {pad.name for pad in design.board.pads}
    layers = design.board.layers + design.board.unrouted
    openings += [(name, "", layers[layer], shape) for shape, layer, name in design.board.mask_openings if name not in pad_names]
    smallest, violations = math.inf, []
    for pad, net, layer, aperture in openings:
        tree = trees.get(layer)
        if tree is None:
            continue
        for index in tree.query(aperture.buffer(threshold + .002)):
            other, copper = by_layer[layer][index]
            if net and net == other:
                continue
            distance = aperture.distance(copper)
            smallest = min(smallest, distance)
            if distance < threshold - 1e-6:
                violations.append(dict(type="mask_to_foreign_fill", pad=pad, zone_net=other, layer=layer,
                                       measured_mm=distance, required_mm=threshold))
    return dict(violations=violations, coverage_issues=issues, fill_islands=len(native.fills),
                mask_to_foreign_fill_min_mm=smallest if math.isfinite(smallest) else None,
                mask_to_foreign_fill_required_mm=threshold, checked_mask_apertures=len(openings),
                measurement="Polígonos de cobre salvos após refill e aberturas nativas de máscara; erro de aproximação até 0,001 mm para fora")


def _worker(stage, tools, payload, cancel):
    request, response = stage / "worker-request.json", stage / "worker-response.json"
    write_json(request, payload)
    script = Path(__file__).with_name("kicad_worker.py")
    if not script.is_file() and getattr(sys, "frozen", False):
        script = Path(sys._MEIPASS) / "weaveengine" / "io" / "kicad_worker.py"
    code, stdout, stderr = _run([tools["python"], script, request, response], tools["timeout"], cancel)
    with (stage / "kicad-worker.log").open("a", encoding="utf-8") as log:
        log.write(stdout + stderr)
    if not response.is_file():
        raise ValueError("O Python do KiCad não respondeu: " + (stderr or stdout)[-1000:])
    data = json.loads(response.read_text(encoding="utf-8"))
    if code or not data.get("ok"):
        raise ValueError(data.get("error", "A importação nativa falhou") + "\n" + data.get("trace", ""))
    return data


def _project_rules(path, rules, settings):
    if settings.fabrication_profile != "jlcpcb":
        return []
    data = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {"meta": {"filename": path.name, "version": 1}}
    net_settings = data.setdefault("net_settings", {})
    net_settings.setdefault("meta", {"version": 4})
    classes = net_settings.setdefault("classes", [])
    defaults = [row for row in classes if row.get("name") == "Default"]
    if len(defaults) > 1:
        raise ValueError("O projeto KiCad possui classes Default duplicadas")
    if not defaults:
        defaults = [{"name": "Default"}]
        classes.append(defaults[0])
    changes = []
    for name, value in {"track_width": rules.trace_width, "clearance": rules.clearance,
                        "via_diameter": rules.via_diameter, "via_drill": rules.via_drill}.items():
        previous = defaults[0].get(name)
        defaults[0][name] = value
        if previous != value:
            changes.append(dict(rule=name, before=previous, after=value))
    minimums = data.setdefault("board", {}).setdefault("design_settings", {}).setdefault("rules", {})
    for name, value in {"min_copper_edge_clearance": rules.outline_inset - rules.base_width / 2,
                        "min_clearance": rules.clearance, "min_track_width": max(rules.min_width, rules.base_width),
                        "min_via_diameter": rules.via_diameter, "min_through_hole_diameter": rules.via_drill,
                        "min_via_annular_width": (rules.via_diameter - rules.via_drill) / 2,
                        "min_hole_clearance": rules.electrical_hole_clearance,
                        "min_hole_to_hole": .30 if settings.require_good_dfm else .20,
                        "solder_mask_to_copper_clearance": .09}.items():
        previous = minimums.get(name, 0)
        if type(previous) not in (int, float) or not math.isfinite(previous) or previous < 0:
            raise ValueError(f"Regra global inválida no projeto KiCad: {name}")
        minimums[name] = max(previous, value)
        if minimums[name] != previous:
            changes.append(dict(rule=name, before=previous, after=minimums[name]))
    design_settings = data["board"]["design_settings"]
    severities = design_settings.setdefault("rule_severities", {})
    for name in ESSENTIAL_CHECKS + ("hole_to_hole", "holes_co_located", "solder_mask_bridge", "starved_thermal", "net_conflict", "padstack"):
        previous = severities.get(name)
        severities[name] = "error"
        if previous != "error":
            changes.append(dict(rule="severity." + name, before=previous, after="error"))
    if design_settings.get("drc_exclusions"):
        changes.append(dict(rule="drc_exclusions", before=design_settings["drc_exclusions"], after=[]))
        design_settings["drc_exclusions"] = []
    write_json(path, data)
    return changes


def export_native(design, result, source_pcb, destination_dir, settings, want, regions=(), tools=None, *, cancel=None, on_event=None,
                  deadline=None, prove_connectivity=False):
    """Create a new native project copy; DRC findings publish for review, tool failures do not."""
    cancel = budget_cancel(cancel, deadline)
    _cancelled(cancel)
    settings.validate()
    source, destination = Path(source_pcb).resolve(), Path(destination_dir).resolve()
    if not source.is_file() or source.suffix.lower() != ".kicad_pcb":
        raise ValueError("Selecione a placa KiCad original correspondente ao DSN")
    if destination.exists():
        raise ValueError("Escolha uma pasta nova para preservar o projeto original e as exportações anteriores")
    if not destination.parent.is_dir():
        raise ValueError("A pasta pai do destino não existe")
    source_hashes = _source_revision(source, design.board.native_fill_status)
    selected_tools = _tools(tools)
    native_regions = _regions(result.board, regions)
    protected_ids = _fixed_ids(source, design)
    policies = _policies(result.board)
    originals = [source] + [source.with_suffix(suffix) for suffix in (".kicad_pro", ".kicad_dru") if source.with_suffix(suffix).is_file()]
    _cancelled(cancel)
    stage = Path(tempfile.mkdtemp(prefix=".weaveengine-native-", dir=destination.parent))
    def event(name, text):
        if on_event:
            on_event(dict(stage=name, text=text))
    try:
        event("preflight", "Validando a sessão e preparando uma cópia do projeto")
        for path in originals:
            shutil.copy2(path, stage / path.name)
        board_path = stage / source.name
        project_path = board_path.with_suffix(".kicad_pro")
        changes = _project_rules(project_path, result.board.rules, settings)
        fresh_dsn = board_path.with_suffix(".dsn")
        _worker(stage, selected_tools, dict(action="preflight", board=str(board_path), dsn=str(fresh_dsn)), cancel)
        parity = _check_dsn_pair(design, fresh_dsn)
        _cancelled(cancel)
        reference_dsn = stage / "reference-before-import.dsn"
        fresh_dsn.rename(reference_dsn)
        ses_path = board_path.with_suffix(".ses")
        measured, dfm = export_checked(design, result, str(ses_path), settings, want)
        _cancelled(cancel)
        rules = result.board.rules
        pad_rules = {}
        if settings.fabrication_profile == "jlcpcb":
            for pad in result.board.pads:
                if not pad.is_via:
                    name = re.sub(r"@\d+$", "", pad.name)
                    pad_rules[name] = max(pad_rules.get(name, 0), rules.apart(pad.clearance) + (.002 if pad.mask_layers else 0))
        event("import", "Conferindo pads e importando trilhas, vias e regiões na cópia KiCad")
        imported = _worker(stage, selected_tools, dict(action="import", board=str(board_path), ses=str(ses_path),
                           expected=_expected(design), regions=native_regions, protected_ids=protected_ids, pad_clearances=pad_rules,
                           rules=dict(clearance=rules.clearance, trace_width=rules.trace_width,
                                      minimum_fill_width=max(rules.min_width, rules.trace_width))), cancel)
        event("drc", "Preenchendo planos e executando o DRC nativo")
        drc_path = stage / "drc.json"
        code, stdout, stderr = _run([selected_tools["cli"], "pcb", "drc", "--refill-zones", "--save-board", "--format", "json",
                                    "--severity-all", "--exit-code-violations", "--output", drc_path, board_path], selected_tools["timeout"], cancel)
        (stage / "kicad-drc.log").write_text(stdout + stderr, encoding="utf-8")
        if code not in (0, 5) or not drc_path.is_file():
            raise ValueError(f"Falha no DRC do KiCad (código {code}): " + (stderr or stdout)[-1000:])
        drc = json.loads(drc_path.read_text(encoding="utf-8"))
        if not isinstance(drc.get("violations"), list) or not isinstance(drc.get("unconnected_items"), list):
            raise ValueError("Formato de relatório DRC não reconhecido; resultado não publicado")
        verified = _worker(stage, selected_tools, dict(action="verify", board=str(board_path), snapshot=imported["snapshot"], policies=policies,
                           proof_expected=_expected(design) if prove_connectivity else None), cancel)
        errors = [item for item in drc["violations"] if item.get("severity") == "error"]
        warnings = [item for item in drc["violations"] if item.get("severity") != "error"]
        unconnected = drc["unconnected_items"]
        filled = {zone["uuid"] for zone in verified["zones"] if zone["filled"] and zone["filled_layers"]}
        empty_zones = [uuid for uuid in imported["added_zones"] if uuid not in filled]
        fill_checks = _final_fill_check(board_path, design, settings, verified)
        _cancelled(cancel)
        coverage = []
        if project_path.is_file():
            effective = json.loads(project_path.read_text(encoding="utf-8")).get("board", {}).get("design_settings", {})
            coverage = [name for name in ESSENTIAL_CHECKS if effective.get("rule_severities", {}).get(name, "error") != "error"]
            if effective.get("drc_exclusions"):
                coverage.append("drc_exclusions")
        complete = not errors and not unconnected and not empty_zones and not coverage and not verified["policy_violations"] \
                   and not fill_checks["violations"] and not fill_checks["coverage_issues"]
        report = dict(accepted=complete, complete=complete, board=str(destination / source.name),
                      project=str(destination / project_path.name) if project_path.is_file() else None,
                      drc_report=str(destination / drc_path.name), ses=str(destination / ses_path.name),
                      report=str(destination / "native-report.json"), source_sha256=source_hashes,
                      reference_dsn=str(destination / reference_dsn.name),
                      board_sha256=_hash(board_path), ses_sha256=_hash(ses_path), drc_sha256=_hash(drc_path),
                      kicad_version=verified["version"], validation=dict(errors=errors, warnings=warnings,
                      unconnected=unconnected, empty_new_zones=empty_zones, checks_not_enforced=coverage,
                      layer_policy_violations=verified["policy_violations"], manufacturing_violations=fill_checks["violations"],
                      coverage_issues=fill_checks["coverage_issues"]), zones=verified["zones"],
                      regions=native_regions, pad_geometry_preserved=True, fixed_copper_preserved=True,
                      source_dsn_parity=parity,
                      project_default_changes=changes, dfm=dfm,
                      pad_rule_changes=imported["pad_rule_changes"], final_fill_checks=fill_checks,
                      dfm_scope="Classificação parcial do SES antes dos planos; a cópia final tem DRC nativo separado.",
                      layer_policies=settings.layer_policies,
                      effective_layer_policies=policies,
                      mask_color=settings.solder_mask_color, mask_color_applied_to_stackup=False,
                      pending=["Classificação DFM parcial; confirmar os arquivos finais e o processo de fabricação.",
                               "Confirmar a cor da máscara no stackup e no pedido de fabricação."],
                      drc_source="https://docs.kicad.org/10.0/en/cli/cli.html#pcb-drc")
        if prove_connectivity:
            report["native_connectivity"] = verified["native_connectivity"]
        _cancelled(cancel)
        if _source_revision(source, design.board.native_fill_status) != source_hashes:
            raise ValueError("O projeto original mudou durante a exportação; repita com a revisão atual")
        write_json(stage / "native-report.json", report)
        _cancelled(cancel)
        os.rename(stage, destination)
        event("complete", "Cópia KiCad validada" if complete else "Cópia KiCad salva para revisão das pendências")
        return report
    finally:
        if stage.exists():
            if not stage.resolve().is_relative_to(destination.parent) or not stage.name.startswith(".weaveengine-native-"):
                raise ValueError("Destino temporário inesperado; limpeza interrompida")
            shutil.rmtree(stage)
