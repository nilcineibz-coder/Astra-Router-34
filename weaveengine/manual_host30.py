"""Desktop bindings for the editable, electrically checked copy."""
from concurrent.futures import ThreadPoolExecutor

from PySide6.QtCore import QEventLoop, QTimer, Qt
from PySide6.QtWidgets import QDialog, QMessageBox, QProgressDialog


def wait_for(parent, message, task):
    """Wait for a worker with a modal, responsive progress indicator."""
    if not getattr(parent, "interactive", True):
        return task()
    popup = QProgressDialog(message, "", 0, 0, parent)
    popup.setWindowTitle("Astra 41")
    popup.setMinimumDuration(0)
    popup.setCancelButton(None)
    popup.setWindowModality(Qt.ApplicationModal)
    popup.setWindowFlags(Qt.Dialog | Qt.CustomizeWindowHint | Qt.WindowTitleHint)
    popup.setMinimumWidth(415)
    loop = QEventLoop()
    timer = QTimer(popup)
    try:
        with ThreadPoolExecutor(max_workers=1, thread_name_prefix="manual30") as pool:
            future = pool.submit(task)
            timer.timeout.connect(lambda: loop.quit() if future.done() else None)
            timer.start(60)
            popup.show()
            loop.exec()
            return future.result()
    finally:
        timer.stop()
        popup.hide()
        popup.deleteLater()


