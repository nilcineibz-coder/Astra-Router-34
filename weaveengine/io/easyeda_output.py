"""Append one PCB edit to a verified, separate EasyEDA Pro project snapshot."""
import base64
import gzip
import hashlib
import json
import math
import os
import re
import sqlite3
import tempfile
import time
import uuid
from collections import Counter
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from zipfile import ZipFile, is_zipfile

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from shapely import STRtree
from shapely import affinity

from weaveengine.io.easyeda_project import MIL, NATIVE_SUFFIXES, _documents, _history, portable_member, portable_records, read_project
from weaveengine.io.easyeda_routing import ProjectBoard


def copper_locks(design):
    copper = [o for o in design.board.obstacles if hasattr(o, "native_id")]
    tree = STRtree([o.shape for o in copper])
    locks = {}
    for owner, part in zip(design.native_owners, design.board.components):
        for idx in part.pads:
            pad = design.board.pads[idx]
            for j in tree.query(pad.shape, predicate="intersects"):
                o = copper[j]
                if pad.layers is None or o.layers is None or pad.layers & o.layers:
                    locks[owner] = f"{pad.name} touches {o.native_id}"
                    break
            if owner in locks:
                break
    return locks


def _append(db, source, shifts, additions, *, repour=False):
    branch,head,author = db.execute(
        "SELECT b.uuid,b.history_uuid,b.modifier_uuid FROM projects p "
        "JOIN branches b ON p.branch_uuid=b.uuid AND p.uuid=b.project_uuid").fetchone()
    if head != source.revision:
        raise ValueError("The project revision has changed. Reopen the board.")
    ticket = db.execute("SELECT coalesce(max(ticket),0) FROM project_structures").fetchone()[0]
    records, count = _edit_records(_history(db, branch, head), source, shifts, additions,
                                  repour=repour, ticket=ticket, author=author)
    if not records:
        return head, count
    revision = uuid.uuid4().hex
    key = AESGCM.generate_key(bit_length=128)
    raw = gzip.compress(("\n".join(records)+"\n").encode("utf8"))
    encrypted = AESGCM(key).encrypt(bytes.fromhex(revision),raw,None)
    # _history has already validated the branch identifier.
    db.execute(f'INSERT INTO "project_history_{branch}" (uuid,parent,key) VALUES (?,?,?)',
               (revision,head,key.hex()))
    db.execute("INSERT INTO history_data (uuid,history_uuid,dataStr) VALUES (?,?,?)",
               (revision,revision,base64.b64encode(encrypted).decode("ascii")))
    db.execute("UPDATE branches SET history_uuid=?,updated_at=datetime('now') WHERE uuid=?",(revision,branch))
    return revision, count


def _edit_records(blocks, source, shifts, additions, *, repour, ticket=0, author=""):
    last_id = 0
    components = {}
    pours, caches = set(), {}
    dochead = None
    for block in blocks:
        selected = False
        for line in block.splitlines():
            if not line:
                continue
            header, body = line.split("||",1)
            h = json.loads(header)
            ticket = max(ticket,h.get("ticket",0))
            if h["type"] == "EDIT_HEAD":
                selected = False
            if h["type"] == "DOCHEAD":
                doc = json.loads(body.removesuffix("|"))
                selected = doc["uuid"] == source.uid and doc["docType"] == "PCB"
                if selected:
                    dochead = doc
            if not selected:
                continue
            key = h.get("id","")
            if isinstance(key,str) and re.fullmatch(r"e\d+",key):
                last_id = max(last_id,int(key[1:]))
            if repour and h["type"] == "POUR":
                if body.removesuffix("|"):
                    pours.add(key)
                else:
                    pours.discard(key)
            if repour and h["type"] == "POURED":
                if body.removesuffix("|"):
                    caches[key] = h.get("firstTicket", h["ticket"])
                else:
                    caches.pop(key, None)
            if h["type"] == "COMPONENT" and key in shifts:
                value = body.removesuffix("|")
                if value:
                    old,first = components.get(key,({},h.get("firstTicket",h["ticket"])))
                    components[key] = ({**old,**json.loads(value)},first)
                else:
                    components.pop(key,None)
    if dochead is None or set(components) != set(shifts):
        raise ValueError("Board or component missing from this revision.")
    now = int(time.time()*1000)
    def line(h,v):
        return json.dumps(h,separators=(",",":"))+"||"+json.dumps(v,separators=(",",":"),allow_nan=False)+"|"
    records = []
    for owner,(dx,dy) in shifts.items():
        comp,first = components[owner]
        if comp.get("locked"):
            raise ValueError("Component locked in the project: "+owner)
        ticket += 1
        records.append(line(dict(type="COMPONENT",id=owner,ticket=ticket,firstTicket=first),
                            dict(comp,x=comp["x"]+dx/MIL,y=comp["y"]+dy/MIL)))
    for kind,value in additions:
        last_id += 1
        ticket += 1
        records.append(line(dict(type=kind,id=f"e{last_id}",ticket=ticket),
                            dict(value,partitionId="",groupId=0,locked=False,zIndex=last_id)))
    # Invalidate only derived copper. A native tombstone removes the POURED
    # record on replay while preserving the original POUR and its settings.
    for key, first in caches.items():
        try:
            tag, owner = json.loads(key)
        except (ValueError, TypeError):
            continue
        if tag == "POURED" and owner in pours:
            ticket += 1
            header = dict(type="POURED", id=key, ticket=ticket, firstTicket=first)
            records.append(json.dumps(header, separators=(",", ":")) + "|||")
    if not records:
        return [], len(pours)
    records[:0] = [line(dict(type="EDIT_HEAD"),dict(uuid=author,username="",nickname="",updateTime=now)),
                   line(dict(type="DOCHEAD",ticket=ticket),dict(dochead,version=str(now),updateTime=now))]
    return records, len(pours)


