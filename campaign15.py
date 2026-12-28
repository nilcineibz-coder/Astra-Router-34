"""Astra 15. Isolated native sessions, Optuna ask/tell and a local progress panel."""
import json, os, subprocess, sys, time, shutil, hashlib, math
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE/'.deps15'))
EXE = str(HERE/'study15.exe')
BASE = Path('D:/Astra_Estudos29')
NO_WINDOW = getattr(subprocess, 'CREATE_NO_WINDOW', 0)


def save(path, obj):
    draft = path.with_suffix('.tmp')
    draft.write_text(json.dumps(obj, ensure_ascii=False, indent=2, default=str, allow_nan=False),encoding='utf8')
    os.replace(draft,path)


def read(path):
    return json.loads(path.read_text(encoding='utf8'))


def record(root, event, **data):
    with (root/'eventos.jsonl').open('a',encoding='utf8') as f:
        print(json.dumps(dict(at=time.time(),event=event,**data),ensure_ascii=False,default=str),file=f,flush=True)


def plan():
    return [tuple(map(int,s.split())) for s in subprocess.check_output(
        [EXE,'plan'],text=True,creationflags=NO_WINDOW).splitlines()]


def grade(result):
    stats=result.stats
    if result.violations or not (stats.get('final_accepted') or
            ('final_accepted' not in stats and stats.get('bounded_checkpoint'))):
        raise ValueError('Candidato sem aprovação física')
    if stats.get('final_drc_ok') is False:
        raise ValueError('DRC reprovado')
    valid,total=int(stats['routed']),int(stats['connections'])
    length=sum(math.dist(a,b) for p in result.polylines.values() for a,b in zip(p,p[1:]))
    lines=[f"{valid} {len(result.vias)} {length}"]
    for p in result.polylines.values():
        lines.append(str(len(p))+' '+' '.join(f'{x} {y}' for x,y in p))
    s,b,o=subprocess.check_output([EXE],input='\n'.join(lines),text=True,creationflags=NO_WINDOW).split()
    return dict(valid=valid,total=total,score=float(s),bends=int(b),vias=len(result.vias),
                length=length,oblique=float(o),violations=0)


def propose(trial):
    return dict(repulsao_peso=trial.suggest_float('repulsao_peso',.8,2.,step=.1),
                repulsao_alcance_mm=trial.suggest_int('repulsao_alcance_mm',8,24),
                repulsao_paralelismo=trial.suggest_float('repulsao_paralelismo',.5,1.5,step=.1),
                via_cost_factor=trial.suggest_float('via_cost_factor',.4,1.2,step=.1),
                historico_pct=trial.suggest_int('historico_pct',0,6),
                decaimento_pct=trial.suggest_int('decaimento_pct',0,10),
                amortecimento_rodadas=trial.suggest_int('amortecimento_rodadas',0,4),
                controle_vias_pct=trial.suggest_int('controle_vias_pct',0,50,step=10),
                top=trial.suggest_float('top',1.,2.2,step=.1))


def learner(root):
    import optuna
    optuna.logging.set_verbosity(optuna.logging.WARNING)
    study=optuna.create_study(study_name='Astra15',storage='sqlite:///'+(root/'estudo.db').as_posix(),
        direction='maximize',load_if_exists=True,sampler=optuna.samplers.TPESampler(
            seed=173+len(list(root.glob('T*/parametros.json'))),n_startup_trials=3))
    return study


def board(root):
    from weaveengine.io.easyeda_project import read_project
    from weaveengine.io.easyeda_routing import ProjectBoard
    m=read(root/'projeto.json')
    path=root/m['file']
    if hashlib.sha256(path.read_bytes()).hexdigest()!=m['sha256']:
        raise ValueError('Placa alterada durante o estudo')
    rev,boards=read_project(str(path))
    if not any(b.uid==m['uid'] for b in boards):
        raise ValueError('Placa ausente')
    return ProjectBoard.select(str(path),m['uid'],rev)


def create(source,config,root,uid=None,minutes=480):
    from weaveengine.io.easyeda_project import read_project
    from weaveengine.settings import Settings
    rev,boards=read_project(str(source))
    if uid is None and len(boards)==1:
        uid=boards[0].uid
    if not any(b.uid==uid for b in boards):
        raise ValueError('Indique o identificador da placa do projeto.')
    if not isinstance(read(config),dict) or minutes<=0:
        raise ValueError('Configuração ou tempo inválido')
    settings=Settings.load(str(config))
    settings.validate()
    if settings.execution_mode!='phased' or settings.native_plane_validation:
        raise ValueError('Selecione busca por fases e validação interna.')
    root.mkdir(parents=True,exist_ok=False)
    path=root/('placa'+source.suffix)
    shutil.copy2(source,path)
    settings.save(str(root/'base.json'))
    save(root/'projeto.json',dict(file=path.name,sha256=hashlib.sha256(source.read_bytes()).hexdigest(),
                                uid=uid,minutes=minutes,origin=str(source)))
    return root


