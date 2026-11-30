"""Export du tree principal sans changer sa selection ni son affichage."""
from datetime import datetime
from hashlib import sha256
import json
from pathlib import Path
from weakref import ref

from PySide6.QtCore import QObject, Qt, QUrl, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (QCheckBox, QDialog, QDialogButtonBox, QFileDialog,
                              QHBoxLayout, QLabel, QLineEdit, QMessageBox, QPushButton,
                              QScrollArea, QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget)
from shiboken6 import isValid

from runner.domain.models import Reader, Status
from runner.domain.disabled_tests import workspace_key
from runner.domain.report_timing import valid_duration
from runner.domain.tree_results_export import TreeExportRow, TreeResult, TreeSnapshot
from runner.services.tree_results_service import TreeResultsExportWorker, HistoryComparisonExportWorker


def snapshot_tree(window, readers=None):
    model = window.model
    readers = tuple(readers) if readers is not None else model.readers or (Reader('', 0),)
    if not readers:
        raise ValueError('Select at least one reader to export.')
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


class ExportReadersDialog(QDialog):
    def __init__(self, readers, parent=None, selected=None):
        super().__init__(parent)
        self.setWindowTitle('Readers to export')
        self.resize(540, min(450, 150 + len(readers) * 35))
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel('Choose the readers for this workbook.'))
        controls = QHBoxLayout()
        for label, checked in (('Select all', True), ('Clear', False)):
            button = QPushButton(label)
            button.clicked.connect(lambda _=False, value=checked: self.select_all(value))
            controls.addWidget(button)
        controls.addStretch()
        layout.addLayout(controls)
        area = QScrollArea()
        area.setWidgetResizable(True)
        content = QWidget()
        choices = QVBoxLayout(content)
        self.choices = []
        for reader in readers:
            check = QCheckBox(reader.name or 'No reader')
            check.setToolTip(reader.name or 'No reader')
            check.setChecked(selected is None or reader.name in selected)
            check.toggled.connect(self.refresh)
            choices.addWidget(check)
            self.choices.append((reader, check))
        choices.addStretch()
        area.setWidget(content)
        layout.addWidget(area)
        self.summary = QLabel()
        layout.addWidget(self.summary)
        self.buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        self.buttons.button(QDialogButtonBox.Ok).setText('Continue')
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        layout.addWidget(self.buttons)
        self.refresh()

    def selected(self):
        return tuple(reader for reader, check in self.choices if check.isChecked())

    def select_all(self, checked):
        for _, check in self.choices:
            check.setChecked(checked)

    def refresh(self, *_):
        count = len(self.selected())
        self.summary.setText('Select at least one reader.' if not count else
                             '1 reader' if count == 1 else f'{count} readers · comparison included')
        self.buttons.button(QDialogButtonBox.Ok).setEnabled(bool(count))


def choose_export_readers(window, readers):
    if len(readers) == 1:
        return readers
    key = 'excel_readers/' + sha256(workspace_key(window.workspace.path).encode()).hexdigest()
    selected = None
    try:
        saved = json.loads(window.settings.value(key, '{}'))
        if not saved.get('all', True):
            wanted = set(saved.get('names', ()))
            selected = wanted if any(r.name in wanted for r in readers) else None
    except (ValueError, TypeError, AttributeError):
        pass
    dialog = ExportReadersDialog(readers, window, selected)
    try:
        if dialog.exec() != QDialog.Accepted:
            return None
        chosen = dialog.selected()
        window.settings.setValue(key, json.dumps({'all': len(chosen) == len(readers), 'names': [r.name for r in chosen]}))
        return chosen
    finally:
        dialog.deleteLater()


class HistoricalRunsDialog(QDialog):
    def __init__(self, entries, parent=None):
        super().__init__(parent)
        self.setWindowTitle('Add runs to Excel comparison')
        self.resize(850, 480)
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel('Choose completed runs. Existing results and comments are kept.'))
        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(['Date', 'Run', 'Reader', 'Results'])
        self.choices = []
        latest = entries[0].id if entries else None
        for entry in entries:
            date = datetime.fromtimestamp(entry.timestamp).strftime('%Y-%m-%d %H:%M:%S')
            item = QTreeWidgetItem([date, entry.run_name or entry.profile_name or entry.id,
                                    entry.reader or 'No reader', entry.summary])
            item.setCheckState(0, Qt.Checked if entry.id == latest else Qt.Unchecked)
            self.tree.addTopLevelItem(item)
            self.choices.append((entry, item))
        for c in range(3):
            self.tree.resizeColumnToContents(c)
        layout.addWidget(self.tree)
        layout.addWidget(QLabel('Version label (optional; editable later in Excel)'))
        self.version = QLineEdit()
        self.version.setPlaceholderText('For example: firmware 2.1')
        self.version.setMaxLength(200)
        layout.addWidget(self.version)
        self.buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        self.buttons.button(QDialogButtonBox.Ok).setText('Add selected results')
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        self.tree.itemChanged.connect(self.refresh)
        layout.addWidget(self.buttons)
        self.refresh()

    def selected(self):
        return tuple(entry for entry, item in self.choices if item.checkState(0) == Qt.Checked)

    def refresh(self, *_):
        self.buttons.button(QDialogButtonBox.Ok).setEnabled(bool(self.selected()))