def _write_portable(source, target, shifts, additions, repour):
    with ZipFile(source) as archive:
        member = portable_member(archive)
        block = portable_records(archive)
        if hashlib.sha256(block.encode("utf-8")).hexdigest() != source.revision:
            raise ValueError("The project revision has changed. Reopen the board.")
        records, count = _edit_records([block], source, shifts, additions, repour=repour)
        if records:
            # Portable projects serialize a snapshot, so update the selected
            # document in place within the archive's document stream.
            pending = {}
            for line in records[2:]:
                h = json.loads(line.split("||", 1)[0])
                pending[h["type"], h["id"]] = line
            output, selected = [], False
            for line in block.splitlines():
                if not line.strip():
                    continue
                header, payload = line.split("||", 1)
                h = json.loads(header)
                if h["type"] == "DOCHEAD":
                    if selected:
                        output.extend(line for line in pending.values() if not line.endswith("|||"))
                        pending.clear()
                    doc = json.loads(payload.removesuffix("|"))
                    selected = doc["docType"] == "PCB" and doc["uuid"] == source.uid
                    if selected:
                        header, payload = records[1].split("||", 1)
                        line = header + "||" + payload
                elif selected:
                    line = pending.pop((h["type"], h.get("id")), line)
                if not line.endswith("|||"):
                    output.append(line)
            if selected:
                output.extend(line for line in pending.values() if not line.endswith("|||"))
            block = "\n".join(output) + "\n"
        with ZipFile(target, "w") as output:
            for item in archive.infolist():
                output.writestr(item, block.encode("utf-8") if item.filename == member else archive.read(item))
    return hashlib.sha256(block.encode("utf-8")).hexdigest(), count


def _write_copy(source, target, shifts, additions, verify, *, repour=False, easyeda_planos="redes", verify_native=None):
    path = Path(target)
    suffix = Path(source).suffix.lower()
    if (suffix not in NATIVE_SUFFIXES or path.suffix.lower() != suffix
            or path.exists() or path.resolve() == Path(source).resolve()):
        raise ValueError(f"Choose a new file name ending in {suffix} for the copy.")
    with tempfile.TemporaryDirectory(dir=path.parent) as folder:
        candidate = Path(folder) / ("placa" + suffix)
        if suffix == ".epro2" and is_zipfile(source):
            revision, count = _write_portable(source, candidate, shifts, additions, repour)
        else:
            with closing(sqlite3.connect(Path(source).resolve().as_uri()+"?mode=ro",uri=True)) as src, closing(sqlite3.connect(candidate)) as db:
                src.backup(db)
                db.execute("PRAGMA journal_mode=DELETE")
                with db:
                    revision, count = _append(db, source, shifts, additions, repour=repour)
                if db.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                    raise ValueError("The project copy failed the database check.")
        design = read_project(candidate, routing_board=source.uid, expected_revision=revision,
                              easyeda_planos=easyeda_planos)
        if verify_native is not None:
            verify_native(ProjectBoard.select(str(candidate), source.uid, revision), design)
        verify(design)
        if os.name=="nt":
            os.rename(candidate,path)  # Windows fails if the destination appeared.
        else:
            os.link(candidate,path)
    selected = ProjectBoard.select(str(path), source.uid, revision)
    selected.repour = count
    return selected


