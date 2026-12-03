"""Export du tree principal sans changer sa selection ni son affichage."""
from datetime import datetime
from hashlib import sha256
from pathlib import Path
import re
from weakref import ref

from PySide6.QtCore import QObject, Qt, QUrl, Signal, QTimer
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QDialog, QFileDialog, QMessageBox
from shiboken6 import isValid

from runner.domain.disabled_tests import workspace_key
from runner.domain.models import Reader, Status
from runner.domain.report_timing import valid_duration
from runner.domain.tree_results_export import TreeExportRow, TreeResult, TreeSnapshot
from runner.services.tree_results_service import QualificationReportWorker, TreeResultsExportWorker


def snapshot_tree(window):
    model = window.model
    readers = model.readers or (Reader('', 0),)
    rows = []
    def visit(row, parents=()):
        path = parents + (row.node.name,)
        results = []
        if row.node.nodeid:
            for reader in readers:
                status = model.status_for(row, reader.index)
                # PENDING n'est pas un verdict NOT_RUN : aucun resultat connu.
                if not status.is_final:
                    results.append(TreeResult())
                    continue
                previous = model.is_previous(row, reader.index)
                meta = model.result_source(row.node.nodeid, reader.index)
                saved = model._retained.get(row.node.nodeid, {}).get(reader.index, {})
                seconds = saved.get('duration') if previous else model._durations.get(row.node.nodeid, {}).get(reader.index)
                reason = saved.get('reason', '') if previous else model._not_run.get((row.node.nodeid, reader.index), '')
                results.append(TreeResult(status, str(meta.get('run_id') or ''), str(meta.get('at') or ''),
                    str(meta.get('config') or ''), previous, seconds if valid_duration(seconds) else None, str(reason)))
        rows.append(TreeExportRow(row.node.name, row.node.kind.value, len(parents), ' / '.join(path),
                                  row.node.nodeid, tuple(results), row.node.collection_error))
        for child in row.children:
            visit(child, path)
    for root in model._roots:
        visit(root)
    return TreeSnapshot(window.workspace.path, tuple(readers), tuple(rows),
                        datetime.now().astimezone().isoformat(timespec='seconds'))


