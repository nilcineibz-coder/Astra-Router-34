"""Atomic JSON edits on a private ManualEditor. Publication belongs to the host."""
from math import ceil, isfinite

from shapely.geometry import Point

from weaveengine import manual_session30
from weaveengine.execution import connection_counts
from weaveengine.manual30 import ManualEditor
from weaveengine.realize.local_check import LocalCheck


MAX_ACTIONS = 40
_MAX_GRID_CELLS = 1_000_000
_FIELDS = {
    # Required fields (apart from op), optional fields.
    "draw": ({"net", "layer", "start", "end"}, {"alternate", "free"}),
    "via": ({"net", "layer", "to_layer", "point"}, {"start", "alternate", "free"}),
    "move": ({"wire", "segment", "target"}, {"limit"}),
    "lock": ({"wire", "locked"}, set()),
    "delete": ({"wire", "segment"}, set()),
    "delete_via": ({"pad_id"}, set()),
}


def _point(value, outline, field):
    if type(value) is not list or len(value) != 2:
        raise ValueError(f"{field} exige [x, y] em mm.")
    try:
        xy = tuple(float(n) for n in value if type(n) in (int, float))
    except OverflowError:
        xy = ()
    if len(xy) != 2 or not all(isfinite(n) for n in xy):
        raise ValueError(f"{field} exige duas coordenadas finitas.")
    x, y = xy
    left, bottom, right, top = outline.bounds
    if not (left <= x <= right and bottom <= y <= top and outline.covers(Point(xy))):
        raise ValueError(f"{field} fora do contorno da placa.")
    return xy


def _parse(action, board):
    if type(action) is not dict or type(action.get("op")) is not str or action["op"] not in _FIELDS:
        raise ValueError("Operação 'op' ausente ou desconhecida.")
    op = action["op"]
    required, optional = _FIELDS[op]
    if missing := required - action.keys():
        raise ValueError("Campos ausentes em " + op + " — " + ", ".join(sorted(missing)))
    if any(k != "op" and k not in required and k not in optional for k in action):
        raise ValueError(f"Campos desconhecidos em {op}.")
    args = {}
    for key, value in action.items():
        if key == "op":
            continue
        if key in ("start", "end", "point", "target"):
            value = _point(value, board.outline, key)
        elif key in ("locked", "free", "alternate"):
            if type(value) is not bool:
                raise ValueError(f"{key} deve ser true ou false.")
        elif type(value) is not int or not 0 <= value < 2**63:
            raise ValueError(f"{key} exige um inteiro não negativo de 64 bits.")
        elif key == "limit" and not 1 <= value <= 5:
            raise ValueError("limit deve estar entre 1 e 5.")
        elif key in ("layer", "to_layer") and value >= len(board.layers):
            raise ValueError(f"{key} fora das camadas roteáveis.")
        args[key] = value
    return op, args


def _cells(path):
    # LocalCheck.put indexes the full bounding rectangle, even for a diagonal.
    # Bound cumulative work on very large panels before installing any preview.
    x, y = zip(*path)
    return (ceil((max(x) - min(x)) / LocalCheck.cell) + 2) * (
        ceil((max(y) - min(y)) / LocalCheck.cell) + 2)


def _movement(wire, old, new):
    # Rust inserts shoulders into one segment of each affected wire. Keep
    # the response bounded even if the unchanged trace has thousands of bends.
    first = next((i for i, (a, b) in enumerate(zip(old, new)) if tuple(a) != b), None)
    if not first or len(new) <= len(old):
        raise ValueError("Deslocamento sem trecho válido.")
    segment = first - 1
    changed = new[segment:first + len(new) - len(old) + 1]
    return {"wire": wire, "segment": segment, "path": [list(p) for p in changed]}


def _apply(editor, op, args, budget):
    report = {"op": op, **{k: v for k, v in args.items() if k in ("wire", "segment", "pad_id", "locked")}}
    if "wire" in args and args["wire"] not in editor.result.polylines:
        raise ValueError("Trilha inexistente.")
    if op == "lock":
        wire = args["wire"]
        if wire in editor.fixed_wires:
            raise ValueError("Cobre fixo ou protegido pelo fanout.")
        if args["locked"] == (wire in editor.locks):
            return dict(report, changed=False, created_wires=[]), budget
        preview = editor.lock(wire)
        report["changed"] = True
    elif op == "via":
        args["target_layer"] = args.pop("to_layer")
        preview = editor.via(**args)
    elif op == "draw":
        preview = editor.draw(**args)
    elif op == "move":
        preview = editor.move(**args)
    elif op == "delete":
        preview = editor.delete(**args)
    else:  # delete_via
        preview = editor.delete_via(**args)
    if not preview.ok:
        raise ValueError(preview.reason)
    budget -= sum(_cells(p) for p in preview.paths.values())
    if budget < 0:
        raise ValueError("O lote excede o limite da grade espacial.")

    previous = editor.result.polylines
    report["created_wires"] = sorted(int(w) for w in preview.paths if w not in previous)
    if op in ("draw", "via") and preview.paths:
        report["path"] = [list(p) for p in next(iter(preview.paths.values()))]
    if preview.via:
        report["created_via"] = int(preview.via.pad_id)
        report["point"] = list(preview.via.centre)
    if op == "move":
        report.update(limited=preview.limited, reason=preview.reason[:512],
                      movements=[_movement(w, previous[w], p) for w, p in preview.paths.items()])
    if op == "delete":
        report["remaining_wires"] = sorted(map(int, preview.paths))
    if not editor.commit(preview):
        raise ValueError("A proposta expirou.")
    return report, budget


def run_edits(checkpoint, actions):
    """Return (checked checkpoint, JSON report) or reject the entire batch."""
    if type(actions) is not list or not 1 <= len(actions) <= MAX_ACTIONS:
        raise ValueError(f"actions exige uma lista de 1 a {MAX_ACTIONS} operações.")
    _, original, settings, _ = checkpoint
    if (original.native_proof is not None or settings.native_plane_validation or
            original.stats.get("native_validation_required")):
        raise ValueError("A edição local não pode substituir uma prova externa.")
    if (not original.board.native_easyeda or settings.ignore_keepouts or original.violations or
            not original.stats.get("final_drc_ok", True) or not original.stats.get("final_accepted", True)):
        raise ValueError("É necessária uma placa EasyEDA validada com todas as restrições ativas.")
    parsed = []
    for i, action in enumerate(actions):
        try:
            parsed.append(_parse(action, original.board))
        except ValueError as exc:
            raise ValueError(f"actions[{i}] — {exc}") from exc

    editor = ManualEditor(*checkpoint)
    reports = []
    budget = _MAX_GRID_CELLS
    for i, (op, args) in enumerate(parsed):
        try:
            report, budget = _apply(editor, op, args, budget)
        except ValueError as exc:
            raise ValueError(f"actions[{i}] ({op}) — {exc}") from exc
        reports.append(report)

    # Never pass the interactive deletion exemption. Even an overall increase
    # in completed connections cannot compensate for breaking a prior contact.
    prior = manual_session30._partitions(original)
    checked = manual_session30.validate(checkpoint, editor.result, prior=prior)
    routed, total = connection_counts(prior)
    before = {"routed": routed, "missing": total - routed}
    after = {"routed": checked[1].stats["routed"], "missing": len(checked[1].unrouted)}
    return checked, {"actions": reports, "before": before, "after": after,
                     "delta": {k: after[k] - before[k] for k in before}}
