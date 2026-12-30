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
        self.act_manual.setText("Manual control")
        self.act_manual.setToolTip("Draw, move and lock traces, insert vias and check clearances. Ctrl+M")
        if edited:
            if is_native:
                self.act_route.setText("Continue automatic routing")
                self.act_route.setToolTip("Preserves all copper in a new copy and rebuilds the map to route the remaining connections.")
            else:
                # Recovery detaches the old search journal. Replaying that topology
                # would discard the copper added by the validated DSN recovery.
                self.act_route.setEnabled(False)
                self.act_route.setText("Resume")
                self.act_route.setToolTip("Export the SES file or use Intensive recovery for the remaining connections.")
            self.act_organize.setEnabled(False)
            s = self.result.stats
            self.stats["showing"].setText("Manual edit validated" if is_native else "DSN recovery validated")
            self.pass_label.setText("Manual control" if is_native else "Completion mode")
            self.phase_label.setText(f"{s['routed']}/{s['connections']} connections · internal DRC")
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
                self, "Share with OpenCode",
                "Create a local copy of the last validated checkpoint in the MCP catalog? Astra does not send the board to a provider. When you query this data in OpenCode, responses may be sent to the selected model.",
                QMessageBox.Yes | QMessageBox.Cancel, QMessageBox.Cancel) != QMessageBox.Yes:
            return
        self._editing = True
        try:
            src, snapshot = self.dsn_path, self._ses_checkpoint
            info = wait_for(self, "Checking the copy for the local OpenCode catalog…",
                            lambda: Workspace(root).offer(src, snapshot))
            message = ("Copy available in the Astra 41 MCP catalog. Use this identifier with the abrir tool.\n\n" + info["board"])
            self.say(message)
            if self.interactive:
                dialog = QMessageBox(QMessageBox.Information, "OpenCode catalog", message, QMessageBox.Ok, self)
                dialog.setTextInteractionFlags(Qt.TextSelectableByMouse | Qt.TextSelectableByKeyboard)
                dialog.exec()
        except Exception as exc:
            self._manual_warning(f'Could not add the board to the catalog — {exc}')
        finally:
            self._editing = False

    def _after_manual_stop(self):
        if not self._pending_editor or self._route_close_pending:
            return
        self._pending_editor = False
        if self._ses_checkpoint is None:
            self.say("The run stopped without a validated batch. Editing did not start.")
            return
        # The worker has exited the validation phase. Show exactly the accepted
        # geometry, never a speculative progress frame or rejected final object.
        self.routed_design, self.result, self.routed_settings, self.want = self._ses_checkpoint
        self._idle()
        self.control_manual()

    def _manual_warning(self, message):
        self.say(message)
        if self.interactive:
            QMessageBox.warning(self, "Manual control", message)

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
            self._manual_warning("The displayed board has not been validated. Select a checkpoint before editing.")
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
            self._manual_warning("Settings have changed. Reopen the checkpoint with its saved rules or start another search before editing.")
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

            initial, editor, identity, prior = wait_for(self, "Identifying open connections and editable copper…", prepare)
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
                    return False, "Incorrect editing session."
                if validated_revision != editor.revision or latest is None:
                    latest = None
                    revision = editor.revision
                    latest = wait_for(dialog, "Checking clearances, contacts and plane connectivity…", audit)
                    validated_revision = revision
                if validated_revision != editor.revision:
                    raise ValueError("The geometry changed during validation. Check again.")
                verify_resume(source, initial[2], identity)
                stats = latest[1].stats
                dialog.set_guides(latest[1])
                return True, (f"Internal DRC passed · {stats['routed']}/{stats['connections']} connections · {stats['vias']} vias · refill the planes and rerun the DRC in EasyEDA.")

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
                self.say("Edit saved separately from the search checkpoint. Reopen this board to continue.")
            except Exception as exc:
                self._manual_warning(f'Changes are in memory. Export a copy before closing. Save failed — {exc}')
            self.say("Check components, differential pairs and copper fill in EasyEDA's DRC.")
        except Exception as exc:
            import traceback
            self.say(traceback.format_exc())
            self._manual_warning(f'Manual control failed — {exc}')
        finally:
            if dialog is not None:
                dialog.deleteLater()
            self._editing = False

    def _route_after_manual(self):
        from weaveengine.manual_session30 import new_source
        if self.interactive and QMessageBox.question(
                self, "Continue from the edited board",
                "Astra will create a new project copy with all current copper fixed. The search will rebuild the map to route the remaining connections. You can reopen the previous board for further editing. Continue?",
                QMessageBox.Yes | QMessageBox.Cancel, QMessageBox.Cancel) != QMessageBox.Yes:
            return
        try:
            source = wait_for(self, "Checking the copper and preparing to continue on a new board…",
                              lambda: new_source(self.dsn_path, self._ses_checkpoint, self.settings))
            if self.open(source):
                self.say(f'New input with copper preserved · {source}')
                self.route()
        except Exception as exc:
            self._manual_warning(f'Could not resume routing — {exc}')