class TreeResultsExporter(QObject):
    busy_changed = Signal()

    def __init__(self, host):
        super().__init__(host)
        self.host = host
        self.worker = None
        self.confirmation = None
        self.origin = None
        self.status = ''
        self.report_location = ('', '')
        self._preparing_reruns = False

    def available(self, window):
        return bool(self.worker is None and not self._preparing_reruns and window.workspace and window.model._by_nodeid
                    and not window.service.busy and window._stress_worker is None
                    and not window._collecting and not window.profile_tree_button.isChecked()
                    and not (window.run_tabs and window.run_tabs.is_locked(window)))

    def export(self, window):
        if not self.available(window):
            return
        destination, _ = QFileDialog.getSaveFileName(window, 'Export all tree results to Excel',
            f'pytest_tree_results_{datetime.now():%Y%m%d_%H%M%S}.xlsx', 'Excel workbook (*.xlsx)')
        if not destination:
            return
        if not self.available(window):
            window.status_label.setText('Wait for collection or execution to finish, then export again.')
            return
        if not destination.lower().endswith('.xlsx'):
            destination += '.xlsx'
            if Path(destination).exists() and QMessageBox.question(window, 'Replace workbook?',
                    f'A workbook already exists at:\n{destination}\nReplace it?',
                    QMessageBox.Yes | QMessageBox.No, QMessageBox.No) != QMessageBox.Yes:
                return
        # Capturer sur le fil UI avant tout travail disque. Le thread reste
        # rattache a l'hote : fermer l'onglet ne detruit pas son export.
        snapshot = snapshot_tree(window)
        worker = TreeResultsExportWorker(Path(destination), snapshot, window.history.entries(), self.host)
        self.launch(window, worker, 'Exporting tree results to Excel…')

    # -- Rapport de qualification -------------------------------------------

    def report_key(self, window):
        return 'qualification_report/' + sha256(workspace_key(window.workspace.path).encode()).hexdigest()

    def environment(self, window):
        """Empreinte du YAML courant, lu comme au lancement d'un run."""
        from runner.domain.qualification_report import fingerprint
        path = window.workspace.config_path
        if not path:
            return ''
        try:
            return fingerprint(Path(path).read_text(encoding='utf-8-sig'))
        except (OSError, UnicodeError):
            return ''

    def qualification(self, window):
        self.open_qualification(window, update=False)

    def update_qualification(self, window):
        self.open_qualification(window, update=True)

    def open_qualification(self, window, update):
        if not self.available(window):
            return
        from runner.domain import qualification_report as q
        from runner.ui.qualification_dialog import QualificationDialog
        workspace = window.workspace.path
        yaml = self.environment(window)
        entries = tuple(window.history.entries())
        settings = getattr(self.host, 'settings', None)
        last = str(settings.value(self.report_key(window), '') or '') if settings is not None else ''
        options = dict(entries=entries, workspace=workspace, yaml=yaml, nodeids=window.model.nodeids())
        available = q.readers_with_runs(entries, workspace)
        if update:
            destination, _ = QFileDialog.getOpenFileName(window, 'Update qualification report', last,
                                                         'Excel workbook (*.xlsx)')
            if not destination:
                return
            try:
                info = q.read_report(destination)
                q.check_scope(info, workspace)
            except (OSError, ValueError, KeyError) as exc:
                QMessageBox.warning(window, 'Cannot update this report', str(exc))
                return
            # Le rapport garde le YAML de sa qualification, meme si le YAML courant a change.
            # D'autres lecteurs de l'historique peuvent y etre ajoutes.
            readers = tuple(dict.fromkeys([*info.readers, *available, *(r.name for r in window.workspace.readers)]))
            options.update(readers=readers, checked=info.readers, current=info.readers[0], version=info.version,
                           yaml=info.yaml, included=info.included, known=info.known, update=True, level=info.level,
                           yaml_label='YAML of this report' if info.yaml == yaml
                           else 'YAML of this report (not the current one)')
        else:
            if not available:
                QMessageBox.information(window, 'No archived run',
                    'No archived run belongs to this project yet. Run tests, then create the report.')
                return
            # Par defaut, les lecteurs du run courant qui ont deja des runs archives.
            checked = [reader.name for reader in window.model.readers if reader.name in available] or [available[0]]
            readers = tuple(dict.fromkeys([*available, *(r.name for r in window.workspace.readers)]))
            options.update(readers=readers, checked=checked, current=checked[0], yaml_label='Current YAML')
        dialog = QualificationDialog(window, **options)
        try:
            result = dialog.exec()
            if result == QualificationDialog.PREPARE_RERUN:
                if not self.available(window) or window.workspace.path != workspace:
                    window.status_label.setText('The workspace changed or is busy. Reopen qualification to prepare a run.')
                    return
                self.prepare_qualification_runs(window, dialog.rerun_request, dialog.version.text().strip())
                return
            if result != QDialog.Accepted:
                return
            runs, version, level = dialog.selection(), dialog.version.text().strip(), dialog.selected_level()
            readers, known = tuple(runs), dialog.known()
        finally:
            dialog.deleteLater()
        if not update:
            folder = Path(last).parent if last else Path()
            label = readers[0] if len(readers) == 1 else f'{len(readers)}_readers'
            name = re.sub(r'[^A-Za-z0-9._-]+', '_', f'qualification_{version or "version"}_{label or "reader"}')
            destination, _ = QFileDialog.getSaveFileName(window, 'Save qualification report',
                str(folder / f'{name}.xlsx'), 'Excel workbook (*.xlsx)')
            if not destination:
                return
            if not destination.lower().endswith('.xlsx'):
                destination += '.xlsx'
        if not self.available(window) or window.workspace.path != workspace:
            window.status_label.setText('Wait for collection or execution to finish, then try again.')
            return
        # Les runs deja connus du rapport restent connus, meme purges de l'historique.
        previous = options.get('known') or {}
        known = {reader: tuple(dict.fromkeys([*previous.get(reader, ()), *ids])) for reader, ids in known.items()}
        report = dict(workspace=workspace, yaml=options['yaml'], readers=readers, version=version,
                      nodeids=window.model.nodeids(), runs=runs, known=known, level=level)
        worker = QualificationReportWorker(Path(destination), report, self.host)
        self.report_location = (self.report_key(window), str(destination))
        self.launch(window, worker, 'Writing qualification report…')

    def prepare_qualification_runs(self, window, drafts, version=''):
        """Nouveaux brouillons : YAML archive isole, lecteur et cas exacts.

        Aucune execution et aucune modification du run d'origine. Une reprise
        avec plusieurs YAML produit un brouillon par configuration, explicitement.
        """
        from copy import deepcopy
        from dataclasses import replace
        from runner.domain.execution import Collection
        from runner.domain.workspace import Workspace
        if not drafts or self._preparing_reruns:
            return
        workspace = deepcopy(window.workspace)
        nodeids = tuple(window.model._by_nodeid)
        collected = set(nodeids)
        if any(nodeid not in collected for draft in drafts for nodeid in draft.nodeids):
            QMessageBox.warning(window, 'Collection changed',
                                'Some selected cases are no longer collected. Reopen qualification before preparing a run.')
            return
        markers = deepcopy(window._markers_by_nodeid)
        errors = deepcopy(getattr(window, '_collection_errors', {}))
        controller = window.run_tabs
        if controller is None:
            QMessageBox.warning(window, 'Cannot prepare re-run', 'Open a run tab before preparing a re-run.')
            return
        declared = {r.name for r in workspace.readers}
        missing = {draft.reader for draft in drafts if draft.reader and draft.reader not in declared}
        if missing:
            QMessageBox.warning(window, 'Reader unavailable',
                                'These readers are not configured in this workspace: ' + ', '.join(sorted(missing)))
            return
        self._preparing_reruns = True
        self.busy_changed.emit()
        pending = list(drafts)
        window.status_label.setText('Preparing qualification re-run…')

        def finish():
            self._preparing_reruns = False
            self.busy_changed.emit()

        def step():
            if not isValid(window) or controller.closing:
                finish()
                return
            draft = pending.pop(0)
            context = None
            try:
                root = window.history.racine / 'qualification-configurations' / sha256(
                    draft.configuration_text.encode('utf-8')).hexdigest()
                root.mkdir(parents=True, exist_ok=True)
                archived = root / 'config.yaml'
                if not archived.exists() or archived.read_text(encoding='utf-8') != draft.configuration_text:
                    archived.write_text(draft.configuration_text, encoding='utf-8')
                context = controller.new_run(window)
                path = controller.configuration_path(context, workspace.path, str(archived))
                context.workspace = replace(Workspace.load(workspace.path, path),
                                            reader_override=workspace.readers)
                context.workspace_combo.setCurrentText(workspace.path)
                context._on_collected(Collection(nodeids, markers,
                    broken_files={p: e for p, e in errors.items() if p != '__collection__'}))
                context.model.set_checked_nodeids(draft.nodeids)
                context.readers_bar.select_names(context.workspace.readers, [draft.reader])
                context._pending_run_name = f'Qualification {version} · {draft.reader or "No reader"}'[:100]
                context.run_name_button.setText(context._pending_run_name)
                context._refresh_yaml_page(force=True)
                context.status_label.setText(f'{len(draft.nodeids)} cases prepared for {draft.reader or "No reader"}. '
                                              'Review the configuration, then press Run tests.')
                context._update_actions()
                controller.refresh_labels()
                controller.schedule_save()
            except Exception as exc:
                finish()
                QMessageBox.warning(self.host, 'Cannot prepare re-run', str(exc))
                return
            if pending:
                QTimer.singleShot(0, step)
            else:
                finish()
        QTimer.singleShot(0, step)

    # -- Thread commun --------------------------------------------------------

    def launch(self, window, worker, status):
        self.worker = worker
        self.origin = ref(window)
        self.status = status
        self.busy_changed.emit()
        window.status_label.setText(status)
        worker.finished.connect(self.finished)
        worker.start()

    def finished(self):
        worker = self.worker
        ok, message = worker.result
        self.worker = None
        self.busy_changed.emit()
        origin = self.origin() if self.origin else None
        self.origin = None
        qualification = isinstance(worker, QualificationReportWorker)
        if ok and qualification and getattr(self.host, 'settings', None) is not None:
            self.host.settings.setValue(*self.report_location)
        if origin is not None and isValid(origin) and origin.status_label.text() == self.status:
            origin.status_label.setText(('Qualification report saved' if qualification else 'Tree results exported to Excel')
                                        if ok else ('Qualification report failed' if qualification else 'Tree results export failed'))
        closing = getattr(self.host, '_close_after_tree_export', False)
        if not closing:
            if ok:
                self.offer_open(worker.destination, worker.summary())
            else:
                QMessageBox.critical(self.host, 'Qualification report failed' if qualification else 'Export failed', message)
        worker.deleteLater()

    def offer_open(self, path, summary):
        if self.confirmation is not None:
            self.confirmation.close()
        dialog = QMessageBox(self.host)
        dialog.setWindowTitle('Export complete')
        dialog.setIcon(QMessageBox.Information)
        dialog.setTextFormat(Qt.PlainText)
        dialog.setText(f'{summary}\n{path}')
        open_button = dialog.addButton('Open Excel', QMessageBox.ActionRole)
        dialog.addButton(QMessageBox.Close)
        dialog.setAttribute(Qt.WA_DeleteOnClose)
        self.confirmation = dialog
        def clicked(button):
            if button is open_button and not QDesktopServices.openUrl(QUrl.fromLocalFile(str(path.resolve()))):
                QMessageBox.warning(self.host, 'Unable to open Excel',
                    f'The workbook was saved. Open it manually with a spreadsheet application:\n{path}')
        dialog.buttonClicked.connect(clicked)
        dialog.finished.connect(lambda *_: setattr(self, 'confirmation', None))
        dialog.open()
