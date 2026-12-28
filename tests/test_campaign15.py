from pathlib import Path
from dataclasses import asdict
import pytest
import campaign15 as c
from weaveengine.settings import Settings
from tests.test_easyeda_output import partial_project


def test_learning(tmp_path):
    assert c.plan()==[(8,15),(4,30),(2,60),(1,90)]
    study=c.learner(tmp_path)
    for _ in range(12):
        t=study.ask()
        p=c.propose(t)
        cfg=c.config_for(Settings(layer_cost={'TopLayer':1.6,'BottomLayer':1.0}),p)
        assert cfg.layer_cost['BottomLayer']==1.0
        study.tell(t,10-abs(p['repulsao_peso']-1.5))
    assert len(c.learner(tmp_path).trials)==12


def test_native_flow(tmp_path):
    src=partial_project(tmp_path/'board.eprj2')
    cfg=Settings(workers=1,global_selection=False,fabrication_profile='original',optimization_time_limit=0,
        search_time_limit=1,connection_target=100,smooth_corners=False,teardrops=False,core_backend='rust',
        acabamento=True,humanizacao=True)
    p=tmp_path/'orig.json'
    cfg.save(str(p))
    root=c.create(Path(src),p,tmp_path/'study')
    name='T00'
    (root/name).mkdir()
    cfg.save(str(root/name/'ajustes.json'))
    state=dict(level=0)
    stages=[]
    for level in range(3):
        state['level']=level
        result=c.run_job(root,state,name,stages[-1] if stages else None,c.time.time()+40,level==2)
        if result is None:
            pytest.fail(next((root/name).glob(('final' if level==2 else 'fase'+str(level))+'-*/processo.log')).read_text(encoding='utf8')[-1600:])
        assert result['valid']==result['total'] and result['violations']==0
        stages.append(result['stage'])
        assert c.export(root,result,'test'+str(level)).exists()


def test_schedule(tmp_path,monkeypatch):
    root=tmp_path
    c.save(root/'projeto.json',dict(minutes=480))
    cfg=Settings(acabamento=True,humanizacao=True)
    cfg.save(str(root/'base.json'))
    logs=[]
    def fake(root,state,name,prev,end,finish=False):
        logs.append((name,prev,finish))
        n=int(name[1:])
        if state['level']>0:assert prev
        return dict(trial=name,stage='S'+str(state['level']),valid=n+1,score=n+1.1,total=100)
    monkeypatch.setattr(c,'run_job',fake)
    monkeypatch.setattr(c,'export',lambda *a:'export.epro2')
    c.run(root)
    s=c.read(root/'estado.json')
    assert len(logs)==16 and s['winner']['trial']=='T07' and logs[-1][2]
    assert s['finished']
    c.run(root)
    assert len(logs)==16


def test_pause_and_resume(tmp_path,monkeypatch):
    c.save(tmp_path/'projeto.json',dict(minutes=480))
    Settings(acabamento=False).save(str(tmp_path/'base.json'))
    calls=[]
    def simulate(root,state,name,prev,end,finish=False):
        calls.append((name,prev))
        if len(calls)==1:(root/'pausar').touch()
        return dict(trial=name,stage='s1',valid=2,score=2.5,total=2)
    monkeypatch.setattr(c,'run_job',simulate)
    monkeypatch.setattr(c,'export',lambda *args:'ok')
    c.run(tmp_path)
    assert (tmp_path/'pausar').exists()
    (tmp_path/'pausar').unlink()
    c.run(tmp_path)
    assert calls==[('T00',None),('T00','s1')]