def save_placement(source,target,offsets):
    design = read_project(source,routing_board=source.uid,expected_revision=source.revision)
    shifts = {owner:xy for owner,xy in offsets.items() if any(xy)}
    locks = copper_locks(design)
    for owner,xy in shifts.items():
        if owner in locks:
            raise ValueError("Preserved copper: "+locks[owner])
        if len(xy)!=2 or not all(map(math.isfinite,xy)):
            raise ValueError("Invalid displacement.")
    def verify(updated):
        for owner,part,new in zip(design.native_owners,design.board.components,updated.board.components,strict=True):
            dx,dy = shifts.get(owner,(0,0))
            if part.reference!=new.reference or math.dist((part.x+dx,part.y+dy),(new.x,new.y))>1e-7:
                raise ValueError("Could not verify the position of "+part.reference)
            for old_idx,new_idx in zip(part.pads,new.pads,strict=True):
                p,q = design.board.pads[old_idx],updated.board.pads[new_idx]
                shape = affinity.translate(p.shape,dx,dy)
                if (p.net_id,p.layers)!=(q.net_id,q.layers) or shape.hausdorff_distance(q.shape)>1e-7:
                    raise ValueError("Could not verify pad "+p.name)
        unexpected = shifts.keys() & copper_locks(updated).keys()
        if unexpected:
            raise ValueError("A moved component now touches preserved copper.")
        for owner,part in zip(updated.native_owners,updated.board.components):
            if owner in shifts and any(not updated.board.outline.covers(updated.board.pads[i].shape) for i in part.pads):
                raise ValueError("Pad outside the board: "+part.reference)
    return _write_copy(source,target,shifts,[],verify)


def _project_copper(project):
    """Replay the selected PCB, preserving the native fields lost in polygon conversion."""
    if Path(project).suffix.lower() == ".epro2" and is_zipfile(project):
        with ZipFile(project) as archive:
            block = portable_records(archive)
        revision = hashlib.sha256(block.encode("utf-8")).hexdigest()
        docs, heads = _documents([block], routing=True)
    else:
        with closing(sqlite3.connect(Path(project).resolve().as_uri() + "?mode=ro", uri=True)) as db:
            db.execute("BEGIN")
            branch, revision = db.execute(
                "SELECT b.uuid,b.history_uuid FROM projects p JOIN branches b "
                "ON b.uuid=p.branch_uuid AND b.project_uuid=p.uuid").fetchone()
            docs, heads = _documents(_history(db, branch, revision), routing=True)
    if revision != project.revision or heads.get(project.uid) != "PCB":
        raise ValueError("The board or revision changed during copper verification.")
    return {key: value for key, value in docs[project.uid].items()
            if key[0] in ("LINE", "VIA", "ARC", "FILL")}


def _session_copper(session, design, drill):
    """Read the measured SES once. NORMAL EasyEDA vias require a uniform through stack."""
    from weaveengine.io.check import _session_data, via_sizes
    from weaveengine.io.dsn import UNIT_MM, _child, _children, parse_sexpr

    root = parse_sexpr(Path(session).read_text(encoding="utf-8"))
    routes = _child(root, "routes")
    resolution = _child(routes, "resolution")
    step = UNIT_MM[resolution[1].lower()] / float(resolution[2])
    used = {via[1] for net in _children(_child(routes, "network_out"), "net")
            for via in _children(net, "via")}
    for stack in _children(_child(routes, "library_out"), "padstack"):
        if stack[1] not in used:
            continue
        circles = [shape[1] for shape in _children(stack, "shape")]
        # session_connectivity already checks unknown layers, stack IDs and shape types.
        if ({c[1] for c in circles} != set(design.native_layers)
                or len({float(c[2]) for c in circles}) != 1
                or any(float(offset) != 0 for c in circles for offset in c[3:])):
            raise ValueError("The SES via does not match an EasyEDA uniform through via.")
    wires, vias = _session_data(root)
    return step, wires, list(zip(vias, via_sizes(root, drill), strict=True))


