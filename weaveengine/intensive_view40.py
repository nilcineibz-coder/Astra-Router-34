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
from weaveengine import intensive40, saved_checkpoint
from weaveengine.completion_source41 import can_recover_copper, is_dsn, require_dsn_identity, supports_completion
from weaveengine.manual_session30 import manual_file, store_manual
from weaveengine.resume import stamp_resume, verify_resume


DSN_NOTE = ("DSN recovery checks connectivity using available copper. Reserving a layer does not create a plane. Nets declared as planes are excluded from recovery.")


def can_recover(source, checkpoint):
    """Use the accepted revision's rules, not the next run's configuration."""
    if not checkpoint:
        return False
    _, result, settings, _ = checkpoint
    stats = result.stats
    return bool(supports_completion(source, settings)
                and result.board.native_easyeda == bool(getattr(source, "uid", None))
                and not result.violations and not result.native_proof and not stats.get("native_validation_required")
                and not stats.get("memory_safety") and not stats.get("resource_limited")
                and stats.get("final_drc_ok") and stats.get("final_accepted")
                and stats.get("routed", 0) < stats.get("connections", 0)
                and can_recover_copper(result))


def configure(host):
    panel=QDialog(host)
    panel.setWindowTitle("Astra 41 · Intensive recovery")
    layout=QVBoxLayout(panel)
    stats=host.result.stats
    layout.addWidget(QLabel(f"<b>{stats['routed']} of {stats['connections']} connections</b> · {stats['connections'] - stats['routed']} open"))
    explanation=QLabel("Astra attempts one connection at a time and saves only validated gains that preserve previous contacts. The result is separate from the automatic checkpoint. A validation already in progress may finish after the time limit.")
    explanation.setWordWrap(True)
    layout.addWidget(explanation)
    form=QFormLayout()
    minutes=QSpinBox()
    minutes.setRange(1,1440)
    minutes.setSuffix(" min")
    minutes.setValue(host.settings.completude_minutos)
    threads=QSpinBox()
    threads.setRange(1,3)
    threads.setValue(min(3,max(1,host._ses_checkpoint[2].workers)))
    form.addRow("Time limit",minutes)
    form.addRow("Workers on the same target",threads)
    layout.addLayout(form)
    neck=QCheckBox("Use short escapes at permitted widths")
    profile=host._ses_checkpoint[2]
    dsn=is_dsn(host.dsn_path)
    neck.setEnabled(bool(not dsn and profile.narrow_to_reach and profile.recuperacao_local and profile.fabrication_profile=='jlcpcb'))
    neck.setChecked(neck.isEnabled())
    push=QCheckBox("Push movable traces and vias in a cascade")
    push.setChecked(True)
    layout.addWidget(neck)
    layout.addWidget(push)
    label=QLabel((DSN_NOTE + " Local neck-down is disabled. After importing the SES file, check the planes and run the DRC in the original editor.")
                 if dsn else "Electrical rules and exclusive planes are preserved. Check net currents and run the DRC in EasyEDA before fabrication.")
    label.setWordWrap(True)
    layout.addWidget(label)
    buttons=QDialogButtonBox(QDialogButtonBox.Cancel)
    buttons.addButton("Start recovery",QDialogButtonBox.AcceptRole)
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
        self.setWindowTitle("Astra 41 · Intensive recovery")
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
        self.status=QLabel("Checking initial copper…")
        self.status.setWordWrap(True)
        self.detail=QLabel()
        self.bar=QProgressBar()
        self.bar.setRange(0,seconds)
        self.stop=QPushButton("Stop and keep the latest gain")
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
            self.stop.setText("Finishing the current operation…")

    def stats(self,res):
        s=res.stats
        self.total.setText(f"<b>{s['routed']} / {s['connections']} valid</b> · {s['connections'] - s['routed']} open · {len(res.vias)} vias")

    def poll(self):
        elapsed=int(monotonic()-self.started)
        self.bar.setValue(min(elapsed,self.seconds))
        m,s=divmod(max(0,self.seconds-elapsed),60)
        self.detail.setText(f'Time left {m:02}:{s:02}' if elapsed<self.seconds else "Finishing and checking the result…")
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
                    title=f"{e['net']}  ·  {e['src']} → {e['dst']}  ·  {e['workers']} workers"
                    self.status.setText(f"Target {e['job']}  ·  {title}")
                    host.phase_label.setText(title)
                elif stage=='audit':
                    self.status.setText("Checking the SES file for DRC violations and electrical contacts…" if is_dsn(host.dsn_path)
                                        else "Checking design rules, planes and electrical contacts…")
                elif stage=='accepted':
                    host.say(f"Gain confirmed on {e['net']} · +{e['gain']} · total {e['valid']}")
                elif stage=='window':
                    self.status.setText("Recalculating topology around the target…")
            if tag in ('done','error'):
                self.finished40=True
                self.timer.stop()
                host._idle()
                host._intensive40=None
                if tag=='error':
                    host.say(payload)
                    host.phase_label.setText("Recovery interrupted · check the log")
                else:
                    reason = {"esgotado": "out of options", "concluido": "complete",
                              "parada": "stopped", "tempo": "time limit reached"}.get(payload["reason"], payload["reason"])
                    title=f"Recovery {reason} · {payload['valid']}/{payload['total']} valid · +{payload['gain']}"
                    host.phase_label.setText(title)
                    host.say(title)
                    host.time_label.setText(f'Recovery in {elapsed // 60} min {elapsed % 60:02} s · internal check')
                self.accept()
                self.deleteLater()
                return


def _identity(file):
    try:
        s=file.stat()
    except FileNotFoundError:
        return None
    return s.st_mtime_ns,s.st_size,s.st_ino


def _generation(db, where):
    row = db.execute("SELECT owner, bundle FROM current WHERE id=1").fetchone()
    return row, _identity(where)


def start(host,seconds,*,parallel=3,neck=True,push=True,folder=None):
    if (getattr(host,'_intensive40',None) or not host.act_recovery40.isEnabled()
            or not can_recover(host.dsn_path,host._ses_checkpoint)):
        raise ValueError("Open a local board with a validated checkpoint and open connections.")
    source=host.dsn_path
    checkpoint=host._ses_checkpoint
    stamp=stamp_resume({},None,source,checkpoint[2])
    if is_dsn(source):
        require_dsn_identity(getattr(host,"_dsn_identity",None), stamp)
        neck=False
    where=manual_file(source)
    with saved_checkpoint._locked(where.parent) as db:
        revision=_generation(db, where)
    out=Path(folder) if folder else where.parent/'intensiva40'/datetime.now().strftime('%Y%m%d-%H%M%S-%f')
    out.mkdir(parents=True,exist_ok=False)
    host.say(f'Intensive recovery · log saved in {out}')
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
                    with saved_checkpoint._locked(where.parent) as db:
                        verify_resume(source,checked[2],stamp)
                        if revision != _generation(db, where):
                            raise ValueError("External edit detected. Kept the latest revision.")
                        store_manual(source,checked)
                        revision=_generation(db, where)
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
