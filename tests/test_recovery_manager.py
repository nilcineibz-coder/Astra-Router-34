from types import SimpleNamespace as NS
from shapely.geometry import box
from weaveengine import _core, cold
from weaveengine.board import Board, Pad, Rules
from weaveengine.router import Result
from weaveengine.execution import verified_connectivity, connection_counts
from weaveengine.plan.checkpoint_fill import managed_trial
from weaveengine.settings import Settings


def test_new_and_saved_settings(tmp_path):
    cfg = Settings.load(str(tmp_path / "new.json"))
    assert cfg.repulsao_peso == 1 and cfg.recuperacao_local
    path = str(tmp_path / "project.json")
    cfg.repulsao_peso = 0
    cfg.recuperacao_local = False
    cfg.save(path)
    restored = Settings.load(path)
    assert not restored.repulsao_peso and not restored.recuperacao_local


def test_retry_from_ssd_preserves_source_without_relaxation(tmp_path):
    b = Board.rectangle(26, 12, Rules(.25, .2, via_diameter=.65, via_drill=.3), layers=["A","B"])
    b.native_easyeda = b.estimated_planes = True
    b.net_names, b.plane_nets, b.pours = {0:"supply"}, {0}, [(0,1,box(2,2,8,9))]
    b.pads = [Pad.circle(i,x,y,.35,0,layers=frozenset({layer}))
              for i,(x,y,layer) in enumerate([(4,5,1),(5,6,1),(9,5,0)])]
    base = Result(b, [], {}, {}, {}, {}, [], [], stats={})
    groups = verified_connectivity(base)
    assert connection_counts(groups)==(1,2)
    base.stats["checkpoint_pad_groups"] = {0:[list(g) for g in groups[0]]}
    stored = cold.save(base, folder=tmp_path)
    best = (1,str(stored.path))
    received = []
    runtime = NS(commands={"fill_best":best},updates=[])
    parent = NS(manager=_core.RecoveryManager(), deadline=None, runtime=runtime,check=lambda:None,
                publish=lambda candidate,until: received.append(candidate) or True)
    live = NS(variant=0,rounds=5,options=NS(fanout_reach=3))
    assert managed_trial(live,parent,best)
    assert connection_counts(verified_connectivity(received[0]))==(2,2)
    assert not stored.load().vias
    assert runtime.updates[-1]["targets"]==[2]
    assert not managed_trial(live,parent,best)
    assert len(received)==1


def test_managed_slice_uses_validated_progress_and_skips_memory_pressure(monkeypatch):
    from weaveengine.plan import checkpoint_fill as fill
    from weaveengine.plan.context import Options
    live = NS(options=Options(managed_recovery=True, regional_recovery=True),
              variant=0,rounds=1)
    runtime = NS(commands={"fill_best": (4,"original")}, workers={0: (1,1)})
    parent = NS(runtime=runtime)
    calls=[]
    def capture(live, parent, best):
        calls.append((live.rounds,best))
        return True
    monkeypatch.setattr(fill,"managed_trial",capture)
    for i in range(1,10):
        live.rounds=i
        if i==3:
            runtime.commands["fill_best"]=(5,"improved")
        if i==8:
            runtime.commands[0]="trim"
        if i==9:
            del runtime.commands[0]
        fill.try_fill(live,parent)
    assert calls==[(9,(5,"improved"))]


def test_load_existing_and_session_options(tmp_path):
    from weaveengine.session import _router_options
    board=NS(native_easyeda=True,layers=["A","B"])
    cfg=Settings.new_project()
    opts=_router_options(NS(board=board),cfg)
    assert opts.managed_recovery and opts.regional_recovery and opts.local_rules is None
    assert opts.fanout and opts.repulsao_peso==1
    board.native_easyeda=False
    assert not _router_options(NS(board=board),cfg).managed_recovery