class TreeResultsExporter(QObject):
    busy_changed = Signal()

    def __init__(self, host):
        super().__init__(host)
        self.host = host
        self.worker = None
        self.confirmation = None
        self.origin = None
        self.location_key = None

    def workbook_location(self, window):
        key = sha256(workspace_key(window.workspace.path).encode()).hexdigest()
        return f'excel_comparison/{key}'

    def available(self, window):
        return bool(self.worker is None and window.workspace and window.model._by_nodeid
                    and not window.service.busy and window._stress_worker is None
                    and not window._collecting and not window.profile_tree_button.isChecked()
                    and not (window.run_tabs and window.run_tabs.is_locked(window)))

    def history_available(self, window):
        return bool(self.worker is None and window.workspace and not window.service.busy
                    and window._stress_worker is None and not window._collecting
                    and not (window.run_tabs and window.run_tabs.is_locked(window)))

    def export(self, window):
        if not self.available(window):
            return
        destination, chosen_format = QFileDialog.getSaveFileName(window, 'Export all tree results to Excel',
            f'pytest_comparison_{datetime.now():%Y%m%d_%H%M%S}.xlsm', 'Excel 2016 comparison (*.xlsm);;Excel workbook (*.xlsx)')
        if not destination:
            return
        if not self.available(window):
            window.status_label.setText('Wait for collection or execution to finish, then export again.')
            return
        if not destination.lower().endswith(('.xlsx', '.xlsm')):
            destination += '.xlsx' if '(*.xlsx)' in chosen_format else '.xlsm'
            if Path(destination).exists() and QMessageBox.question(window, 'Update existing workbook?',
                    f'A workbook already exists at:\n{destination}\n'
                    'Update it and keep its analysis notes? Older workbook formats require a new file.',
                    QMessageBox.Yes | QMessageBox.No, QMessageBox.No) != QMessageBox.Yes:
                return
        self.start(window, destination)

    def update(self, window):
        if not self.available(window):
            return
        location = window.settings.value(self.workbook_location(window), '')
        destination, _ = QFileDialog.getOpenFileName(window, 'Update Excel analysis', location, 'Excel workbook (*.xlsm *.xlsx)')
        if destination and self.available(window):
            self.start(window, destination)

    def add_runs(self, window):
        if not self.history_available(window):
            return
        location = window.settings.value(self.workbook_location(window), '')
        destination, _ = QFileDialog.getOpenFileName(window, 'Add runs to Excel comparison', location, 'Excel 2016 comparison (*.xlsm)')
        if not destination or not self.history_available(window):
            return
        workspace = window.workspace.path
        entries = tuple(entry for entry in window.history.entries() if workspace_key(entry.workspace) == workspace_key(workspace))
        if not entries:
            QMessageBox.information(window, 'No archived runs', 'Run tests in this project before adding results to the comparison.')
            return
        dialog = HistoricalRunsDialog(entries, window)
        try:
            if dialog.exec() != QDialog.Accepted:
                return
            selected, version = dialog.selected(), dialog.version.text().strip()
        finally:
            dialog.deleteLater()
        if not selected or not self.history_available(window) or window.workspace.path != workspace:
            return
        if not Path(destination).is_file():
            QMessageBox.warning(window, 'Workbook unavailable', 'Choose an existing comparison workbook.')
            return
        worker = HistoryComparisonExportWorker(Path(destination), selected, version, self.host)
        self.launch(window, worker)

    def start(self, window, destination):
        readers = tuple(window.model.readers or (Reader('', 0),))
        workspace = window.workspace.path
        selected = choose_export_readers(window, readers)
        if not selected:
            return
        if (not self.available(window) or window.workspace.path != workspace
                or tuple(window.model.readers or (Reader('', 0),)) != readers):
            window.status_label.setText('The collection or readers changed. Export again.')
            return
        # Capturer sur le fil UI avant tout travail disque. Le thread reste
        # rattache a l'hote : fermer l'onglet ne detruit pas son export.
        snapshot = snapshot_tree(window, selected)
        worker = TreeResultsExportWorker(Path(destination), snapshot, window.history.entries(), self.host)
        self.launch(window, worker)

    def launch(self, window, worker):
        self.location_key = self.workbook_location(window)
        self.worker = worker
        self.origin = ref(window)
        self.busy_changed.emit()
        window.status_label.setText('Exporting tree results to Excel…')
        worker.finished.connect(self.finished)
        worker.start()

    def finished(self):
        worker = self.worker
        ok, message = worker.result
        if ok and worker.destination.suffix.lower() == '.xlsm':
            self.host.settings.setValue(self.location_key, str(worker.destination))
        self.worker = None
        self.busy_changed.emit()
        origin = self.origin() if self.origin else None
        self.origin = None
        if origin is not None and isValid(origin) and origin.status_label.text() == 'Exporting tree results to Excel…':
            origin.status_label.setText('Tree results exported to Excel' if ok else 'Tree results export failed')
        closing = getattr(self.host, '_close_after_tree_export', False)
        if not closing:
            if ok:
                self.offer_open(worker.destination, worker.counts)
            else:
                QMessageBox.critical(self.host, 'Export failed', message)
        worker.deleteLater()

    def offer_open(self, path, counts):
        if self.confirmation is not None:
            self.confirmation.close()
        dialog = QMessageBox(self.host)
        dialog.setWindowTitle('Export complete')
        dialog.setIcon(QMessageBox.Information)
        dialog.setTextFormat(Qt.PlainText)
        dialog.setText(f'{counts[0]} tests exported · {counts[1]} with differences\n{path}')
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