def _verify_copper(source, candidate, updated, step, wires, vias):
    """Compare native records with SES grid units, independently of terminal connectivity."""
    before = _project_copper(source)
    after = _project_copper(candidate)
    for key, value in before.items():
        if after.pop(key, None) != value:
            raise ValueError(f"Original copper changed in the native copy ({key[0]} {key[1]}).")

    expected = Counter()
    for net, layer, width, points in wires:
        for start, end in zip(points, points[1:]):
            ticks = tuple(round(v / step) for v in (*start, *end, width))
            expected[("LINE", net, layer, *ticks)] += 1
    for (net, x, y), (diameter, drill) in vias:
        # The drill is supplied by the padstack or rule, not rounded to a path grid.
        expected["VIA", net, round(x / step), round(y / step), round(diameter / step), drill / MIL] += 1

    ox, oy = updated.native_origin
    layers = {number: name for name, number in updated.native_layers.items()}

    def tick(value, origin=0.0):
        n = round((value - origin) * MIL / step)
        # JSON numbers written by this exporter round-trip exactly. Reject even
        # an off-grid change that would disappear when rounded back to SES.
        if value != origin + n * step / MIL:
            raise ValueError("Copper in the native copy falls outside the SES grid.")
        return n

    for (tag, key), item in after.items():
        if tag == "LINE":
            signature = (tag, item["netName"], layers.get(item["layerId"]),
                         tick(item["startX"], ox), tick(item["startY"], oy),
                         tick(item["endX"], ox), tick(item["endY"], oy), tick(item["width"]))
        elif tag == "VIA" and item.get("viaType") == "NORMAL" and item.get("unusedInnerLayers") == []:
            signature = (tag, item["netName"], tick(item["centerX"], ox), tick(item["centerY"], oy),
                         tick(item["viaDiameter"]), item["holeDiameter"])
        else:
            raise ValueError(f"Unexpected copper in the native copy ({tag} {key}).")
        if not expected[signature]:
            raise ValueError(f"Copper in the native copy differs from the SES ({tag} {key}).")
        expected[signature] -= 1
    if any(expected.values()):
        raise ValueError("The native copy is missing copper from the SES.")


def save_routing(source,target,checkpoint, *, continuation_settings=None):
    from weaveengine.execution import copper_connectivity
    from weaveengine.fabrication import export_checked
    from weaveengine.io.check import session_connectivity
    design,result,settings,want = checkpoint
    if source.redo:
        raise ValueError("Native output requires the imported copper to be preserved.")
    with tempfile.TemporaryDirectory() as folder:
        session = str(Path(folder)/"validacao.ses")
        measured,_ = export_checked(design,result,session,settings,want)
        if not measured.ok:
            raise ValueError("The checkpoint failed copper validation.")
        partitions = session_connectivity(design,result,session)
        step, wires, vias = _session_copper(session, design, result.board.rules.via_drill)
    ox,oy = design.native_origin
    additions = []
    for net,layer,width,pts in wires:
        for (x,y),(u,v) in zip(pts,pts[1:]):
            additions.append(("LINE",dict(netName=net,layerId=design.native_layers[layer],
                width=width/MIL,startX=ox+x/MIL,startY=oy+y/MIL,endX=ox+u/MIL,endY=oy+v/MIL)))
    for (net, x, y), (dia, drill) in vias:
        additions.append(("VIA",dict(netName=net,centerX=ox+x/MIL,centerY=oy+y/MIL,
            viaDiameter=dia/MIL,holeDiameter=drill/MIL,
            viaType="NORMAL",ruleName="",unusedInnerLayers=[],propagationDelay=0,topSolderExpansion=None,bottomSolderExpansion=None)))
    def verify(updated):
        fixed = SimpleNamespace(board=updated.board,vias=[],polylines={})
        if copper_connectivity(fixed)!=partitions:
            raise ValueError("The connections in the native copy differ from the checkpoint.")
    def verify_native(candidate, updated):
        _verify_copper(source, candidate, updated, step, wires, vias)
        prior = result.stats.get("checkpoint_pad_groups")
        if prior is not None:
            from weaveengine.manual_session30 import input_checkpoint, require_saved_contacts, _partitions
            policy = continuation_settings if continuation_settings is not None else settings
            # Never replace an external proof by a local fill estimate.
            if (result.native_proof is not None or policy.native_plane_validation
                    or policy.ignore_keepouts):
                require_saved_contacts(prior, _partitions(result), design.net_names)
            else:
                readback, rebuilt, _, _ = input_checkpoint(candidate, policy)
                require_saved_contacts(prior, _partitions(rebuilt), readback.net_names)
    return _write_copy(source, target, {}, additions, verify, repour=True, verify_native=verify_native,
                       easyeda_planos=settings.easyeda_planos)
