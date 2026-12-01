"""Fenetre du rapport de qualification, lue de haut en bas.

1. Une carte par lecteur : a inclure ou non, couverture en grand et barre
   passes / echecs / reste a lancer. La carte choisie est celle dont on edite
   les runs ; chaque lecteur garde sa propre selection.
2. Un tableau groupes x lecteurs : ce qui reste a lancer, et ou.
3. Les runs du lecteur choisi, avec ce que chacun apporte au rapport.
Les reglages du fichier (version, niveau de detail) viennent en dernier, a
cote du bouton qui l'ecrit.
"""
from PySide6.QtCore import Qt, Signal, QSignalBlocker
from PySide6.QtGui import QBrush, QColor, QFont, QPainter
from PySide6.QtWidgets import (QAbstractItemView, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFrame,
                               QGridLayout, QHBoxLayout, QHeaderView, QLabel, QLineEdit, QPushButton,
                               QScrollArea, QTableWidget, QTableWidgetItem, QTreeWidget, QTreeWidgetItem,
                               QVBoxLayout, QWidget)

from runner.domain import qualification_report as q
from runner.domain.models import Status
from runner.ui import tokens as t

DATE, RUN, RESULTS, GIVES, YAML = range(5)
CARD_COLUMNS = 4
CARD_HEIGHT = 142


def _chip(color):
    return (f'background:{t.blend(color, t.BG_SURFACE, 0.18)}; color:{color}; border-radius:4px;'
            f' padding:2px 8px; font-weight:600;')


def _name(reader):
    return reader or 'No reader'


def _step(number, title, hint):
    label = QLabel(f'<b>{number} · {title}</b> <span style="color:{t.TEXT_MUTED}">— {hint}</span>')
    label.setTextFormat(Qt.RichText)
    return label


class StatusBar(QWidget):
    """Barre empilee : reussis, echecs, ignores ; le vide est ce qui reste a lancer."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedHeight(10)
        self.parts = ()

    def set_parts(self, parts):
        self.parts = tuple(parts)
        self.update()

    def paintEvent(self, _event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor(t.BG_INPUT))
        painter.drawRoundedRect(self.rect(), 5, 5)
        x, width = 0.0, float(self.width())
        for share, color in self.parts:
            painter.setBrush(QColor(color))
            painter.drawRect(int(x), 0, max(0, int(round(share * width))), self.height())
            x += share * width
        painter.end()


class ReaderCard(QFrame):
    """Un lecteur : inclusion, couverture et verdicts en un coup d'oeil."""

    chosen = Signal(object)
    included = Signal(object, bool)

    def __init__(self, reader, checked, parent=None):
        super().__init__(parent)
        self.reader = reader
        self.setObjectName('ReaderCard')
        self.setCursor(Qt.PointingHandCursor)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 10, 12, 10)
        layout.setSpacing(4)
        top = QHBoxLayout()
        self.title = QLabel(_name(reader))
        self.title.setStyleSheet('font-weight:600;')
        self.include = QCheckBox('Include')
        self.include.setChecked(checked)
        self.include.toggled.connect(lambda value: self.included.emit(self.reader, value))
        top.addWidget(self.title)
        top.addStretch()
        top.addWidget(self.include)
        layout.addLayout(top)
        self.percent = QLabel()
        layout.addWidget(self.percent)
        self.bar = StatusBar()
        layout.addWidget(self.bar)
        self.legend = QLabel()
        self.legend.setTextFormat(Qt.RichText)
        self.legend.setWordWrap(True)
        layout.addWidget(self.legend)
        self.set_selected(False)

    def mousePressEvent(self, event):
        self.chosen.emit(self.reader)
        super().mousePressEvent(event)

    def set_selected(self, selected):
        border = f'2px solid {t.ACCENT}' if selected else f'1px solid {t.BORDER}'
        self.setStyleSheet(f'QFrame#ReaderCard {{background:{t.BG_RAISED}; border:{border};'
                           f' border-radius:{t.RADIUS_LG}px;}}')

    def show_stats(self, stats, runs):
        cover, counts = stats.cover, stats.counts
        dim = not self.include.isChecked()
        ink = t.TEXT_FAINT if dim else t.TEXT
        self.percent.setStyleSheet(f'font-size:{t.TEXT_LG * 2}px; font-weight:700; color:{ink};')
        self.percent.setText(f'{cover.percent} %')
        tests = max(1, cover.tests)
        passed, failed = counts['PASSED'], counts['FAILED'] + counts['ERROR']
        skipped = counts['SKIPPED']
        self.bar.set_parts(((passed / tests, t.status_color(Status.PASSED)),
                            (failed / tests, t.status_color(Status.FAILED)),
                            (skipped / tests, t.status_color(Status.SKIPPED))))
        colored = lambda value, status, text: (f'<span style="color:{t.status_color(status)}">{value} {text}</span>'
                                               if value else f'{value} {text}')
        parts = [colored(passed, Status.PASSED, 'passed'), colored(failed, Status.FAILED, 'failed')]
        if skipped:
            parts.append(colored(skipped, Status.SKIPPED, 'skipped'))
        parts.append(f'{counts[q.NOT_RUN_YET]} not run')
        parts.append(f'{runs} runs')
        self.legend.setText(f'<span style="color:{t.TEXT_MUTED if not dim else t.TEXT_FAINT}">'
                            + ' · '.join(parts) + '</span>')
        self.title.setStyleSheet(f'font-weight:600; color:{ink};')


