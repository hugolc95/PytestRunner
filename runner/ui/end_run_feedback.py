"""Keep end-of-run feedback immediate and the Qt event loop responsive."""

from __future__ import annotations

import time
import copy

from PySide6.QtCore import QTimer

from runner.domain.duration import format_duration
from runner.domain import history
from runner.domain.history import RunEntry
from runner.domain.models import failure_summary
from runner.services.finalize_service import RunArchiveWorker
from runner.ui.widgets import ErrorDialog


def install() -> None:
    """Install responsive end-of-run handling before MainWindow is created."""
    from runner.ui.main_window import MainWindow

    original_started = MainWindow._on_run_started
    original_outcome = MainWindow._on_outcome
    original_progress = MainWindow._on_progress

    def remember_run_for_archive(self, request) -> None:
        # Keep exactly what was launched.  Reading the complete tree again at
        # the end was both wrong for partial selections and expensive on very
        # large suites.
        self._archive_run_nodeids = tuple(request.nodeids)
        self._execution_not_run_count = 0
        self._execution_errors = False
        self._archive_request = request
        presentation = getattr(self, 'reader_atr', None)
        context = getattr(presentation, '_context', None)
        self._archive_reader_atrs = ({context[2]: presentation.text()}
            if context and getattr(presentation, 'state', '') == 'atr' else {})
        self._archive_statuses_by_reader = {}
        self._archive_executions_by_reader = {}
        self._archive_run_name = getattr(self, "_pending_run_name", "")
        profile = self._running_execution_profile
        self._archive_profile_name = profile.name if profile else ""
        self._archive_run_kind = "profile" if profile else "classic"
        self._archive_save_logs = profile.reports.save_complete_logs if profile else True
        self._archive_failed_by_reader = {
            reader.index: set() for reader in request.readers
        }
        original_started(self, request)

    def remember_outcome_for_archive(self, outcome) -> None:
        original_outcome(self, outcome)
        self._archive_statuses_by_reader.setdefault(outcome.reader_index, {})[outcome.nodeid] = outcome.status.name
        self._archive_executions_by_reader.setdefault(outcome.reader_index, []).append((outcome.nodeid, outcome.status.name))
        failures = getattr(self, "_archive_failed_by_reader", None)
        if failures is None:
            return
        bucket = failures.setdefault(outcome.reader_index, set())
        if outcome.status.is_bad:
            bucket.add(outcome.nodeid)
        else:
            # The latest final verdict wins if pytest reports a node more than
            # once (setup/retry/plugin behaviour).
            bucket.discard(outcome.nodeid)

    def progress_with_finalizing_state(self, done: int, total: int) -> None:
        original_progress(self, done, total)
        if total > 0 and done >= total and self.service.busy:
            self._set_status_live("Finalizing run…")

    def _archive_entries(self, rapports: list) -> tuple[tuple[RunEntry, str], ...]:
        """Snapshot only cheap, already-cached data on the GUI thread."""
        if self._run_id is None or self.workspace is None:
            return ()

        played = tuple(getattr(self, "_archive_run_nodeids", ()))
        failed_by_reader = getattr(self, "_archive_failed_by_reader", {})
        entries: list[tuple[RunEntry, str]] = []
        now = time.time()
        for report in rapports:
            from runner.ui.report_capture import capture_report
            analysis = capture_report(self, report)
            entry = history.RunEntry(
                id=self._run_id,
                timestamp=now,
                workspace=self.workspace.path,
                build_number=self._build_number,
                log_root=str(getattr(self, "_archive_log_root", None) or self.workspace.log_root),
                reader=report.reader.name,
                duration=report.duration,
                exit_code=report.exit_code,
                counts={status.name: count for status, count in report.counts.items()},
                nodeids=played,
                test_statuses=dict(getattr(self, '_archive_statuses_by_reader', {}).get(report.reader.index, {})),
                executions=tuple(getattr(self, '_archive_executions_by_reader', {}).get(report.reader.index, ())),
                failed_nodeids=tuple(sorted(
                    failed_by_reader.get(report.reader.index, ()))),
                junit_path=report.junit_path,
                run_kind=getattr(self, "_archive_run_kind", "unknown"),
                profile_name=getattr(self, "_archive_profile_name", ""),
                run_name=getattr(self, "_archive_run_name", ""),
                replay_profile=copy.deepcopy(getattr(self, "_archive_replay_profile", None)),
                analysis_data=analysis,
                campaign_coverage=analysis.get('coverage', {}),
                collection_errors=copy.deepcopy(getattr(self, '_run_collection_errors', {})),
            )
            entries.append((entry, report.output if getattr(self, "_archive_save_logs", True) else ""))
        return tuple(entries)

    def finish_with_background_archive(self, rapports: list) -> None:
        self._show_failure_actions(rapports)
        self._elapsed.stop()
        self.progress.setVisible(False)
        self.remaining_pill.setVisible(False)

        cancelled = any(r.cancelled for r in rapports)
        counts = {}
        for rapport in rapports:
            for status, count in rapport.counts.items():
                counts[status] = counts.get(status, 0) + count
        failures = failure_summary(counts)
        # Erreurs qui ne sont le verdict d'aucun test : test supprime depuis la
        # collecte, interpreteur introuvable, conftest casse... pytest n'a
        # alors rien rapporte, et sans elles le run finissait sur "All tests
        # passed", sans un mot.
        global_errors = [
            f"{r.reader.name or 'Test interpreter'}\n{issue}"
            for r in rapports if not r.cancelled for issue in r.issues
        ]
        self._execution_errors = bool(global_errors)
        self._execution_not_run_count = (sum(len(r.not_run) for r in rapports)
            if self._running_execution_profile is None else 0)
        if cancelled:
            summary = "Run stopped"
        elif global_errors:
            summary = "Execution completed with errors"
        elif failures:
            summary = failures
        else:
            summary = "All tests passed"

        from runner.domain.collection_state import summary as collection_summary
        collection = collection_summary(getattr(self, '_run_collection_errors', {}))
        if collection:
            summary = ('Executed tests passed' if summary == 'All tests passed' else summary)
            summary += ' · Collection incomplete · ' + collection

        from runner.ui.campaign_archive import result as campaign_result
        from runner.domain.campaign_coverage import summary as coverage_summary
        incomplete = coverage_summary([campaign_result(self, r.reader.index) for r in rapports])
        if incomplete:
            summary = ('Executed tests passed · ' if summary == 'All tests passed' else summary + ' · ') + incomplete
        if self._execution_not_run_count:
            summary += f' · Run incomplete · {self._execution_not_run_count} not executed'

        self._set_status_idle(f"{summary} · {format_duration(self._seconds, precision=0)}")
        self.elapsed_label.clear()
        if not cancelled:
            self._notifier_fin_de_run(summary)
        if global_errors:
            # Apres la fin de cette methode : la boite est modale, et l'archivage
            # et la remise a zero des actions ne doivent pas attendre sa fermeture.
            texte = "\n\n".join(dict.fromkeys(global_errors))
            QTimer.singleShot(0, lambda: ErrorDialog.show_diagnostics(
                self, "Execution error", texte, self.results.show_output))

        entries = _archive_entries(self, rapports)
        self._running_execution_profile = None
        self._run_id = None
        self._build_number = None
        self._archive_run_nodeids = ()
        self._archive_failed_by_reader = {}

        def finish_lightweight_bookkeeping() -> None:
            if not self.service.busy:
                self.results.refresh_logs()
            self._update_actions()

        if not entries:
            QTimer.singleShot(0, finish_lightweight_bookkeeping)
            return

        worker = RunArchiveWorker(
            self.history.racine, self.history.max_entrees, entries, self)
        workers = getattr(self, '_archive_workers', None)
        if workers is None:
            workers = self._archive_workers = []
        workers.append(worker)
        self._archive_worker = worker
        archive_id = entries[0][0].id
        self.history.pending_archives.add(archive_id)

        def archive_done(ok: bool, detail: str) -> None:
            self.history.reload()
            # La page Qualification suit les runs sans action : elle se met a
            # jour des que l'archive est ecrite, si elle est affichee.
            host = getattr(self, '_run_host', None) or self
            page = getattr(host, 'qualification_page', None)
            if page is not None:
                page.history_changed()
            workers.remove(worker)
            self._archive_worker = workers[-1] if workers else None
            self.history.pending_archives.discard(archive_id)
            if not ok:
                # Signaler la perte sans remplacer le statut du run suivant
                # ni bloquer l'interface pendant une nouvelle execution.
                from PySide6.QtWidgets import QMessageBox
                from PySide6.QtCore import Qt
                dialog = QMessageBox(QMessageBox.Warning, 'Results could not be fully saved',
                    'The run finished, but its history could not be fully saved.'
                    + (f'\n{detail}' if detail else ''), QMessageBox.Ok, self)
                dialog.setAttribute(Qt.WA_DeleteOnClose)
                dialog.show()
            # Une ancienne sauvegarde peut finir pendant le run suivant : ne
            # jamais rafraichir ses logs ni changer son statut ou sa selection.
            self._update_actions()
            worker.deleteLater()

        self._archive_done_slot = archive_done
        worker.done.connect(archive_done)
        worker.start()
        QTimer.singleShot(0, finish_lightweight_bookkeeping)

    MainWindow._on_run_started = remember_run_for_archive
    MainWindow._on_outcome = remember_outcome_for_archive
    MainWindow._on_progress = progress_with_finalizing_state
    MainWindow._on_run_finished = finish_with_background_archive
