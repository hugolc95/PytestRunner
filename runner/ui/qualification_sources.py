"""Choix global des runs : aucun aller-retour entre les lecteurs."""
from PySide6.QtCore import Qt, QSignalBlocker
from PySide6.QtWidgets import (QAbstractItemView, QCheckBox, QComboBox, QDialog, QDialogButtonBox,
                               QHBoxLayout, QHeaderView, QLabel, QLineEdit, QTreeWidget,
                               QTreeWidgetItem, QVBoxLayout, QPushButton)

from runner.domain import qualification_report as q


class QualificationRunsDialog(QDialog):
    def __init__(self, parent):
        super().__init__(parent)
        self.setWindowTitle('Choose qualification runs')
        self.resize(1000, 560)
        self.setMinimumSize(760, 420)
        self.rows = []
        self.owner = parent
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel('Choose the runs of this version. Readers are added automatically.'))
        filters = QHBoxLayout()
        self.search = QLineEdit()
        self.search.setPlaceholderText('Find a run, date or reader…')
        self.search.setClearButtonEnabled(True)
        self.search.setAccessibleName('Find qualification runs')
        filters.addWidget(self.search, 1)
        self.reader = QComboBox()
        self.reader.addItem('All readers', None)
        for reader in parent.reader_names:
            self.reader.addItem(reader or 'No reader', reader)
        filters.addWidget(self.reader)
        self.matching = QCheckBox('Same YAML only')
        self.matching.setChecked(True)
        self.matching.setToolTip('Same YAML does not guarantee the same firmware version. Check run dates.')
        filters.addWidget(self.matching)
        layout.addLayout(filters)
        self.tree = QTreeWidget()
        self.tree.setObjectName('QualificationRunsTree')
        self.tree.setHeaderLabels(['Date', 'Run', 'Reader', 'Results', 'YAML'])
        self.tree.setRootIsDecorated(False)
        self.tree.setUniformRowHeights(True)
        self.tree.setAlternatingRowColors(True)
        self.tree.setSelectionMode(QAbstractItemView.SingleSelection)
        self.tree.setEditTriggers(QAbstractItemView.NoEditTriggers)
        layout.addWidget(self.tree, 1)
        entries = sorted((entry for runs in parent.eligible.values() for entry in runs),
                         key=lambda entry: entry.timestamp, reverse=True)
        for entry in entries:
            same = parent.same[(entry.reader, entry.id)]
            item = QTreeWidgetItem([q.run_date(entry), q.run_label(entry), entry.reader or 'No reader',
                                    entry.summary, 'Same' if same else 'Other YAML'])
            item.setCheckState(0, Qt.Checked if entry.reader in parent.selected_readers()
                               and entry.id in parent.selections[entry.reader] else Qt.Unchecked)
            item.setToolTip(3, entry.summary)
            item.setToolTip(1, q.run_label(entry))
            item.setToolTip(2, entry.reader or 'No reader')
            if not same:
                item.setToolTip(4, 'Different YAML: include only if it belongs to this qualification.')
            self.tree.addTopLevelItem(item)
            self.rows.append((entry, item, same))
        for column, width in enumerate((165, 165, 210, 300, 100)):
            self.tree.setColumnWidth(column, width)
            self.tree.header().setSectionResizeMode(column, QHeaderView.Interactive)
        self.count = QLabel()
        layout.addWidget(self.count)
        actions = QHBoxLayout()
        for label, checked in (('Select displayed', True), ('Clear displayed', False)):
            button = QPushButton(label)
            button.clicked.connect(lambda _=False, checked=checked: self.check_displayed(checked))
            actions.addWidget(button)
        start = QPushButton('Use this run and newer')
        start.setToolTip('For the selected reader: keep this run and newer matching-YAML runs; exclude older runs.')
        start.clicked.connect(self.start_from_selected)
        actions.addWidget(start)
        actions.addStretch()
        layout.addLayout(actions)
        self.buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        self.buttons.button(QDialogButtonBox.Ok).setText('Apply runs')
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        layout.addWidget(self.buttons)
        self.search.textChanged.connect(self.filter)
        self.reader.currentIndexChanged.connect(self.filter)
        self.matching.toggled.connect(self.filter)
        self.tree.itemChanged.connect(self.update_count)
        self.filter()

    def check_displayed(self, checked):
        blocker = QSignalBlocker(self.tree)
        for _, item, _ in self.rows:
            if not item.isHidden():
                item.setCheckState(0, Qt.Checked if checked else Qt.Unchecked)
        del blocker
        self.update_count()

    def start_from_selected(self):
        current = self.tree.currentItem()
        chosen = next((e for e, item, _ in self.rows if item is current), None)
        if chosen is None:
            self.count.setText('Select the first run of this version.')
            return
        if not self.owner.same[(chosen.reader, chosen.id)]:
            self.count.setText('Choose a run with the report YAML as a starting point.')
            return
        blocker = QSignalBlocker(self.tree)
        for entry, item, same in self.rows:
            if entry.reader == chosen.reader:
                item.setCheckState(0, Qt.Checked if same and entry.timestamp >= chosen.timestamp else Qt.Unchecked)
        del blocker
        self.filter()

    def filter(self, *_):
        text = self.search.text().strip().casefold()
        reader = self.reader.currentData()
        for entry, item, same in self.rows:
            selected = item.checkState(0) == Qt.Checked
            # Un run deja retenu reste visible, meme avec un autre YAML.
            hidden = ((self.matching.isChecked() and not same and not selected)
                      or (reader is not None and entry.reader != reader)
                      or (text and text not in ' '.join(item.text(i) for i in range(4)).casefold()))
            item.setHidden(bool(hidden))
        self.update_count()

    def selected(self):
        chosen = {}
        for entry, item, _ in self.rows:
            if item.checkState(0) == Qt.Checked:
                chosen.setdefault(entry.reader, set()).add(entry.id)
        return chosen

    def update_count(self, *_):
        chosen = self.selected()
        hidden = sum(item.isHidden() and item.checkState(0) == Qt.Checked for _, item, _ in self.rows)
        text = f'{sum(map(len, chosen.values()))} runs · {len(chosen)} readers'
        if hidden:
            text += f' · {hidden} selected runs hidden by filters'
        self.count.setText(text)