class QualificationDialog(QDialog):
    def __init__(self, parent, *, entries, workspace, yaml, nodeids, readers, checked=(), current=None,
                 version='', included=None, known=None, update=False, yaml_label='', level=q.DEFAULT_LEVEL):
        super().__init__(parent)
        self.entries = tuple(entries)
        self.workspace, self.yaml = workspace, yaml
        self.nodeids = tuple(nodeids)
        self.included = included            # reader -> ids, None a la creation
        self.known_ids = known or {}
        self.reader_names = list(readers)
        self.runs, self.same, self._previous = (), {}, None
        self.eligible, self.selections, self.stats, self.cards = {}, {}, {}, {}
        self.current = None
        self._index = None
        self._analyses = {}
        self._analysis_worker = None
        self._pending_readers = set()
        self._pending_done = None
        self._preview_error = ''
        # Small reports remain immediate; large histories never compute in a Qt slot.
        self._background = (len(self.nodeids) >= 2000 or len(self.entries) >= 100
                            or sum(len(e.test_statuses) + len(e.executions) for e in self.entries) >= 10000)
        self.setWindowTitle('Update qualification report' if update else 'Qualification report')
        self.resize(1080, 820)
        layout = QVBoxLayout(self)
        environment = QLabel(f'{workspace} · {yaml_label or "YAML " + (yaml or "none")}')
        environment.setStyleSheet(f'color:{t.TEXT_MUTED};')
        layout.addWidget(environment)

        layout.addWidget(_step(1, 'Readers', 'check the readers to include, click one to choose its runs'))
        holder = QWidget()
        grid = QGridLayout(holder)
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setSpacing(10)
        checked = set(checked)
        for index, reader in enumerate(self.reader_names):
            card = ReaderCard(reader, reader in checked)
            card.chosen.connect(self.show_reader)
            card.included.connect(self._reader_included)
            grid.addWidget(card, index // CARD_COLUMNS, index % CARD_COLUMNS)
            self.cards[reader] = card
        for column in range(CARD_COLUMNS):
            grid.setColumnStretch(column, 1)
        scroll = QScrollArea()
        scroll.setWidget(holder)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        # Hauteur reelle d'une carte, legende sur deux lignes comprise : une
        # hauteur fixe coupait la legende des qu'elle passait a la ligne.
        for card in self.cards.values():
            card.setMinimumHeight(CARD_HEIGHT)
        rows = max(1, min(2, (len(self.reader_names) + CARD_COLUMNS - 1) // CARD_COLUMNS))
        scroll.setFixedHeight(rows * CARD_HEIGHT + (rows - 1) * 10 + 2)
        layout.addWidget(scroll)

        layout.addWidget(_step(2, 'Coverage by group', 'what each included reader still has to run'))
        self.groups = QTableWidget()
        self.groups.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.groups.setSelectionMode(QAbstractItemView.NoSelection)
        self.groups.verticalHeader().setVisible(False)
        self.groups.setMinimumHeight(150)
        layout.addWidget(self.groups, 1)

        title = QHBoxLayout()
        self.runs_title = QLabel()
        self.runs_title.setTextFormat(Qt.RichText)
        self.delta = QLabel()
        self.delta.hide()
        title.addWidget(self.runs_title)
        title.addWidget(self.delta)
        title.addStretch()
        layout.addLayout(title)
        self.tree = QTreeWidget()
        self.tree.setRootIsDecorated(False)
        self.tree.setHeaderLabels(['Date', 'Run', 'Results', 'Adds to report', 'YAML'])
        self.tree.itemChanged.connect(self.refresh)
        self.tree.setMinimumHeight(140)
        layout.addWidget(self.tree, 1)
        controls = QHBoxLayout()
        self.start_button = QPushButton('Start from selected run')
        self.start_button.setToolTip('Check the selected run and every newer run with the same YAML; uncheck older runs')
        self.start_button.clicked.connect(self.start_from_selected)
        controls.addWidget(self.start_button)
        for label, value in (('Check all', True), ('Clear', False)):
            button = QPushButton(label)
            button.clicked.connect(lambda _=False, value=value: self.check_all(value))
            controls.addWidget(button)
        controls.addStretch()
        layout.addLayout(controls)

        footer = QFrame()
        footer.setObjectName('QualificationFooter')
        footer.setStyleSheet(f'QFrame#QualificationFooter {{border-top:1px solid {t.BORDER};}}')
        bottom = QHBoxLayout(footer)
        bottom.setContentsMargins(0, 10, 0, 0)
        bottom.addWidget(QLabel('Version'))
        self.version = QLineEdit(version)
        self.version.setPlaceholderText('FW 2.1')
        self.version.setMaxLength(120)
        self.version.setFixedWidth(170)
        bottom.addWidget(self.version)
        bottom.addSpacing(12)
        bottom.addWidget(QLabel('Detail in Excel'))
        self.level = QComboBox()
        self.level.addItems(q.LEVELS)
        self.level.setCurrentText(level if level in q.LEVELS else q.DEFAULT_LEVEL)
        self.level.setToolTip('Rows shown when the workbook opens; Excel + / − and outline numbers change it later')
        bottom.addWidget(self.level)
        bottom.addSpacing(12)
        self.summary = QLabel()
        self.summary.setStyleSheet(f'color:{t.TEXT_MUTED};')
        bottom.addWidget(self.summary, 1)
        self.buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        self.buttons.button(QDialogButtonBox.Ok).setText('Update report' if update else 'Create report')
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        bottom.addWidget(self.buttons)
        layout.addWidget(footer)
        self._initial_reader = current if current in self.reader_names else next(iter(self.reader_names), None)
        self._selection_controls = [self.tree, self.start_button, *[controls.itemAt(i).widget()
                                    for i in range(controls.count()) if controls.itemAt(i).widget()]]
        self._set_loading(True)
        options = dict(nodeids=self.nodeids, entries=self.entries, workspace=self.workspace,
                       readers=self.reader_names, yaml=self.yaml, included=self.included, known=self.known_ids)
        if self._background:
            from runner.services.tree_results_service import QualificationAnalysisWorker
            worker = QualificationAnalysisWorker(build=options, parent=self)
            self._launch_analysis(worker)
        else:
            from runner.domain.qualification_analysis import QualificationIndex
            try:
                index = QualificationIndex(self.nodeids, self.entries, self.workspace, self.reader_names)
                selections, analyses = index.prepare(self.yaml, self.included, self.known_ids)
                self._loaded(index, selections, analyses)
            except Exception as exc:
                self._preview_error = f'{type(exc).__name__}: {exc}'
                self.summary.setText('Cannot calculate qualification: ' + self._preview_error)

    # -- Selections par lecteur -----------------------------------------------

    @property
    def analysis_ready(self):
        return self._index is not None and self._analysis_worker is None and not self._pending_readers

    def _set_loading(self, loading):
        for control in self._selection_controls:
            control.setEnabled(not loading)
        self.buttons.button(QDialogButtonBox.Ok).setEnabled(False)
        if loading:
            self.summary.setText('Loading qualification history…')
            for card in self.cards.values():
                card.percent.setText('…')

    def _launch_analysis(self, worker):
        self._analysis_worker = worker
        worker.finished.connect(self._analysis_finished)
        worker.start()

    def _loaded(self, index, selections, analyses):
        self._index = index
        self.eligible = index.eligible
        self.same = {key: value == self.yaml for key, value in index.fingerprints.items()}
        self.selections = selections
        for reader, analysis in analyses.items():
            self._store_analysis(reader, frozenset(selections[reader]), analysis)
        self._set_loading(False)
        if self._initial_reader is not None:
            self.show_reader(self._initial_reader)
        self._refresh_overview()

    def _store_analysis(self, reader, selected, analysis):
        self._analyses[reader] = (selected, analysis)
        self.stats[reader] = analysis.stats
        self.cards[reader].show_stats(analysis.stats, len(selected))

    def _analysis_finished(self):
        worker = self._analysis_worker
        self._analysis_worker = None
        try:
            if self._pending_done is not None:
                result, self._pending_done = self._pending_done, None
                self._pending_readers.clear()
                super().done(result)
                return
            if worker.error:
                self._preview_error = worker.error
                self.summary.setText('Cannot calculate qualification: ' + worker.error)
                self.buttons.button(QDialogButtonBox.Ok).setEnabled(False)
                return
            if worker.value is not None:
                if worker.build is not None:
                    self._loaded(*worker.value)
                elif worker.selected == frozenset(self.selections[worker.reader]):
                    self._store_analysis(worker.reader, worker.selected, worker.value)
                    if self.current == worker.reader:
                        self._present_analysis(worker.value)
            self._run_pending()
            self._refresh_overview()
        finally:
            worker.deleteLater()

    def _run_pending(self):
        if self._analysis_worker is not None or not self._pending_readers:
            return
        reader = self.current if self.current in self._pending_readers else next(iter(self._pending_readers))
        self._pending_readers.discard(reader)
        selected = frozenset(self.selections[reader])
        cached = self._analyses.get(reader)
        if cached is not None and cached[0] == selected:
            if reader == self.current:
                self._present_analysis(cached[1])
            self._run_pending()
        elif self._background:
            from runner.services.tree_results_service import QualificationAnalysisWorker
            self._launch_analysis(QualificationAnalysisWorker(index=self._index, reader=reader,
                                                              selected=selected, parent=self))
        else:
            analysis = self._index.analyze(reader, selected)
            self._store_analysis(reader, selected, analysis)
            if reader == self.current:
                self._present_analysis(analysis)

    def _reader_included(self, reader, _checked):
        if reader in self.stats:
            self.cards[reader].show_stats(self.stats[reader], len(self.selections[reader]))
        self._refresh_overview()

    def show_reader(self, reader):
        """Affiche les runs d'un lecteur sans toucher a la selection des autres."""
        if self._index is None:
            self._initial_reader = reader
            return
        self.current = reader
        for name, card in self.cards.items():
            card.set_selected(name == reader)
        self.runs = self.eligible[reader]
        self._previous = None
        self.delta.hide()
        self.runs_title.setText(f'<b>3 · Runs used for {_name(reader)}</b> '
                                f'<span style="color:{t.TEXT_MUTED}">— for each test, the latest checked run wins</span>')
        self.tree.blockSignals(True)
        self.tree.clear()
        for entry in self.runs:
            same = self.same[(reader, entry.id)]
            item = QTreeWidgetItem([q.run_date(entry), q.run_label(entry), entry.summary, '',
                                    'Same' if same else 'Other YAML'])
            item.setFlags(item.flags() | Qt.ItemIsUserCheckable)
            item.setCheckState(DATE, Qt.Checked if entry.id in self.selections[reader] else Qt.Unchecked)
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

    # -- API utilisee par l'exporteur et les tests ----------------------------

    def items(self):
        return [(entry, self.tree.topLevelItem(i)) for i, entry in enumerate(self.runs)]

    def selected_runs(self, reader=None):
        reader = self.current if reader is None else reader
        return tuple(entry for entry in self.eligible.get(reader, ()) if entry.id in self.selections.get(reader, ()))

    def selected_readers(self):
        return tuple(reader for reader in self.reader_names if self.cards[reader].include.isChecked())

    def selection(self):
        """Runs retenus de chaque lecteur inclus."""
        return {reader: self.selected_runs(reader) for reader in self.selected_readers()}

    def known(self):
        return {reader: tuple(entry.id for entry in self.eligible[reader]) for reader in self.selected_readers()}

    def selected_level(self):
        return self.level.currentText()

    # -- Actions --------------------------------------------------------------

    def check_all(self, checked):
        self._apply(lambda _: checked)

    def start_from_selected(self):
        current = self.tree.currentItem()
        if current is None:
            self.summary.setText('Select the first run of this version, then choose Start from selected run.')
            return
        start = self.tree.indexOfTopLevelItem(current)
        # Les runs sont affiches du plus recent au plus ancien ; un autre YAML
        # reste ecarte, comme a l'ouverture du dialogue.
        self._apply(lambda index: index <= start and self.same[(self.current, self.runs[index].id)])

    def _apply(self, rule):
        self.tree.blockSignals(True)
        for index, (_, item) in enumerate(self.items()):
            item.setCheckState(DATE, Qt.Checked if rule(index) else Qt.Unchecked)
        self.tree.blockSignals(False)
        self.refresh()

    def refresh(self, *_):
        if self.current is None:
            return
        self.selections[self.current] = {entry.id for entry, item in self.items()
                                         if item.checkState(DATE) == Qt.Checked}
        self._pending_readers.add(self.current)
        self._run_pending()
        self._refresh_overview()

    def _present_analysis(self, analysis):
        # Painting a run row emits itemChanged too. Never let decoration or
        # contribution text recursively enter refresh (native stack overflow).
        blocker = QSignalBlocker(self.tree)
        given = analysis.contributions
        bold = QFont(self.tree.font())
        bold.setBold(True)
        for entry, item in self.items():
            checked = item.checkState(DATE) == Qt.Checked
            count = given.get(entry.id, 0)
            item.setText(GIVES, (f'+{count} tests' if count else '0 · superseded') if checked else '—')
            item.setFont(GIVES, bold if checked and count else self.tree.font())
            # Un run decoche s'efface visuellement : on lit d'un coup ce qui compte.
            color = QColor(t.TEXT if checked else t.TEXT_FAINT)
            for column in (DATE, RUN, RESULTS, GIVES):
                item.setForeground(column, QBrush(color))
        stats = analysis.stats
        tested = stats.cover.tests - stats.cover.not_run
        if self._previous is not None and tested != self._previous:
            change = tested - self._previous
            color = t.status_color(Status.PASSED if change > 0 else Status.FAILED)
            self.delta.setText(f'{change:+d} tests on {_name(self.current)}')
            self.delta.setStyleSheet(_chip(color))
            self.delta.show()
        self._previous = tested
        del blocker

    def _refresh_overview(self):
        """Tableau groupes x lecteurs inclus, resume et bouton."""
        if self._index is None or self._preview_error:
            return
        readers = self.selected_readers()
        groups = []
        seen = set()
        lookup = {reader: {s.name: s for s in self.stats[reader].groups} for reader in readers}
        for reader in readers:
            for state in self.stats[reader].groups:
                if state.name not in seen:
                    seen.add(state.name)
                    groups.append(state.name)
        self.groups.clear()
        self.groups.setColumnCount(2 + len(readers))
        self.groups.setRowCount(len(groups))
        self.groups.setHorizontalHeaderLabels(['Group', 'Tests'] + [_name(reader) for reader in readers])
        palette = {'not run': t.TEXT_MUTED, 'done': t.status_color(Status.PASSED)}
        for row, name in enumerate(groups):
            self.groups.setItem(row, 0, QTableWidgetItem(name))
            for column, reader in enumerate(readers, 2):
                state = lookup[reader].get(name)
                if state is None:
                    continue
                if self.groups.item(row, 1) is None:
                    tests = QTableWidgetItem(str(state.tests))
                    tests.setTextAlignment(Qt.AlignCenter)
                    self.groups.setItem(row, 1, tests)
                color = (palette.get(state.label) or (t.status_color(Status.FAILED) if state.failed
                                                      else t.status_color(Status.SKIPPED)))
                item = QTableWidgetItem(state.label)
                item.setTextAlignment(Qt.AlignCenter)
                item.setForeground(QBrush(QColor(color)))
                item.setBackground(QBrush(QColor(t.blend(color, t.BG_SURFACE, 0.16))))
                self.groups.setItem(row, column, item)
        header = self.groups.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.Stretch)
        for column in range(1, self.groups.columnCount()):
            header.setSectionResizeMode(column, QHeaderView.ResizeToContents)
            header.setMinimumSectionSize(90)
        selection = self.selection()
        empty = [_name(reader) for reader, runs in selection.items() if not runs]
        if not self.analysis_ready:
            text = 'Updating coverage…'
        elif not selection:
            text = 'Include at least one reader.'
        elif empty:
            text = 'No run checked for ' + ', '.join(empty) + '.'
        else:
            text = ' · '.join(f'{_name(reader)} {self.stats[reader].cover.percent} %' for reader in selection)
        self.summary.setText(text)
        ok = self.analysis_ready and bool(selection) and not empty
        button = self.buttons.button(QDialogButtonBox.Ok)
        button.setEnabled(ok)
        button.setToolTip('' if ok else text)

    def done(self, result):
        if result == QDialog.Accepted and (not self.analysis_ready or self._preview_error):
            return
        # A modal dialog must not destroy its QThread while a large history is
        # still being indexed. Cancel cooperatively; finish through Qt's loop.
        if self._analysis_worker is not None:
            self._pending_done = result
            self._analysis_worker.requestInterruption()
            self.summary.setText('Closing qualification…')
            return
        super().done(result)

    def closeEvent(self, event):
        if self._analysis_worker is not None:
            event.ignore()
            self.reject()
        else:
            super().closeEvent(event)
