"""Desktop control for one user-initiated, reversible intensive search."""
from datetime import datetime
from pathlib import Path
from queue import Empty, SimpleQueue
from threading import Event, Thread
from time import monotonic
import json
import traceback

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (QDialog, QDialogButtonBox, QCheckBox, QLabel, QProgressBar,
                              QPushButton, QSpinBox, QFormLayout, QVBoxLayout)
from weaveengine import intensive40
from weaveengine.manual_session30 import manual_file, store_manual
from weaveengine.resume import stamp_resume, verify_resume


def configure(host):
    panel=QDialog(host)
    panel.setWindowTitle("Astra 41 · Recuperação intensiva")
    layout=QVBoxLayout(panel)
    stats=host.result.stats
    layout.addWidget(QLabel(f"<b>{stats['routed']} de {stats['connections']} ligações</b> · "
                            f"{stats['connections']-stats['routed']} pendentes"))
    explanation=QLabel("O Astra procura uma ligação por vez. Só guarda ganhos validados que preservam os contatos anteriores. "
                       "O resultado fica separado do checkpoint automático. A validação em curso pode terminar após o prazo.")
    explanation.setWordWrap(True)
    layout.addWidget(explanation)
    form=QFormLayout()
    minutes=QSpinBox()
    minutes.setRange(1,1440)
    minutes.setSuffix(" min")
    minutes.setValue(30)
    threads=QSpinBox()
    threads.setRange(1,3)
    threads.setValue(min(3,max(1,host._ses_checkpoint[2].workers)))
    form.addRow("Tempo máximo",minutes)
    form.addRow("Trabalhadores no mesmo alvo",threads)
    layout.addLayout(form)
    neck=QCheckBox("Usar saídas curtas nas larguras de escape permitidas")
    profile=host._ses_checkpoint[2]
    neck.setEnabled(bool(profile.narrow_to_reach and profile.recuperacao_local and profile.fabrication_profile=='jlcpcb'))
    neck.setChecked(neck.isEnabled())
    push=QCheckBox("Deslocar trilhas e vias móveis em cascata")
    push.setChecked(True)
    layout.addWidget(neck)
    layout.addWidget(push)
    label=QLabel("As regras elétricas e os planos exclusivos são mantidos. Confira as correntes das redes e o DRC no EasyEDA antes de fabricar.")
    label.setWordWrap(True)
    layout.addWidget(label)
    buttons=QDialogButtonBox(QDialogButtonBox.Cancel)
    buttons.addButton("Iniciar recuperação",QDialogButtonBox.AcceptRole)
    buttons.accepted.connect(panel.accept)
    buttons.rejected.connect(panel.reject)
    layout.addWidget(buttons)
    panel.setMinimumWidth(465)
    if panel.exec()==QDialog.Accepted:
        start(host,minutes.value()*60,parallel=threads.value(),neck=neck.isChecked(),push=push.isChecked())