def config_for(base,params):
    from dataclasses import replace
    layers=dict(base.layer_cost)
    if 'TopLayer' in layers:
        layers['TopLayer']=params['top']
    cfg=replace(base,**{k:v for k,v in params.items() if k!='top'},layer_cost=layers)
    cfg.validate()
    return cfg


def trial_run(root,job):
    from weaveengine import session, saved_checkpoint as cp
    from weaveengine.settings import Settings
    trial=root/job['trial']
    stage=trial/job['stage']
    cfg=Settings.load(str(trial/'ajustes.json'))
    src=board(root)
    previous=job['previous']
    resume=None
    if previous:
        src.study_folder=str(trial/previous)
        saved=cp.load(src)
        if not saved:
            raise RuntimeError('Retomada indisponível')
        resume=session.organization_state(saved[1]) if job['finish'] else saved[1].kept
    src.study_folder=str(stage)
    owner=cp.begin(src)
    if time.time()>=job['end']:
        raise TimeoutError('Prazo esgotado antes de iniciar a busca')
    cfg.search_time_limit=max(.001,(job['end']-time.time())/60)
    cfg.optimization_time_limit=cfg.search_time_limit if job['finish'] else 0
    cfg.save(str(stage/'efetiva.json'))
    status=dict(trial=job['trial'],stage=job['stage'],end=job['end'],started=job['started'])
    def emit(ev):
        typ=ev['type']
        if typ in ('execution','checkpoint_saved','negotiation_round','negotiation_rebound','variant_memory','effective_config','note','harmonic','repulsion_field'):
            record(stage,typ,detail=ev)
        if typ=='execution':
            status.update(phase=ev.get('stage'))
        elif typ=='checkpoint_saved':
            status.update(valid=ev['valid'])
        elif typ=='negotiation_round':
            status.update(variant=ev['variant'],round=ev['round'],gates=ev['overflowed_after'])
        else:
            return
        save(root/'atividade.json',status)
    class Stop:
        def is_set(self):
            return (root/'pausar').exists()
    save(root/'atividade.json',status)
    with cp.capture(src,cfg,owner,emit):
        result,design,want=session.route_design(src,cfg,events=emit,resume=resume,cancel_event=Stop())
    ready=cp.load(src,owner=owner)
    if ready is None:
        raise ValueError('Sem checkpoint validado')
    metrics=grade(ready[1])
    if result.stats.get('memory_safety'):
        (root/'pausar').touch()
    if job['finish'] and not ready[1].stats.get('geometry_only'):
        raise ValueError('Acabamento interrompido')
    metrics.update(trial=job['trial'],stage=job['stage'],seconds=time.time()-job['started'],
                   physical=bool(ready[1].stats.get('final_drc_ok')))
    save(stage/'resultado.json',metrics)


def export(root,best,target):
    from weaveengine import saved_checkpoint as cp
    from weaveengine.io.easyeda_output import save_routing
    src=board(root)
    src.study_folder=str(root/best['trial']/best['stage'])
    saved=cp.load(src)
    if not saved or grade(saved[1])['valid']!=best['valid']:
        raise ValueError('Checkpoint divergente')
    dest=root/(target+Path(src).suffix)
    if dest.exists():
        dest=root/(target+'-'+str(time.time_ns())+Path(src).suffix)
    save_routing(src,str(dest),saved)
    record(root,'exportado',file=str(dest),valid=best['valid'])
    return dest


def run_job(root,state,name,prev,end,finish=False):
    stage=('final' if finish else 'fase'+str(state['level']))+'-'+str(time.time_ns())
    where=root/name/stage
    where.mkdir()
    job=dict(trial=name,previous=prev,stage=stage,started=time.time(),end=end,finish=finish)
    save(where/'job.json',job)
    if not finish and 'elapsed' in state:
        state['inflight']=job
        save(root/'estado.json',state)
    record(root,'inicio',**job)
    with (where/'processo.log').open('w',encoding='utf8') as out:
        rc=subprocess.call([sys.executable,'-B',__file__,'worker',str(root),str(where/'job.json')],
                           stdout=out,stderr=subprocess.STDOUT,creationflags=NO_WINDOW)
    if rc or not (where/'resultado.json').exists():
        record(root,'erro',trial=name,stage=stage,code=rc)
        return None
    return read(where/'resultado.json')


def rank(rows):
    return sorted(rows,key=lambda r:(-r['score'],r['trial']))


def run(root):
    from weaveengine.settings import Settings
    from weaveengine.filelock import FileLock
    lock=FileLock(root/'campanha.lock')
    if not lock.try_acquire():
        raise RuntimeError('Estudo já em execução')
    try:
        _run(root,Settings.load(str(root/'base.json')))
    finally:
        lock.release()


