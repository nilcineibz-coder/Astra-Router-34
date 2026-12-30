"""Read-only EasyEDA Pro project inspection, using the active branch's history."""
import base64
import gzip
import hashlib
import json
import math
import re
import sqlite3
from collections import defaultdict
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path
from zipfile import ZipFile, is_zipfile

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

MIL = 0.0254
NATIVE_SUFFIXES = (".eprj2", ".epro2")
KEEP = {"PCB": {"COMPONENT", "PAD_NET", "ATTR", "PAD", "LAYER", "POLY", "META"},
        "FOOTPRINT": {"PAD", "META"}}


@dataclass
class Terminal:
    key: str
    owner: str
    number: str
    net: str
    layer: str
    x: float
    y: float
    angle: float
    mirrored: bool
    shape: dict


@dataclass
class Inspection:
    title: str
    pads: list = field(default_factory=list)
    parts: dict = field(default_factory=dict)
    outlines: list = field(default_factory=list)
    issues: list = field(default_factory=list)
    uid: str = ""
    locked: set = field(default_factory=set)


def _history(db, branch, head):
    if not re.fullmatch(r"[0-9a-fA-F]+", branch):
        raise ValueError("Incompatible branch ID.")
    rows = dict((uid, (parent, key)) for uid, parent, key in db.execute(
        f'SELECT uuid,parent,key FROM "project_history_{branch}"'))
    chain, seen = [], set()
    while head:
        if head in seen or head not in rows:
            raise ValueError("The revision history is incomplete or circular.")
        seen.add(head)
        chain.append(head)
        head = rows[head][0]
    for revision in reversed(chain):
        chunks = db.execute("SELECT uuid,dataStr FROM history_data WHERE history_uuid=? ORDER BY id", (revision,))
        found = False
        for uid, data in chunks:
            found = True
            nonce = bytes.fromhex(uid.split("-")[0])
            raw = AESGCM(bytes.fromhex(rows[revision][1])).decrypt(nonce, base64.b64decode(data, validate=True), None)
            yield gzip.decompress(raw).decode("utf-8")
        if not found:
            raise ValueError("Data is missing for a project revision.")


def portable_member(archive):
    members = [name for name in archive.namelist() if Path(name).suffix.lower() == ".epru"]
    if len(members) != 1:
        raise ValueError("The portable archive must contain an .epru document.")
    return members[0]


def portable_records(archive):
    return archive.read(portable_member(archive)).decode("utf-8-sig")


def _documents(blocks, routing):
    from weaveengine.io.easyeda_routing import ROUTE_TAGS
    docs = defaultdict(dict)
    heads = {}
    doc = kind = version = None
    for block in blocks:
        for line in block.splitlines():
            if not line.strip():
                continue
            header, payload = line.split("||", 1)
            h = json.loads(header)
            tag = h["type"]
            if tag == "EDIT_HEAD":
                doc = kind = version = None
            if tag == "DOCHEAD":
                v = json.loads(payload.removesuffix("|"))
                doc, kind, version = v["uuid"], v["docType"], v.get("editVersion")
                heads[doc] = kind
            elif tag in KEEP.get(kind, ()) or (routing and tag in ROUTE_TAGS.get(kind, ())):
                obj = docs[doc]
                key = tag, h["id"]
                payload = payload.removesuffix("|")
                v = json.loads(payload) if payload else None
                if v is None:
                    obj.pop(key, None)
                elif routing or tag != "POLY" or v.get("polyType") == "BOARD_OUTLINE":
                    if tag == "POURED" and "pourFill" in v:
                        v["_edit_version"] = version
                    obj[key] = {**obj.get(key, {}), **v}
    return docs, heads


