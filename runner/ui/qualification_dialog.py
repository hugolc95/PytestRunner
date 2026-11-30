"""Choix des runs d'une qualification : tout voir, puis fixer un point de depart.

Chaque run affiche combien de tests il apporte encore au rapport. Un vieux run
entierement relance depuis n'apporte plus rien ; un vieux run qui apporte
encore quelques tests est justement celui qu'il faut regarder avant de valider.
"""
from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QComboBox, QDialog, QDialogButtonBox, QFormLayout, QHBoxLayout,
                               QLabel, QLineEdit, QPushButton, QTreeWidget, QTreeWidgetItem,
                               QVBoxLayout)

from runner.domain import qualification_report as q

DATE, RUN, RESULTS, GIVES, YAML = range(5)


class QualificationDialog(QDialog):
    def __init__(self, parent, *, entries, workspace, yaml, nodeids, readers, reader=None,
                 version='', included=None, known=(), update=False, yaml_label=''):
        super().__init__(parent)
        self.entries = tuple(entries)
        self.workspace, self.yaml = workspace, yaml
        self.nodeids = tuple(nodeids)
        self.included = None if included is None else set(included)
        self.known = set(known)
        self.runs = ()
        self.setWindowTitle('Update qualification report' if update else 'Qualification report')
        self.resize(900, 560)
        layout = QVBoxLayout(self)
        form = QFormLayout()
        form.addRow('Environment', QLabel(f'{workspace} · {yaml_label or "YAML " + (yaml or "none")}'))
        self.reader = QComboBox()
        self.reader.addItems([name or 'No reader' for name in readers])
        self._reader_names = list(readers)
        if reader in self._reader_names:
            self.reader.setCurrentIndex(self._reader_names.index(reader))
        self.reader.setEnabled(not update)
        form.addRow('Reader', self.reader)
        self.version = QLineEdit(version)
        self.version.setPlaceholderText('FW 2.1')
        self.version.setMaxLength(120)
        form.addRow('Version label', self.version)
        layout.addLayout(form)
        layout.addWidget(QLabel('Runs of this project and reader. For each test, the latest checked run wins. '
                                'Runs with another YAML stay unchecked unless you check them.'))
        self.tree = QTreeWidget()
        self.tree.setRootIsDecorated(False)
        self.tree.setHeaderLabels(['Date', 'Run', 'Results', 'Gives to report', 'YAML'])
        self.tree.itemChanged.connect(self.refresh)
        layout.addWidget(self.tree)
        controls = QHBoxLayout()
        self.start_button = QPushButton('Start from selected run')
        self.start_button.setToolTip('Check the selected run and every newer run; uncheck older runs')
        self.start_button.clicked.connect(self.start_from_selected)
        controls.addWidget(self.start_button)
        for label, checked in (('Check all', True), ('Clear', False)):
            button = QPushButton(label)
            button.clicked.connect(lambda _=False, value=checked: self.check_all(value))
            controls.addWidget(button)
        controls.addStretch()
        layout.addLayout(controls)
        self.coverage = QLabel()
        self.coverage.setTextFormat(Qt.PlainText)
        layout.addWidget(self.coverage)
        self.buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        self.buttons.button(QDialogButtonBox.Ok).setText('Update report' if update else 'Create report')
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        layout.addWidget(self.buttons)
        self.reader.currentIndexChanged.connect(self.load_runs)
        self.load_runs()

    def selected_reader(self):
        index = self.reader.currentIndex()
        return self._reader_names[index] if 0 <= index < len(self._reader_names) else ''

    def load_runs(self, *_):
        self.runs = q.eligible_runs(self.entries, self.workspace, self.selected_reader())
        self.same = {entry.id: q.run_fingerprint(entry) == self.yaml for entry in self.runs}
        self.tree.blockSignals(True)
        self.tree.clear()
        for entry in self.runs:
            same = self.same[entry.id]
            item = QTreeWidgetItem([q.run_date(entry), q.run_label(entry), entry.summary, '',
                                    'Same' if same else 'Other YAML'])
            item.setFlags(item.flags() | Qt.ItemIsUserCheckable)
            # Mise a jour : les runs deja inclus restent coches, ceux ecartes
            # volontairement restent ecartes, les nouveaux du meme YAML sont proposes.
            if self.included is not None and entry.id in self.known:
                checked = entry.id in self.included
            else:
                checked = same
            item.setCheckState(DATE, Qt.Checked if checked else Qt.Unchecked)
            if not same:
                item.setToolTip(YAML, 'This run used a different YAML content than the report')
            self.tree.addTopLevelItem(item)
        self.tree.blockSignals(False)
        for column in range(self.tree.columnCount()):
            self.tree.resizeColumnToContents(column)
        # La case a cocher partage la colonne Date : sans marge, l'heure etait tronquee.
        self.tree.setColumnWidth(DATE, self.tree.columnWidth(DATE) + 28)
        self.refresh()

    def items(self):
        return [(entry, self.tree.topLevelItem(i)) for i, entry in enumerate(self.runs)]

    def selected_runs(self):
        return tuple(entry for entry, item in self.items() if item.checkState(DATE) == Qt.Checked)

    def check_all(self, checked):
        self._apply(lambda _: checked)

    def start_from_selected(self):
        current = self.tree.currentItem()
        if current is None:
            self.coverage.setText('Select the first run of this version, then choose Start from selected run.')
            return
        start = self.tree.indexOfTopLevelItem(current)
        # Les runs sont affiches du plus recent au plus ancien ; un autre YAML
        # reste ecarte, comme a l'ouverture du dialogue.
        self._apply(lambda index: index <= start and self.same[self.runs[index].id])

    def _apply(self, rule):
        self.tree.blockSignals(True)
        for index, (_, item) in enumerate(self.items()):
            item.setCheckState(DATE, Qt.Checked if rule(index) else Qt.Unchecked)
        self.tree.blockSignals(False)
        self.refresh()

    def refresh(self, *_):
        runs = self.selected_runs()
        given = q.contributions(runs, self.nodeids)
        for entry, item in self.items():
            checked = item.checkState(DATE) == Qt.Checked
            count = given.get(entry.id, 0)
            item.setText(GIVES, (f'{count} tests' if count else '0 · superseded') if checked else '—')
        cover = q.coverage(self.nodeids, runs)
        if not self.runs:
            self.coverage.setText('No archived run matches this project and reader. Run tests first.')
        else:
            self.coverage.setText(f'Coverage {cover.percent} % · {cover.tests} tests · {cover.complete} complete · '
                                  f'{cover.partial} partial · {cover.not_run} not run yet')
        self.buttons.button(QDialogButtonBox.Ok).setEnabled(bool(runs))