def _run(root,base):
    from optuna.trial import TrialState
    study=learner(root)
    statefile=root/'estado.json'
    minutes=read(root/'projeto.json')['minutes']
    factor=minutes*60/480
    state=read(statefile) if statefile.exists() else dict(level=0,queue=[f'T{i:02}' for i in range(8)],
                best={},history=[],elapsed=0,errors=0)
    if state.get('finished'):return
    if state.get('inflight'):
        # Recover a completed stage after an interrupted supervisor.
        active=state.pop('inflight')
        f=root/active['trial']/active['stage']/'resultado.json'
        if f.exists():
            row=read(f)
            if row['score']>state['best'].get(active['trial'],{}).get('score',-1):
                state['best'][active['trial']]=row
            state['elapsed']+=row['seconds']
    start=time.time()
    past=state['elapsed']
    deadline=start+minutes*60-past
    until=deadline-30*factor
    def sync():
        state['elapsed']=past+time.time()-start
        state['deadline']=deadline
        save(statefile,state)
    sync()
    stages=plan()
    while state['level']<len(stages) and time.time()<until:
        if (root/'pausar').exists():break
        if not state['queue']:
            state['level']+=1
            if state['level']==len(stages):break
            state['queue']=[r['trial'] for r in rank(state['best'].values())[:stages[state['level']][0]]]
            if not state['queue']:raise RuntimeError('Sem ensaios válidos.')
            sync()
        name=state['queue'][0]
        if shutil.disk_usage(root).free < 8*2**30 or shutil.disk_usage(HERE).free < 6*2**30:
            (root/'pausar').touch()
            record(root,'pausa_por_espaco')
            sync()
            return
        folder=root/name
        if not (folder/'parametros.json').exists():
            folder.mkdir(exist_ok=True)
            if name=='T00' and not study.trials:
                study.enqueue_trial(dict(repulsao_peso=base.repulsao_peso,repulsao_alcance_mm=int(base.repulsao_alcance_mm),
                    repulsao_paralelismo=base.repulsao_paralelismo,via_cost_factor=base.via_cost_factor,
                    historico_pct=base.historico_pct,decaimento_pct=base.decaimento_pct,
                    amortecimento_rodadas=base.amortecimento_rodadas,controle_vias_pct=base.controle_vias_pct,
                    top=base.layer_cost.get('TopLayer',1.)))
            trial=study.ask()
            params=propose(trial)
            cfg=base if name=='T00' else config_for(base,params)
            cfg.save(str(folder/'ajustes.json'))
            save(folder/'parametros.json',dict(number=trial.number,values=params))
        n=read(folder/'parametros.json')['number']
        prev=state['best'].get(name,{}).get('stage')
        left=sum(k*m for k,m in stages[state['level']+1:])+len(state['queue'])*stages[state['level']][1]
        end=time.time()+(until-time.time())*stages[state['level']][1]/left
        sync()
        row=run_job(root,state,name,prev,end)
        state.pop('inflight',None)
        if row:
            state['errors']=0
            state['history'].append(row)
            if not prev or row['score']>state['best'][name]['score']:
                state['best'][name]=row
            record(root,'resultado',**row)
        else:state['errors']+=1
        if (root/'pausar').exists():
            sync()
            return
        if state['level']==0 and study.trials[n].state==TrialState.RUNNING:
            if row:study.tell(n,row['score'])
            else:study.tell(n,state=TrialState.FAIL)
        state['queue'].pop(0)
        sync()
        if state['errors']>=2:
            raise RuntimeError('Dois erros consecutivos. Consulte os registros.')
        if row and row['valid']==row['total']:break
    if (root/'pausar').exists():return
    if not state['best']:raise RuntimeError('Nenhum checkpoint aprovado no prazo.')
    winner=rank(state['best'].values())[0]
    state['winner']=winner
    sync()
    state['export']=str(export(root,winner,'Melhor_busca'))
    sync()
    if deadline-time.time()>15 and base.acabamento and base.humanizacao:
        row=run_job(root,state,winner['trial'],winner['stage'],min(deadline,time.time()+30*factor),True)
        if row and row['valid']==winner['valid']:
            state['finish']=row
            state['optimized']=str(export(root,row,'Humanizada'))
    state['finished']=not (root/'pausar').exists()
    sync()
    record(root,'concluido',valid=winner['valid'])