class QualificationReaderDialog(QDialog):
    def __init__(self, parent):
        super().__init__(parent)
        self.setWindowTitle('Add reader')
        self.resize(620, 250)
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel('Reader'))
        self.reader = QComboBox()
        for name in parent.reader_names:
            if name not in parent.selected_readers():
                self.reader.addItem(name or 'No reader', name)
        layout.addWidget(self.reader)
        self.runs = QCheckBox('Include runs with the same YAML')
        self.runs.setChecked(True)
        layout.addWidget(self.runs)
        self.hint = QLabel()
        self.hint.setWordWrap(True)
        layout.addWidget(self.hint)
        self.buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        self.buttons.button(QDialogButtonBox.Ok).setText('Add reader')
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        layout.addWidget(self.buttons)
        self.owner = parent
        self.reader.currentIndexChanged.connect(self.refresh)
        self.runs.toggled.connect(self.refresh)
        self.refresh()

    def selected_runs(self):
        name = self.reader.currentData()
        if self.runs.isChecked() and name in self.owner._readers_seen:
            return set(self.owner.selections.get(name, ()))
        return {entry.id for entry in self.owner.eligible.get(name, ())
                if self.runs.isChecked() and self.owner.same[(name, entry.id)]}

    def refresh(self, *_):
        count = len(self.selected_runs())
        previous = self.reader.currentData() in self.owner._readers_seen
        self.runs.setText('Restore previous run selection' if previous else 'Include runs with the same YAML')
        self.hint.setText(f'{count} previously selected runs.' if count and previous else
                          f'{count} runs · all dates. Check the version in Choose runs.' if count else
                          'No run included. All cases will be NOT RUN.')
        self.buttons.button(QDialogButtonBox.Ok).setEnabled(self.reader.count() > 0)