class Progress(QDialog):
    def __init__(self,host,seconds):
        super().__init__(host)
        self.host=host
        self.seconds=seconds
        self.setWindowTitle("Astra 41 · Recuperação intensiva")
        self.setWindowModality(Qt.WindowModal)
        self.setMinimumWidth(405)
        self.cancel=Event()
        self.messages=SimpleQueue()
        self.started=monotonic()
        self.finished40=False
        self.timer=QTimer(self)
        self.timer.timeout.connect(self.poll)
        layout=QVBoxLayout(self)
        self.total=QLabel()
        self.status=QLabel("Conferindo o cobre inicial…")
        self.status.setWordWrap(True)
        self.detail=QLabel()
        self.bar=QProgressBar()
        self.bar.setRange(0,seconds)
        self.stop=QPushButton("Parar e manter o último ganho")
        self.stop.clicked.connect(self.reject)
        for w in (self.total,self.status,self.bar,self.detail,self.stop):
            layout.addWidget(w)
        self.stats(host._ses_checkpoint[1])
        self.latest=host._ses_checkpoint

    def reject(self):
        if self.finished40:
            super().reject()
        else:
            self.cancel.set()
            self.stop.setEnabled(False)
            self.stop.setText("Concluindo a operação em curso…")

    def stats(self,res):
        s=res.stats
        self.total.setText(f"<b>{s['routed']} / {s['connections']} válidas</b> · "
                           f"{s['connections']-s['routed']} pendentes · {len(res.vias)} vias")

    def poll(self):
        elapsed=int(monotonic()-self.started)
        self.bar.setValue(min(elapsed,self.seconds))
        m,s=divmod(max(0,self.seconds-elapsed),60)
        self.detail.setText(f"Tempo restante {m:02}:{s:02}" if elapsed<self.seconds else "Encerrando e conferindo o resultado…")
        host=self.host
        while True:
            try:
                tag,payload=self.messages.get_nowait()
            except Empty:
                return
            if tag=='board':
                self.latest=payload
                self.stats(payload[1])
                host._ses_checkpoint=payload
                host.routed_design,host.result,host.routed_settings,host.want=payload
                host._showing_saved=False
                host._show(host.result)
            if tag=='event':
                e=payload
                stage=e['stage']
                if stage=='target':
                    title=f"{e['net']}  ·  {e['src']} → {e['dst']}  ·  {e['workers']} trab."
                    self.status.setText(f"Alvo {e['job']}  ·  {title}")
                    host.phase_label.setText(title)
                elif stage=='audit':
                    self.status.setText("Conferindo DRC, planos e contatos elétricos…")
                elif stage=='accepted':
                    host.say(f"Ganho confirmado em {e['net']} · +{e['gain']} · total {e['valid']}")
                elif stage=='window':
                    self.status.setText("Recalculando a topologia na região do alvo…")
            if tag in ('done','error'):
                self.finished40=True
                self.timer.stop()
                host._idle()
                host._intensive40=None
                if tag=='error':
                    host.say(payload)
                    host.phase_label.setText("Recuperação interrompida · confira o registro")
                else:
                    title=f"Recuperação {payload['reason']} · {payload['valid']}/{payload['total']} válidas · +{payload['gain']}"
                    host.phase_label.setText(title)
                    host.say(title)
                    host.time_label.setText(f"Recuperação em {elapsed//60} min {elapsed%60:02} s · verificação interna")
                self.accept()
                self.deleteLater()
                return


def _identity(file):
    if file.exists():
        s=file.stat()
        return s.st_mtime_ns,s.st_size


def start(host,seconds,*,parallel=3,neck=True,push=True,folder=None):
    if getattr(host,'_intensive40',None) or not host.act_recovery40.isEnabled():
        raise ValueError("Abra uma placa local com checkpoint validado e pendências.")
    source=host.dsn_path
    checkpoint=host._ses_checkpoint
    stamp=stamp_resume({},None,source,checkpoint[2])
    where=manual_file(source)
    revision=_identity(where)
    out=Path(folder) if folder else where.parent/'intensiva40'/datetime.now().strftime('%Y%m%d-%H%M%S-%f')
    out.mkdir(parents=True,exist_ok=False)
    host.say(f"Recuperação intensiva · registro em {out}")
    host.main_tabs.setCurrentWidget(host.view)
    dlg=Progress(host,seconds)
    host._intensive40=dlg
    messages=dlg.messages
    stop=dlg.cancel

    def work():
        try:
            with (out/'eventos.jsonl').open('x',encoding='utf8',buffering=1) as stream:
                final={}
                def emit(row):
                    row=dict(row,at=datetime.now().isoformat(timespec='seconds'))
                    stream.write(json.dumps(row,ensure_ascii=False)+'\n')
                    if row['stage']=='complete':
                        final.update(row)
                    messages.put(('event',row))
                def save(checked):
                    nonlocal revision
                    verify_resume(source,checked[2],stamp)
                    if revision!=_identity(where):
                        raise ValueError("Edição externa detectada. Preservada a revisão mais recente.")
                    store_manual(source,checked)
                    revision=_identity(where)
                    messages.put(('board',checked))
                intensive40.run(checkpoint,seconds,save,emit,stop.is_set,parallel=parallel,neck=neck,push=push)
                (out/'resumo.json').write_text(json.dumps(final,indent=2,ensure_ascii=False),encoding='utf8')
            messages.put(('done',final))
        except Exception:
            trace=traceback.format_exc()
            messages.put(('error',trace))
            (out/'erro.log').write_text(trace,encoding='utf8')

    dlg.open()
    dlg.adjustSize()
    corner=host.frameGeometry().topRight()
    dlg.move(corner.x()-dlg.width()-20,corner.y()+105)
    dlg.timer.start(350)
    Thread(target=work,name='Astra41-session',daemon=False).start()
    return dlg
