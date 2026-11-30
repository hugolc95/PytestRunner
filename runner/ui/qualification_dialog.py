"""Choix des runs d'une qualification : tout voir, puis fixer un point de depart.

Chaque run affiche combien de tests il apporte encore au rapport. Un vieux run
entierement relance depuis n'apporte plus rien ; un vieux run qui apporte
encore quelques tests est justement celui qu'il faut regarder avant de valider.
La couverture est en tete, en grand, avec l'ecart du dernier clic : une case
cochee ou decochee doit se voir dans le resultat, pas seulement dans la liste.
"""
from PySide6.QtCore import Qt
from PySide6.QtGui import QBrush, QColor, QFont
from PySide6.QtWidgets import (QComboBox, QDialog, QDialogButtonBox, QFormLayout, QFrame, QGridLayout,
                               QHBoxLayout, QLabel, QLineEdit, QProgressBar, QPushButton, QTreeWidget,
                               QTreeWidgetItem, QVBoxLayout)

from runner.domain import qualification_report as q
from runner.domain.models import Status
from runner.ui import tokens as t

DATE, RUN, RESULTS, GIVES, YAML = range(5)
MISSING_SHOWN = 6


def _chip(color):
    return (f'background:{t.blend(color, t.BG_SURFACE, 0.18)}; color:{color}; border-radius:4px;'
            f' padding:2px 8px; font-weight:600;')


