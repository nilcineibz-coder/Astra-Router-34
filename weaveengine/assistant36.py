"""Bounded local assistance shared by the desktop and MCP. Only the owner can publish."""
from concurrent.futures import Future
from collections import deque
from threading import Event, Lock, Thread
from time import monotonic
from weaveengine.execution import connection_counts
from weaveengine.manual_session30 import require_saved_contacts
from weaveengine.mcp_inspect30 import _json


def verify(base, checked, *, exact=False):
    r=checked[1]
    stats=r.stats
    if (r.violations or not stats.get("manual30") or not stats.get("final_drc_ok")
            or not stats.get("final_accepted") or r.kept is not None):
        raise ValueError("A proposta não passou na validação elétrica.")
    prior=base[1].stats["checkpoint_pad_groups"]
    groups=stats["checkpoint_pad_groups"]
    require_saved_contacts(prior, groups, checked[0].net_names)
    before, total=connection_counts(prior)
    after, count=connection_counts(groups)
    if total!=count or after<before or (exact and after!=before):
        raise ValueError("Mudança de conectividade não permitida.")
    if exact:
        require_saved_contacts(groups, prior, checked[0].net_names)
    return before,after,total


class Assistant:
    """A revision-local attempt queue. The worker never writes to the board or session."""
    def __init__(self, checkpoint, settings, revision, operation, options):
        self.stop=Event()
        self.start=monotonic()
        self.revision=revision
        self.operation=operation
        self.future=Future()
        self.lock=Lock()
        self.events=deque(maxlen=102)
        self.phase=operation
        self._input=checkpoint,settings,dict(options)

    def launch(self):
        Thread(target=self._worker,name="Astra41",daemon=True).start()

    def poll(self):
        with self.lock:
            last=dict(self.events[-1]) if self.events else {}
            return dict(operation=self.operation, phase=self.phase, last=last,
                        elapsed_seconds=round(monotonic()-self.start,2),
                        stopping=self.stop.is_set(), done=self.future.done())

    def event(self, data):
        with self.lock:
            self.events.append(_json(data))

    def _worker(self):
        try:
            self.future.set_result(self._compute(*self._input))
        except Exception as exc:
            self.future.set_exception(exc)
        finally:
            self._input=None

    def _compute(self, cp, settings, opts):
        from weaveengine.quality36 import optimize
        from weaveengine.recovery36 import recover
        report={}
        current=cp
        if self.operation=="recover":
            polish=opts.pop("polish",False)
            if type(polish) is not bool:
                raise ValueError("polish requer um booleano.")
            checked,report["recovery"]=recover(cp,settings,progress=self.event,
                                                cancelled=self.stop.is_set,**opts)
            if checked is not None:
                before,after,_=verify(cp,checked)
                if after<=before:
                    raise ValueError("Sem ganho de conectividade.")
                current=checked
            opts={"seconds":15,"limit":5}
        else:
            polish=True
        if polish and not self.stop.is_set():
            with self.lock:
                self.phase="quality"
            self.event(dict(phase="quality"))
            checked,report["quality"]=optimize(current,progress=self.event,cancelled=self.stop.is_set,**opts)
            if checked is not None:
                verify(current,checked,exact=True)
                current=checked
        initial,total=connection_counts(cp[1].stats["checkpoint_pad_groups"])
        valid=initial
        if current is not cp:
            _,valid,_=verify(cp,current)
        report.update(before=initial,after=valid,total=total,delta=valid-initial,
                      via_delta=len(current[1].vias)-len(cp[1].vias),stopped=self.stop.is_set(),
                      drc_ok=bool(current[1].stats.get("final_drc_ok")) and not current[1].violations,
                      estimated_planes=bool(current[1].board.estimated_planes),
                      elapsed_seconds=monotonic()-self.start)
        return current if current is not cp else None, _json(report)


class AssistanceTools:
    """Workspace extension. Serial MCP calls and the Qt owner share one proposal protocol."""
    assistant=None

    def picture36(self,revision,proposal=None,**filters):
        from weaveengine.vision36 import picture
        a=self._check(revision, True)
        return picture(self._snapshot(proposal),prior=a["checkpoint"] if proposal else None,**filters)

    def review36(self,revision,proposal=None,**filters):
        from weaveengine.quality36 import review
        self._check(revision,True)
        return dict(revision=revision,proposal=proposal,**review(self._snapshot(proposal),**filters))

    def start36(self,revision,operation,**options):
        self._free()
        a=self._check(revision,True)
        if operation not in {"recover","quality"}:
            raise ValueError("Operação inválida.")
        if operation=="recover":
            from weaveengine.recovery36 import _validated_input
            _validated_input(a["checkpoint"],self._effective(a),options.get("connections"))
            maximum,duration=100,900
        else:
            from weaveengine.quality36 import _scope
            _scope(a["checkpoint"],options.get("net"),options.get("layer"),options.get("box"),options.get("wire"))
            maximum,duration=20,60
        for name,cap in (("limit",maximum),("seconds",duration)):
            v=options.get(name,1)
            if type(v) is not int or not 1<=v<=cap:
                raise ValueError(f"{name} deve estar entre 1 e {cap}.")
        job=Assistant(a["checkpoint"],self._effective(a),revision,operation,options)
        job.launch()
        self.assistant=job
        return dict(revision=revision,job36=job.poll(),saved=False,
                    next="Consulte acompanhar_revisao até done. Use acao='concluir' para receber a proposta.")

    def poll36(self,revision,action="consultar"):
        from weaveengine.mcp_workspace30 import NOTICE
        job=self.assistant
        if job is None or job.revision!=revision:
            raise ValueError("Sem revisão assistida ativa para esta versão.")
        if action not in ("consultar","parar","concluir"):
            raise ValueError("Ação desconhecida.")
        if action=="parar":
            job.stop.set()
        if action!="concluir" or not job.future.done():
            return dict(revision=revision,job36=job.poll(),saved=False)
        self.assistant=None
        a=self._check(revision,True)
        checked,report=job.future.result()
        report["overrides"]=dict(a["overrides"])
        # Compact, bounded history of attempted IDs, scoped to this revision only.
        a["last_review36"]={k:report[k] for k in ("before","after","delta","stopped","elapsed_seconds")}
        a["last_review36"]["attempts"]=[
            {k:row.get(k) for k in ("connection","status","method","cause")}
            for row in report.get("recovery",{}).get("attempts",[])]
        if checked is None:
            return dict(revision=revision,proposal=None,saved=False,report=report,notice=NOTICE)
        return self._stage("assist36" if job.operation=="recover" else "quality36",checked,report)