def read_project(path, *, routing_board=None, expected_revision=None, redo=False, easyeda_planos="redes"):
    if Path(path).suffix.lower() == ".epro2" and is_zipfile(path):
        with ZipFile(path) as archive:
            block = portable_records(archive)
        head = hashlib.sha256(block.encode("utf-8")).hexdigest()
        docs, heads = _documents([block], routing_board)
        boards = {uid: {"title": docs[uid].get(("META", "META"), {}).get("title", uid)}
                  for uid, kind in heads.items() if kind == "PCB"}
    else:
        with closing(sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)) as db:
            db.execute("BEGIN")
            row = db.execute("SELECT p.branch_uuid,b.history_uuid,s.structure FROM projects p "
                             "JOIN branches b ON b.uuid=p.branch_uuid AND b.project_uuid=p.uuid "
                             "JOIN project_structures s ON s.branch_uuid=b.uuid AND s.project_uuid=p.uuid "
                             "ORDER BY s.ticket DESC LIMIT 1").fetchone()
            if not row or not row[1]:
                raise ValueError("No readable active revision in this project.")
            branch, head, structure = row
            boards = json.loads(structure).get("pcbs", {})
            docs, _ = _documents(_history(db, branch, head), routing_board)
    if not boards:
        raise ValueError("No board in the active revision.")
    if expected_revision is not None and expected_revision != head:
        raise ValueError("The active revision has changed. Reopen the project before routing.")
    if routing_board:
        if routing_board not in boards or routing_board not in docs:
            raise ValueError("The selected revision does not contain this board.")
        from weaveengine.io.easyeda_routing import make_design
        return make_design(boards[routing_board]["title"], docs[routing_board], docs, redo=redo, easyeda_planos=easyeda_planos)
    output = []
    for uid, meta in boards.items():
        if uid not in docs:
            raise ValueError(f"Missing board document: {meta['title']}")
        inspection = _inspect(meta["title"], docs[uid], docs)
        inspection.uid = uid
        output.append(inspection)
    return head, output


def _inspect(title, objects, docs):
    result = Inspection(title)
    attrs, nets, layers = defaultdict(dict), {}, {}
    outer = {}
    for (tag, key), v in objects.items():
        if tag == "ATTR":
            attrs[v["parentId"]][v["key"]] = v["value"]
        elif tag == "PAD_NET":
            _, part, number, pad = json.loads(key)
            nets[part, str(number), pad] = v.get("padNet", "")
        elif tag == "LAYER":
            lid = json.loads(key)[1]
            layers[lid] = v.get("layerName", str(lid))
            if v.get("layerType") in ("TOP", "BOTTOM"):
                outer[v["layerType"]] = lid
        elif tag == "POLY":
            result.outlines.append(v["path"])

    top, bottom = outer.get("TOP", 1), outer.get("BOTTOM", 2)
    def add(key, v, owner="", x=0, y=0, angle=0, back=False):
        px, py = v["centerX"], v["centerY"]
        if back:
            py = -py
        rad = math.radians(angle)
        wx = x + px * math.cos(rad) - py * math.sin(rad)
        wy = y + px * math.sin(rad) + py * math.cos(rad)
        number = str(v.get("num", ""))
        net = nets.get((owner, number, key), v.get("netName", ""))
        layer = v["layerId"]
        if back and layer in (top, bottom):
            layer = bottom if layer == top else top
        result.pads.append(Terminal(key, owner, number, net, "Multilayer" if layer == 12 else layers.get(layer, str(layer)),
                                    wx*MIL, wy*MIL, angle + (-1 if back else 1)*v.get("padAngle", 0),
                                    back, v["defaultPad"]))

    for (tag, key), v in objects.items():
        if tag == "PAD":
            add(key, v)
        elif tag == "COMPONENT":
            if v.get("locked"):
                result.locked.add(key)
            a = {**v.get("attrs", {}), **attrs[key]}
            footprint = docs.get(a.get("Footprint"))
            result.parts[key] = (a.get("Designator") or key, v["layerId"], v["angle"])
            if footprint is None:
                result.issues.append(f"{result.parts[key][0]}: missing footprint")
                continue
            for (ft, pid), pad in footprint.items():
                if ft == "PAD":
                    add(pid, pad, key, v["x"], v["y"], v["angle"], v["layerId"] == bottom)
    represented = {(p.owner,p.number,p.key) for p in result.pads}
    missing = sum(bool(net) and k not in represented for k, net in nets.items())
    if missing:
        result.issues.append(f"{missing} electrical connections without a matching pad")
    return result