class ManualHost:
    def _manual_idle(self):
        is_native = bool(getattr(self.dsn_path, "uid", None))
        edited = getattr(self.result, "stats", {}).get("manual30")
        self.act_manual.setEnabled(is_native and self.native_job is None)
        self.act_mcp.setEnabled(self.native_job is None)
        self.act_manual.setText("Controle manual")
        self.act_manual.setToolTip("Desenhe, mova e fixe trilhas, insira vias e confira as folgas. Ctrl+M")
        if edited:
            self.act_route.setText("Continuar automático")
            self.act_route.setToolTip("Preserva todo o cobre em uma nova cópia e reconstrói o mapa para buscar as pendências.")
            self.act_organize.setEnabled(False)
            s = self.result.stats
            self.stats["showing"].setText("Edição manual validada")
            self.pass_label.setText("Controle manual")
            self.phase_label.setText(f"{s['routed']}/{s['connections']} ligações · DRC interno")
            self.progress.setValue(round(1000*s['completion']))
            self.time_label.clear()
            self.stats["changed"].setText("—")
            if s.get('dfm'):
                self.configuration.show_dfm_report(s["dfm"])

    def offer_mcp(self):
        if (self._editing or self._ses_checkpoint is None or self.native_job is not None or
                self._route_close_pending or (self.job is not None and self.job.running())):
            return
        from pathlib import Path
        from weaveengine.mcp_workspace30 import Workspace
        root = Path(__file__).resolve().parent.parent
        if self.interactive and QMessageBox.question(
                self, "Disponibilizar ao OpenCode",
                "Criar uma cópia local do último checkpoint validado no catálogo MCP? "
                "O Astra não envia a placa a um provedor. Ao consultar esses dados no OpenCode, "
                "as respostas podem ser enviadas ao modelo selecionado.",
                QMessageBox.Yes | QMessageBox.Cancel, QMessageBox.Cancel) != QMessageBox.Yes:
            return
        self._editing = True
        try:
            src, snapshot = self.dsn_path, self._ses_checkpoint
            info = wait_for(self, "Verificando a cópia para o catálogo local do OpenCode…",
                            lambda: Workspace(root).offer(src, snapshot))
            message = ("Cópia disponível no catálogo MCP da versão 37. "
                       "Use este identificador com a ferramenta abrir.\n\n" + info["board"])
            self.say(message)
            if self.interactive:
                dialog = QMessageBox(QMessageBox.Information, "Catálogo do OpenCode", message, QMessageBox.Ok, self)
                dialog.setTextInteractionFlags(Qt.TextSelectableByMouse | Qt.TextSelectableByKeyboard)
                dialog.exec()
        except Exception as exc:
            self._manual_warning(f"Não foi possível disponibilizar a placa no catálogo — {exc}")
        finally:
            self._editing = False

    def _after_manual_stop(self):
        if not self._pending_editor or self._route_close_pending:
            return
        self._pending_editor = False
        if self._ses_checkpoint is None:
            self.say("A execução parou sem um lote validado. A edição não foi iniciada.")
            return
        # The worker has exited the validation phase. Show exactly the accepted
        # geometry, never a speculative progress frame or rejected final object.
        self.routed_design, self.result, self.routed_settings, self.want = self._ses_checkpoint
        self._idle()
        self.control_manual()

    def _manual_warning(self, message):
        self.say(message)
        if self.interactive:
            QMessageBox.warning(self, "Controle manual", message)

    def control_manual(self):
        # A navigation request belongs to the current revision only. Never
        # replay it when a later manual session opens another board.
        focus = self.__dict__.pop("_manual_focus36", None)
        if (self._editing or self._route_close_pending or self.native_job is not None
                or not getattr(self.dsn_path, "uid", None)):
            return
        if self.job is not None and self.job.running():
            if self._pending_editor:
                return
            self._pending_editor = True
            self.act_manual.setEnabled(False)
            self.stop()
            if self.job is None:
                QTimer.singleShot(0, self._after_manual_stop)
            return
        if self._ses_checkpoint is None and self.result is not None:
            self._manual_warning("A placa exibida não foi validada. Selecione um checkpoint antes de editar.")
            return
        if self._ses_checkpoint is None:
            if not self.configuration.validate_configuration():
                self.main_tabs.setCurrentWidget(self.configuration)
                return
            if self.configuration.settings() != self.settings and not self.save_project_configuration(self.configuration.settings()):
                return
        from weaveengine.resume import compatible_settings
        if (self._ses_checkpoint is not None and
                compatible_settings(self.settings) != compatible_settings(self._ses_checkpoint[2])):
            self._manual_warning("As configurações mudaram. Reabra o checkpoint com as regras salvas ou inicie outra busca antes de editar.")
            return
        self._editing = True
        dialog = None
        try:
            from weaveengine.manual30 import ManualEditor
            from weaveengine.manual_session30 import input_checkpoint, validate, _partitions, store_manual
            from weaveengine.manual_view30 import ManualDialog
            from weaveengine.resume import stamp_resume, verify_resume
            source = self.dsn_path

            def prepare():
                checkpoint = input_checkpoint(source, self.settings, self._ses_checkpoint)
                editor = ManualEditor(*checkpoint)
                previous = checkpoint[1].stats
                saved = previous.get("checkpoint_pad_groups") if previous.get("manual30") else None
                prior = None if saved is not None else _partitions(checkpoint[1])
                editor.prepare_origins(saved if saved is not None else prior)
                return checkpoint, editor, stamp_resume({}, None, source, checkpoint[2]), prior

            initial, editor, identity, prior = wait_for(self, "Identificando as ligações pendentes e o cobre editável…", prepare)
            latest = None
            validated_revision = None

            def audit():
                nonlocal prior
                if prior is None:
                    prior = _partitions(initial[1])
                verify_resume(source, initial[2], identity)
                return validate(initial, editor.result, editor.deleted_nets, prior)

            def check(active):
                nonlocal latest, validated_revision
                if editor is not active:
                    return False, "Sessão de edição incorreta."
                if validated_revision != editor.revision or latest is None:
                    latest = None
                    revision = editor.revision
                    latest = wait_for(dialog, "Verificando folgas, contatos e conectividade dos planos…", audit)
                    validated_revision = revision
                if validated_revision != editor.revision:
                    raise ValueError("A geometria mudou durante a verificação. Confira novamente.")
                verify_resume(source, initial[2], identity)
                stats = latest[1].stats
                dialog.set_guides(latest[1])
                return True, (f"DRC interno aprovado · {stats['routed']}/{stats['connections']} ligações"
                              f" · {stats['vias']} vias · refaça os planos e o DRC no EasyEDA.")

            dialog = ManualDialog(editor, self, check)
            if focus:
                dialog.request_focus36(focus)
            if (dialog.exec() != QDialog.Accepted or latest is None or not editor.dirty
                    or validated_revision != editor.revision):
                return
            verify_resume(source, initial[2], identity)
            self._ses_checkpoint = latest
            self.routed_design, self.result, self.routed_settings, self.want = latest
            self._showing_saved = False
            self.main_tabs.setCurrentWidget(self.view)
            self._idle()
            try:
                store_manual(source, latest)
                self.say("Edição guardada separadamente do checkpoint da busca. Reabra esta mesma placa para continuar.")
            except Exception as exc:
                self._manual_warning(f"A edição está na memória. Exporte uma cópia antes de sair. Falha de gravação — {exc}")
            self.say("Confira componentes, pares diferenciais e o preenchimento no DRC do EasyEDA.")
        except Exception as exc:
            import traceback
            self.say(traceback.format_exc())
            self._manual_warning(f"Falha no controle manual — {exc}")
        finally:
            if dialog is not None:
                dialog.deleteLater()
            self._editing = False

    def _route_after_manual(self):
        from weaveengine.manual_session30 import new_source
        if self.interactive and QMessageBox.question(
                self, "Continuar a partir da edição",
                "O Astra criará uma nova cópia do projeto com todo o cobre atual fixo. "
                "A busca vai reconstruir o mapa para completar as pendências. "
                "Você poderá reabrir a placa anterior para editar novamente. Continuar?",
                QMessageBox.Yes | QMessageBox.Cancel, QMessageBox.Cancel) != QMessageBox.Yes:
            return
        try:
            source = wait_for(self, "Conferindo o cobre e preparando a continuação em uma nova placa…",
                              lambda: new_source(self.dsn_path, self._ses_checkpoint, self.settings))
            if self.open(source):
                self.say(f"Nova origem com cobre preservado · {source}")
                self.route()
        except Exception as exc:
            self._manual_warning(f"Não foi possível iniciar a continuação — {exc}")