def panel(root):
    import tkinter as tk
    from tkinter import ttk
    win=tk.Tk()
    win.title("Astra 29    |    Experimentos de roteamento")
    win.geometry("970x610")
    win.configure(bg="#102337")
    def label(font,color):
        w=tk.Label(win,font=("Segoe UI",font,"bold"),bg="#102337",fg=color,anchor='w')
        w.pack(fill='x',padx=24,pady=5)
        return w
    label(13,'#90d7ed').configure(text="ASTRA  29     /     OTIMIZAÇÃO AUTÔNOMA      •      "+root.name)
    headline=label(22,'#ffffff')
    details=label(11,'#bbd0e2')
    progress=ttk.Progressbar(win,maximum=100)
    progress.pack(fill='x',padx=24,pady=9)
    fields=('Ensaio','Fase','Válidas','Fechamento','Vias','Curvas','Cobre mm','Campo','Raio','Via','Top')
    table=ttk.Treeview(win,columns=fields,show='headings',height=12)
    for f in fields:
        table.heading(f,text=f)
        table.column(f,width=96 if f in fields[:7] else 54,anchor='center')
    table.pack(padx=24,fill='both',expand=True)
    note=label(10,'#abe9c0')
    buttons=tk.Frame(win,bg='#102337')
    buttons.pack(fill='x',padx=24,pady=18)
    child=None
    log=root/'supervisor.log'
    def launch():
        nonlocal child
        if child and child.poll() is None:return
        (root/'pausar').unlink(missing_ok=True)
        with log.open('a',encoding='utf8') as fp:
            child=subprocess.Popen([sys.executable,'-B',__file__,'run',str(root)],creationflags=NO_WINDOW,
                stdout=fp,stderr=subprocess.STDOUT)
    def pause():(root/'pausar').touch()
    stop=ttk.Button(buttons,text='Pausar e guardar',command=pause)
    stop.pack(side='left')
    again=ttk.Button(buttons,text='Continuar estudo',command=launch)
    again.pack(side='left',padx=10)
    ttk.Button(buttons,text='Abrir resultados',command=lambda:os.startfile(root)).pack(side='right')
    def update():
        try:
            s=read(root/'estado.json') if (root/'estado.json').exists() else {}
            a=read(root/'atividade.json') if (root/'atividade.json').exists() else {}
            remaining=max(0,int(s.get('deadline',time.time())-time.time()))
            live=child is not None and child.poll() is None
            best=rank(s.get('best',{}).values())
            msg='Aguardando primeiro resultado validado'
            if best:
                top=best[0]
                msg=f"Melhor   {top['valid']} / {top['total']}    •    {100*top['valid']/max(1,top['total']):.2f}%    •    {top['trial']}"
            headline.configure(text=msg)
            details.configure(text=f"{a.get('trial','Preparação')}   |   Rodada {a.get('round','—')}  •  Portões acima da capacidade {a.get('gates','—')}  •  Checkpoint {a.get('valid','—')}    |    Prazo restante {remaining//3600:02}:{remaining//60%60:02}:{remaining%60:02}")
            progress['value']=100 if s.get('finished') else (max(0,min(100,100*(1-remaining/(read(root/'projeto.json')['minutes']*60)))) if s else 0)
            table.delete(*table.get_children())
            for r in best+([s['finish']] if 'finish' in s else []):
                p=read(root/r['trial']/'parametros.json')['values']
                table.insert('','end',values=(r['trial'],r['stage'].split('-')[0],r['valid'],f"{100*r['valid']/max(1,r['total']):.2f}%",r['vias'],r['bends'],round(r['length']),round(p['repulsao_peso'],2),p['repulsao_alcance_mm'],round(p['via_cost_factor'],2),round(p['top'],2)))
            text='Busca em andamento. Fechar o painel mantém a execução.'
            if s.get('finished'):text='Estudo concluído. Consulte a pasta de resultados.'
            elif (root/'pausar').exists():text='Salvando para pausar…' if live else 'Pausado.'
            elif not live:text='Confira supervisor.log antes de continuar.'
            note.configure(text=text)
            stop.configure(state='normal' if live else 'disabled')
            again.configure(state='disabled' if live or s.get('finished') else 'normal')
        except (ValueError,OSError):pass
        win.after(3000,update)
    launch()
    update()
    win.mainloop()


if __name__=='__main__':
    import multiprocessing
    multiprocessing.freeze_support()
    mode=sys.argv[1]
    if mode=='new':
        source,config=map(Path,sys.argv[2:4])
        root=BASE/time.strftime('%Y%m%d-%H%M%S')
        create(source.resolve(),config.resolve(),root,sys.argv[4] if len(sys.argv)>4 else None)
        save(HERE/'ultimo_estudo.json',dict(path=str(root)))
        panel(root)
    else:
        root=Path(sys.argv[2]) if len(sys.argv)>2 else Path(read(HERE/'ultimo_estudo.json')['path'])
        if mode=='worker':trial_run(root,read(Path(sys.argv[3])))
        elif mode=='run':run(root)
        elif mode=='panel':panel(root)
        else:raise ValueError(mode)