class QualificationDialog(QDialog):
    def __init__(self, parent, *, entries, workspace, yaml, nodeids, readers, reader=None, version='',
                 included=None, known=(), update=False, yaml_label='', level=q.DEFAULT_LEVEL):
        super().__init__(parent)
        self.entries = tuple(entries)
        self.workspace, self.yaml = workspace, yaml
        self.nodeids = tuple(nodeids)
        self.included = None if included is None else set(included)
        self.known = set(known)
        self.runs, self.same, self._previous = (), {}, None
        self.setWindowTitle('Update qualification report' if update else 'Qualification report')
        self.resize(940, 640)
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
        self.level = QComboBox()
        self.level.addItems(q.LEVELS)
        self.level.setCurrentText(level if level in q.LEVELS else q.DEFAULT_LEVEL)
        self.level.setToolTip('Rows shown when the workbook opens; Excel + / − and outline numbers change it later')
        form.addRow('Detail in Excel', self.level)
        layout.addLayout(form)
        layout.addWidget(self._coverage_panel())
        hint = QLabel('For each test, the latest checked run wins. Runs with another YAML stay unchecked '
                      'unless you check them.')
        hint.setWordWrap(True)
        hint.setStyleSheet(f'color:{t.TEXT_MUTED};')
        layout.addWidget(hint)
        self.tree = QTreeWidget()
        self.tree.setRootIsDecorated(False)
        self.tree.setHeaderLabels(['Date', 'Run', 'Results', 'Gives to report', 'YAML'])
        self.tree.itemChanged.connect(self.refresh)
        layout.addWidget(self.tree, 1)
        controls = QHBoxLayout()
        self.start_button = QPushButton('Start from selected run')
        self.start_button.setToolTip('Check the selected run and every newer run with the same YAML; uncheck older runs')
        self.start_button.clicked.connect(self.start_from_selected)
        controls.addWidget(self.start_button)
        for label, checked in (('Check all', True), ('Clear', False)):
            button = QPushButton(label)
            button.clicked.connect(lambda _=False, value=checked: self.check_all(value))
            controls.addWidget(button)
        controls.addStretch()
        layout.addLayout(controls)
        self.buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        self.buttons.button(QDialogButtonBox.Ok).setText('Update report' if update else 'Create report')
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        layout.addWidget(self.buttons)
        self.reader.currentIndexChanged.connect(self.load_runs)
        self.load_runs()

    def _coverage_panel(self):
        panel = QFrame()
        panel.setObjectName('QualificationCoverage')
        panel.setStyleSheet(f'QFrame#QualificationCoverage {{background:{t.BG_RAISED}; border:1px solid {t.BORDER};'
                            f' border-radius:{t.RADIUS_LG}px;}}')
        grid = QGridLayout(panel)
        grid.setContentsMargins(16, 12, 16, 12)
        grid.setHorizontalSpacing(18)
        self.percent = QLabel()
        # La feuille de style de l'application impose la taille des QLabel :
        # setFont seul laissait le pourcentage a la taille du texte courant.
        self.percent.setStyleSheet(f'font-size:{t.TEXT_LG * 2 + 4}px; font-weight:700; color:{t.TEXT};')
        self.delta = QLabel()
        self.delta.setAlignment(Qt.AlignCenter)
        caption = QLabel('coverage')
        caption.setStyleSheet(f'color:{t.TEXT_MUTED};')
        left = QVBoxLayout()
        left.addWidget(self.percent)
        under = QHBoxLayout()
        under.addWidget(caption)
        under.addWidget(self.delta, 0, Qt.AlignVCenter)
        under.addStretch()
        left.addLayout(under)
        grid.addLayout(left, 0, 0, 3, 1)
        self.bar = QProgressBar()
        self.bar.setTextVisible(False)
        self.bar.setFixedHeight(10)
        self.bar.setStyleSheet(f'QProgressBar {{background:{t.BG_INPUT}; border:none; border-radius:5px;}}'
                               f' QProgressBar::chunk {{background:{t.status_color(Status.PASSED)}; border-radius:5px;}}')
        grid.addWidget(self.bar, 0, 1)
        chips = QHBoxLayout()
        self.complete, self.partial, self.not_run = QLabel(), QLabel(), QLabel()
        for label, color in ((self.complete, t.status_color(Status.PASSED)),
                             (self.partial, t.status_color(Status.SKIPPED)),
                             (self.not_run, t.TEXT_MUTED)):
            label.setStyleSheet(_chip(color))
            chips.addWidget(label)
        chips.addStretch()
        grid.addLayout(chips, 1, 1)
        self.missing = QLabel()
        self.missing.setWordWrap(True)
        self.missing.setStyleSheet(f'color:{t.TEXT_MUTED};')
        grid.addWidget(self.missing, 2, 1)
        grid.setColumnStretch(1, 1)
        return panel

    def selected_reader(self):
        index = self.reader.currentIndex()
        return self._reader_names[index] if 0 <= index < len(self._reader_names) else ''

    def selected_level(self):
        return self.level.currentText()

    def load_runs(self, *_):
        self.runs = q.eligible_runs(self.entries, self.workspace, self.selected_reader())
        self.same = {entry.id: q.run_fingerprint(entry) == self.yaml for entry in self.runs}
        self._previous = None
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
                item.setForeground(YAML, QBrush(QColor(t.status_color(Status.SKIPPED))))
            self.tree.addTopLevelItem(item)
        self.tree.blockSignals(False)
        for column in range(self.tree.columnCount()):
            self.tree.resizeColumnToContents(column)
        # La case a cocher partage la colonne Date : sans marge, l'heure etait tronquee.
        self.tree.setColumnWidth(DATE, self.tree.columnWidth(DATE) + 28)
        self.tree.setColumnWidth(GIVES, max(self.tree.columnWidth(GIVES), 130))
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
            self.missing.setText('Select the first run of this version, then choose Start from selected run.')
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
        bold = QFont(self.tree.font())
        bold.setBold(True)
        for entry, item in self.items():
            checked = item.checkState(DATE) == Qt.Checked
            count = given.get(entry.id, 0)
            item.setText(GIVES, (f'{count} tests' if count else '0 · superseded') if checked else '—')
            item.setFont(GIVES, bold if checked and count else self.tree.font())
            # Un run decoche s'efface visuellement : on lit d'un coup ce qui compte.
            color = QColor(t.TEXT if checked else t.TEXT_FAINT)
            for column in (DATE, RUN, RESULTS, GIVES):
                item.setForeground(column, QBrush(color))
        cover = q.coverage(self.nodeids, runs)
        tested = cover.tests - cover.not_run
        self.percent.setText(f'{cover.percent} %')
        self.bar.setRange(0, max(1, cover.cases))
        self.bar.setValue(cover.cases_run)
        self.complete.setText(f'{cover.complete} complete')
        self.partial.setText(f'{cover.partial} partial')
        self.not_run.setText(f'{cover.not_run} not run yet')
        if self._previous is not None and tested != self._previous:
            change = tested - self._previous
            color = t.status_color(Status.PASSED if change > 0 else Status.FAILED)
            self.delta.setText(f'{change:+d} tests')
            self.delta.setStyleSheet(_chip(color))
            self.delta.show()
        elif self._previous is None:
            self.delta.hide()
        self._previous = tested
        if not self.runs:
            self.missing.setText('No archived run matches this project and reader. Run tests first.')
        elif cover.missing:
            names = list(cover.missing[:MISSING_SHOWN])
            more = len(cover.missing) - len(names)
            self.missing.setText('Not run yet: ' + ' · '.join(names) + (f' · +{more} more' if more else ''))
        else:
            self.missing.setText('Every collected file has at least one verdict.')
        self.buttons.button(QDialogButtonBox.Ok).setEnabled(bool(runs))
