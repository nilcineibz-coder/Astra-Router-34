import base64
import gzip
import hashlib
import json
import sqlite3
import uuid
from contextlib import closing
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from tests.test_easyeda_routing import native_rows
from weaveengine.execution import connection_counts, copper_connectivity
from weaveengine.io.dsn import read_dsn
from weaveengine.io.easyeda_output import copper_locks, save_placement, save_routing
from weaveengine.io.easyeda_routing import ProjectBoard
from weaveengine.session import route_design
from weaveengine.settings import Settings


def partial_project(path, *, with_plane=False):
    rows = native_rows()
    for (tag,key),value in rows.items():
        if tag=="LAYER":
            value["layerName"]=value["layerType"]
    if with_plane:
        # 20.0004 mil rounds below the protected class width at 1000 units/mil.
        rows["RULE", '["RULE","TRACK","power"]']["ruleContext"]["track"]["content"][0]["stroDef"] = 20.0004
        rows["POUR", "a"] = dict(layerId=2, netName="GND", order=1, path=["R", 40, 980, 1960, 1160, 0])
        rows["POURED", '["POURED","a"]'] = dict(pourFill=[dict(fill=True, path=[["R", 4, 98, 196, 116, 0]])])
    else:
        rows.pop(("POUR","a"))
        rows.pop(("POURED",'["POURED","a"]'))
    rows["POLY","outline"]["path"] = ["R",20,1000,2000,1200,0]
    rows["LINE","fixed"] = dict(layerId=1,locked=False,netName="GND",
                                startX=250,startY=400,endX=650,endY=400,width=18)
    rows["VIA","e51"] = dict(viaType="NORMAL",netName="GND",centerX=650,centerY=400,
                              viaDiameter=32,holeDiameter=12,locked=False)
    rows["LINE","e52"] = dict(layerId=2,locked=False,netName="GND",startX=650,startY=400,
                              endX=950,endY=400,width=16)
    for i,x in enumerate((250,950,1650)):
        owner=f"e{i}"
        rows["COMPONENT",owner]=dict(layerId=1 if i!=1 else 2,x=x,y=400,angle=0,
                                    attrs=dict(Footprint="fp",Designator=f"J{i}"))
        rows["PAD_NET",json.dumps(["PAD_NET",owner,"1","pad"])]=dict(padNet="GND")
    pad=dict(layerId=1,num="1",centerX=0,centerY=0,padAngle=0,
             defaultPad=dict(padType="RECT",width=60,height=60))
    records=[]
    def record(h,v):
        records.append(json.dumps(h)+"||"+json.dumps(v)+"|")
    for kind,uid,items in [("FOOTPRINT","fp",{("PAD","pad"):pad}),("PCB","pcb",rows)]:
        record(dict(type="DOCHEAD"),dict(docType=kind,uuid=uid))
        for (tag,key),value in items.items():
            record(dict(type=tag,id=key,ticket=len(records)+1),value)
    head=uuid.uuid4().hex
    key=AESGCM.generate_key(bit_length=128)
    block=AESGCM(key).encrypt(bytes.fromhex(head),gzip.compress("\n".join(records).encode()),None)
    with closing(sqlite3.connect(path)) as db:
        db.executescript("""
        create table projects(uuid,branch_uuid);
        create table branches(uuid,project_uuid,history_uuid,modifier_uuid,updated_at);
        create table project_structures(ticket,project_uuid,branch_uuid,structure);
        create table project_history_ab(uuid,parent,key);
        create table history_data(id integer primary key,uuid,history_uuid,dataStr);
        insert into projects values('p','ab');
        """)
        db.execute("insert into branches values('ab','p',?,'author',null)",(head,))
        db.execute("insert into project_structures values(1,'p','ab',?)",
                   (json.dumps(dict(pcbs=dict(pcb=dict(title="demo")))),))
        db.execute("insert into project_history_ab values(?,null,?)",(head,key.hex()))
        db.execute("insert into history_data(uuid,history_uuid,dataStr) values(?,?,?)",
                   (head,head,base64.b64encode(block).decode()))
        db.commit()
    return ProjectBoard.select(str(path),"pcb",head)


def test_reroute_from_positioned_copy_preserves_imported_objects(tmp_path):
    source = partial_project(tmp_path/"in.eprj2")
    before = hashlib.sha256((tmp_path/"in.eprj2").read_bytes()).digest()
    original = read_dsn(source)
    assert set(copper_locks(original))=={"e0","e1"}
    def counts(design):
        return connection_counts(copper_connectivity(SimpleNamespace(board=design.board,vias=[],polylines={})))
    assert counts(original)==(1,2)
    with pytest.raises(ValueError,match="Cobre preservado"):
        save_placement(source,tmp_path/"blocked.eprj2",{"e0":(1,0)})
    assert not (tmp_path/"blocked.eprj2").exists()
    working = save_placement(source,tmp_path/"moved.eprj2",{"e2":(0,1)})
    assert read_dsn(working).board.components[2].y == pytest.approx(original.board.components[2].y+1)
    settings=Settings(workers=1,global_selection=False,fabrication_profile="original",optimization_time_limit=0,
        connection_target=100,search_time_limit=1,smooth_corners=False,teardrops=False)
    result, design, want = route_design(working,settings)
    target = save_routing(working,tmp_path/"out.eprj2",(design,result,settings,want))
    updated = read_dsn(target)
    assert counts(updated)==(2,2)
    copper={o.native_id:o for o in updated.board.obstacles if hasattr(o,"native_id")}
    assert len(copper)>3
    for old in original.board.obstacles:
        new=copper[old.native_id]
        assert (old.net_id,old.via,old.layers)==(new.net_id,new.via,new.layers)
        assert old.shape.equals_exact(new.shape,0)
        assert sum(o.shape.equals_exact(old.shape,0) and old.layers==o.layers for o in copper.values())==1
    assert hashlib.sha256((tmp_path/"in.eprj2").read_bytes()).digest()==before


def test_export_fanout_preserves_plane_and_invalidates_its_cache(tmp_path):
    source = partial_project(tmp_path / "in.eprj2", with_plane=True)
    before = (tmp_path / "in.eprj2").read_bytes()
    settings = Settings(workers=1, global_selection=False, fabrication_profile="original", optimization_time_limit=0,
                        connection_target=100, search_time_limit=1, smooth_corners=False, teardrops=False)
    result, design, want = route_design(source, settings)
    assert design.native_pour_count == design.native_pour_cache_count == 1
    assert design.resolution == 100_000
    assert result.stats["fanout"] == 1
    assert result.stats["plane_islands"]["plane_valid"] == 2
    target = save_routing(source, tmp_path / "saved.eprj2", (design, result, settings, want))
    after = read_dsn(target)
    assert target.repour == after.native_pour_count == 1 and after.native_pour_cache_count == 0
    assert [(n, l, p.wkb) for n, l, p in after.board.pours] == [(n, l, p.wkb) for n, l, p in design.board.pours]
    new = [o for o in after.board.obstacles if getattr(o, "native_id", "") not in {"fixed", "e51", "e52"}]
    assert any(o.via for o in new) and any(not o.via for o in new)
    assert all(o.net_id == after.net_ids["GND"] for o in new)
    assert (tmp_path / "in.eprj2").read_bytes() == before
