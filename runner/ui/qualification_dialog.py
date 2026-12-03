"""Choisir les runs, lire leurs resultats et preparer une reprise ciblee."""
from PySide6.QtCore import Qt, Signal, QSignalBlocker, QTimer
from PySide6.QtGui import QBrush, QColor, QFont, QPainter
from PySide6.QtWidgets import (QAbstractItemView, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFrame,
                               QHBoxLayout, QHeaderView, QLabel, QLineEdit, QPushButton,
                               QScrollArea, QTableWidget, QTableWidgetItem, QTreeWidget, QTreeWidgetItem,
                               QVBoxLayout, QWidget, QSplitter, QTabWidget, QTreeView, QMessageBox, QSizePolicy)

from runner.domain import qualification_report as q
from runner.domain.models import Status
from runner.ui import tokens as t, icons
from runner.ui.qualification_results import QualificationResultsModel, QualificationResultsFilter

DATE, RUN, RESULTS, GIVES, YAML = range(5)


def _chip(color):
    return (f'background:{t.blend(color, t.BG_SURFACE, 0.18)}; color:{color}; border-radius:4px;'
            f' padding:2px 8px; font-weight:600;')


def _name(reader):
    return reader or 'No reader'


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
        name = _name(reader)
        self.title = QLabel(name)
        self.title.setWordWrap(True)
        self.title.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.title.setToolTip(name)
        self.title.setStyleSheet('font-weight:600;')
        self.include = QCheckBox('In report')
        self.include.setToolTip('Include this reader in the exported report; click the row to inspect it.')
        self.include.setChecked(checked)
        self.include.toggled.connect(lambda value: self.included.emit(self.reader, value))
        layout.addWidget(self.title)
        self.percent = QLabel('…')
        top.addWidget(self.percent)
        top.addStretch()
        top.addWidget(self.include)
        layout.addLayout(top)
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

    def show_stats(self, stats, runs, results):
        from collections import Counter
        cover = stats.cover
        counts = Counter(result.status.label for result in results.values())
        dim = not self.include.isChecked()
        ink = t.TEXT_FAINT if dim else t.TEXT
        self.percent.setStyleSheet(f'font-size:{t.TEXT_LG}px; font-weight:600; color:{ink};')
        self.percent.setText(f'{cover.percent} %')
        tests = max(1, cover.cases)
        passed, failed, errors = counts['PASSED'], counts['FAILED'], counts['ERROR']
        skipped = counts['SKIPPED']
        self.bar.set_parts(((passed / tests, t.status_color(Status.PASSED)),
                            (failed / tests, t.status_color(Status.FAILED)),
                            (errors / tests, t.status_color(Status.ERROR)),
                            (skipped / tests, t.status_color(Status.SKIPPED))))
        colored = lambda value, status, text: (f'<span style="color:{t.status_color(status)}">{value} {text}</span>'
                                               if value else f'{value} {text}')
        parts = [colored(passed, Status.PASSED, 'passed'),
                 colored(failed, Status.FAILED, 'failed'),
                 colored(errors, Status.ERROR, 'error' if errors == 1 else 'errors')]
        if skipped:
            parts.append(colored(skipped, Status.SKIPPED, 'skipped'))
        parts.append(f'{cover.cases - cover.cases_run} not run')
        parts.append(f'{cover.cases} cases · {runs} runs')
        self.legend.setText(f'<span style="color:{t.TEXT_MUTED if not dim else t.TEXT_FAINT}">'
                            + ' · '.join(parts) + '</span>')
        self.title.setStyleSheet(f'font-weight:600; color:{ink};')


class QualificationDialog(QDialog):
    PREPARE_RERUN = 2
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
        self._preparing = False
        # Small reports remain immediate; large histories never compute in a Qt slot.
        self._background = (len(self.nodeids) >= 2000 or len(self.entries) >= 100
                            or sum(len(e.test_statuses) + len(e.executions) for e in self.entries) >= 10000)
        self.setWindowTitle('Update qualification report' if update else 'Qualification report')
        self.rerun_request = None
        self._display_reader = None
        self._expanded_keys = set()
        self._results_initialized = False
        self._result_filter = 'all'
        self.setMinimumSize(880, 600)
        screen = self.screen().availableGeometry()
        self.resize(min(1180, screen.width() - 40), min(800, screen.height() - 80))
        self.setSizeGripEnabled(True)
        layout = QVBoxLayout(self)
        heading = QLabel('Qualification report')
        heading.setStyleSheet(f'font-size:{t.TEXT_LG + 3}px; font-weight:600;')
        layout.addWidget(heading)
        environment = QLabel(f'{workspace} · {yaml_label or "YAML " + (yaml or "none")}')
        environment.setWordWrap(True)
        environment.setStyleSheet(f'color:{t.TEXT_MUTED};')
        layout.addWidget(environment)

        split = QSplitter(Qt.Horizontal)
        left = QWidget()
        left_layout = QVBoxLayout(left)
        left_layout.setContentsMargins(0, 0, 0, 0)
        left_layout.addWidget(QLabel('Readers'))
        holder = QWidget()
        reader_layout = QVBoxLayout(holder)
        reader_layout.setContentsMargins(0, 0, 4, 0)
        reader_layout.setSpacing(6)
        checked = set(checked)
        for reader in self.reader_names:
            card = ReaderCard(reader, reader in checked)
            card.chosen.connect(self.show_reader)
            card.included.connect(self._reader_included)
            reader_layout.addWidget(card)
            self.cards[reader] = card
        reader_layout.addStretch()
        scroll = QScrollArea()
        scroll.setWidget(holder)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.reader_scroll = scroll
        left_layout.addWidget(scroll, 1)
        left.setMinimumWidth(210)
        left.setMaximumWidth(310)
        split.addWidget(left)
        right = QWidget()
        right_layout = QVBoxLayout(right)
        right_layout.setContentsMargins(8, 0, 0, 0)
        self.reader_heading = QLabel('Loading history…')
        self.reader_heading.setWordWrap(True)
        self.reader_heading.setStyleSheet('font-weight:600;')
        right_layout.addWidget(self.reader_heading)
        self.coverage_label = QLabel()
        right_layout.addWidget(self.coverage_label)
        self.tabs = QTabWidget()
        results_page = QWidget()
        results_layout = QVBoxLayout(results_page)
        results_layout.setContentsMargins(8, 8, 8, 8)
        results_layout.setSpacing(8)
        status_row = QHBoxLayout()
        self.status_buttons = {}
        for key, label, status in (('all', 'All', None), ('failed', 'Failed', Status.FAILED),
                                  ('error', 'Error', Status.ERROR), ('not_run', 'Not run', Status.NOT_RUN),
                                  ('passed', 'Passed', Status.PASSED), ('skipped', 'Skipped', Status.SKIPPED)):
            button = QPushButton(label)
            button.setCheckable(True)
            button.setChecked(key == 'all')
            if status:
                button.setIcon(icons.status_icon(status))
            button.clicked.connect(lambda _=False, key=key: self.set_result_filter(key))
            self.status_buttons[key] = button
            status_row.addWidget(button)
        results_layout.addLayout(status_row)
        self.search_results = QLineEdit()
        self.search_results.setPlaceholderText('Find a test or parameter…')
        self.search_results.setClearButtonEnabled(True)
        self.search_results.setAccessibleName('Find qualification results')
        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(120)
        self._search_timer.timeout.connect(lambda: self._filter_results(expand=True))
        self.search_results.textChanged.connect(lambda *_: self._search_timer.start())
        results_layout.addWidget(self.search_results)
        self.result_model = QualificationResultsModel(self)
        self.result_proxy = QualificationResultsFilter(self)
        self.result_proxy.setSourceModel(self.result_model)
        self.result_proxy.setDynamicSortFilter(False)
        self.result_view = QTreeView()
        self.result_view.setObjectName('QualificationResultsTree')
        self.result_view.setModel(self.result_proxy)
        self.result_view.setUniformRowHeights(True)
        self.result_view.setAlternatingRowColors(True)
        self.result_view.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.result_view.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.result_view.setIndentation(t.TREE_INDENTATION)
        self.result_view.header().setSectionResizeMode(0, QHeaderView.Stretch)
        for col, width in ((1, 150), (2, 80), (3, 150)):
            self.result_view.setColumnWidth(col, width)
            self.result_view.header().setSectionResizeMode(col, QHeaderView.Interactive)
        self.result_model.checks_changed.connect(self._rerun_controls)
        self.result_view.expanded.connect(lambda i: self._expanded_keys.add(
            self.result_proxy.mapToSource(i).internalPointer().row.key))
        self.result_view.collapsed.connect(lambda i: self._expanded_keys.discard(
            self.result_proxy.mapToSource(i).internalPointer().row.key))
        results_layout.addWidget(self.result_view, 1)
        self.result_hint = QLabel('Choose runs to inspect their combined results.')
        self.result_hint.setWordWrap(True)
        self.result_hint.setStyleSheet(f'color:{t.TEXT_MUTED};')
        results_layout.addWidget(self.result_hint)
        result_actions = QHBoxLayout()
        select_visible = QPushButton('Select displayed')
        select_visible.clicked.connect(lambda: self.result_model.check_displayed())
        clear_selected = QPushButton('Clear selection')
        clear_selected.clicked.connect(lambda: self.result_model.check_displayed(False))
        result_actions.addWidget(select_visible)
        result_actions.addWidget(clear_selected)
        result_actions.addStretch()
        self.rerun_button = QPushButton('Prepare re-run')
        self.rerun_button.setIcon(icons.icon('mdi.playlist-plus', t.ACCENT))
        self.rerun_button.clicked.connect(self.prepare_rerun)
        result_actions.addWidget(self.rerun_button)
        results_layout.addLayout(result_actions)
        self.tabs.addTab(results_page, 'Results')
        runs_page = QWidget()
        runs_layout = QVBoxLayout(runs_page)
        runs_layout.setContentsMargins(8, 8, 8, 8)

        self.groups = QTableWidget()
        self.groups.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.groups.setSelectionMode(QAbstractItemView.NoSelection)
        self.groups.verticalHeader().setVisible(False)
        self.groups.setMinimumHeight(150)
        self.tabs.addTab(runs_page, 'Choose runs')
        self.tabs.addTab(self.groups, 'Compare readers')
        right_layout.addWidget(self.tabs, 1)
        split.addWidget(right)
        split.setStretchFactor(1, 1)
        split.setSizes([245, 900])
        layout.addWidget(split, 1)

        title = QHBoxLayout()
        self.runs_title = QLabel()
        self.runs_title.setTextFormat(Qt.RichText)
        self.delta = QLabel()
        self.delta.hide()
        title.addWidget(self.runs_title)
        title.addWidget(self.delta)
        title.addStretch()
        runs_layout.addLayout(title)
        self.tree = QTreeWidget()
        self.tree.setObjectName('QualificationRunsTree')
        self.tree.setRootIsDecorated(False)
        self.tree.setHeaderLabels(['Date', 'Run', 'Results', 'Cases used', 'YAML'])
        self.tree.itemChanged.connect(self.refresh)
        self.tree.setMinimumHeight(140)
        self.tree.setUniformRowHeights(True)
        self.tree.setAlternatingRowColors(True)
        runs_layout.addWidget(self.tree, 1)
        controls = QHBoxLayout()
        self.start_button = QPushButton('Use this run and newer')
        self.start_button.setToolTip('Check the selected run and every newer run with the same YAML; uncheck older runs')
        self.start_button.clicked.connect(self.start_from_selected)
        controls.addWidget(self.start_button)
        selection_controls = [self.tree, self.start_button]
        for label, value in (('Check all', True), ('Clear', False)):
            button = QPushButton(label)
            button.clicked.connect(lambda _=False, value=value: self.check_all(value))
            controls.addWidget(button)
            selection_controls.append(button)
        controls.addStretch()
        runs_layout.addLayout(controls)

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
        bottom.addStretch()
        self.buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        self.buttons.button(QDialogButtonBox.Ok).setText('Update report' if update else 'Create report')
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        bottom.addWidget(self.buttons)
        layout.addWidget(footer)
        self.summary = QLabel()
        self.summary.setWordWrap(True)
        self.summary.setStyleSheet(f'color:{t.TEXT_MUTED};')
        layout.addWidget(self.summary)
        self._initial_reader = current if current in self.reader_names else next(iter(self.reader_names), None)
        self._selection_controls = selection_controls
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
        self.rerun_button.setEnabled(False)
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
        self.result_model.load(index.rows)
        for reader, analysis in analyses.items():
            self._store_analysis(reader, frozenset(selections[reader]), analysis)
        self._set_loading(False)
        if self._initial_reader is not None:
            self.show_reader(self._initial_reader)
        self._refresh_overview()

    def _store_analysis(self, reader, selected, analysis):
        self._analyses[reader] = (selected, analysis)
        self.stats[reader] = analysis.stats
        self.cards[reader].show_stats(analysis.stats, len(selected), analysis.results)

    def _analysis_finished(self):
        worker = self._analysis_worker
        self._analysis_worker = None
        try:
            if self._pending_done is not None:
                result, self._pending_done = self._pending_done, None
                self._pending_readers.clear()
                super().done(result)
                return
            if worker.drafts is not None:
                self._preparing = False
                if worker.error:
                    QMessageBox.warning(self, 'Cannot prepare re-run', worker.error)
                    self._rerun_controls()
                    self._run_pending()
                    self._refresh_overview()
                elif worker.value:
                    self.rerun_request = worker.value
                    self._pending_readers.clear()
                    super().done(self.PREPARE_RERUN)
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
            self.cards[reader].show_stats(self.stats[reader], len(self.selections[reader]),
                                           self._analyses[reader][1].results)
        self._refresh_overview()

    def show_reader(self, reader):
        """Affiche les runs d'un lecteur sans toucher a la selection des autres."""
        if self._index is None:
            self._initial_reader = reader
            return
        self.current = reader
        for name, card in self.cards.items():
            card.set_selected(name == reader)
        self.reader_scroll.ensureWidgetVisible(self.cards[reader])
        self.reader_heading.setText(_name(reader))
        self.runs = self.eligible[reader]
        self._previous = None
        self.delta.hide()
        self.runs_title.setText('Check the runs to combine. The latest executed result wins for each case.')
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
        self._rerun_controls()

    def _present_analysis(self, analysis):
        # Painting a run row emits itemChanged too. Never let decoration or
        # contribution text recursively enter refresh (native stack overflow).
        blocker = QSignalBlocker(self.tree)
        given = analysis.case_contributions
        bold = QFont(self.tree.font())
        bold.setBold(True)
        for entry, item in self.items():
            checked = item.checkState(DATE) == Qt.Checked
            count = given.get(entry.id, 0)
            item.setText(GIVES, (f'{count} case' + ('s' if count != 1 else '') if count else 'Not used')
                         if checked else '—')
            item.setToolTip(GIVES, 'Collected parameter cases whose latest checked result comes from this run.')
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
        self._present_results(analysis)
        del blocker

    def _present_results(self, analysis):
        from collections import Counter
        changed_reader = self._display_reader != self.current
        self._display_reader = self.current
        self.result_model.set_analysis(analysis, clear_checks=changed_reader)
        cover = analysis.stats.cover
        self.coverage_label.setText(f'{cover.cases} cases · {cover.tests} functions · Coverage {cover.percent} %'
                                    f' · {cover.cases_run} executed · {len(self.selections[self.current])} checked runs')
        counts = Counter(r.status for r in analysis.results.values())
        counts[Status.NOT_RUN] = cover.cases - cover.cases_run
        for key, label, status in (('all', 'All', None), ('failed', 'Failed', Status.FAILED),
                                  ('error', 'Error', Status.ERROR), ('not_run', 'Not run', Status.NOT_RUN),
                                  ('passed', 'Passed', Status.PASSED), ('skipped', 'Skipped', Status.SKIPPED)):
            count = cover.cases if status is None else counts[status]
            self.status_buttons[key].setText(f'{label} {count}')
            self.status_buttons[key].setToolTip(f'{count} test cases · {_name(self.current)}')
        self.tabs.setTabText(1, f'Choose runs ({len(self.selections[self.current])})')
        self._filter_results()

    def set_result_filter(self, key):
        self._result_filter = key
        for name, button in self.status_buttons.items():
            button.setChecked(name == key)
        self._filter_results(expand=True)

    def _filter_results(self, *, expand=False):
        if self.result_model.analysis is None:
            return
        expanded = set(self._expanded_keys)
        self.result_proxy.apply(self._result_filter, self.search_results.text())
        if expand or not self._results_initialized:
            from itertools import islice
            for case in islice((n for n in self.nodeids if n in self.result_model.matching), 50):
                node = self.result_model.leaves[case].parent
                while node:
                    expanded.add(node.row.key)
                    node = node.parent
        self._results_initialized = True
        for key in expanded:
            node = self.result_model.nodes.get(key)
            if node:
                index = self.result_proxy.mapFromSource(self.result_model.index_for(node))
                if index.isValid():
                    self.result_view.setExpanded(index, True)
        self.result_view.viewport().update()
        self._rerun_controls()

    def rerun_nodeids(self):
        model = self.result_model
        if model.checked:
            chosen = model.checked
        elif self._result_filter != 'all':
            chosen = model.matching
        else:
            chosen = {case for case in model.matching
                      if model.case_status(case) in (Status.FAILED, Status.ERROR, Status.NOT_RUN)}
        return tuple(nodeid for nodeid in self.nodeids if nodeid in chosen)

    def _rerun_controls(self):
        if not hasattr(self, 'rerun_button'):
            return
        selected = len(self.result_model.checked)
        shown = len(self.result_model.matching)
        hidden = len(self.result_model.checked - self.result_model.matching)
        ids = self.rerun_nodeids()
        if self._preparing:
            label = 'Preparing…'
        elif selected:
            label = f'Prepare selected ({len(ids)})'
        elif self._result_filter != 'all':
            label = f'Prepare displayed ({len(ids)})'
        else:
            label = f'Prepare failed + error + not run ({len(ids)})'
        self.rerun_button.setText(label)
        self.rerun_button.setToolTip(f'Create a new draft for {_name(self.current)} with the archived YAML. '
                                    'No tests are started automatically.')
        self.rerun_button.setEnabled(bool(ids) and self.analysis_ready and not self._preview_error
                                     and not self._preparing)
        hidden_text = f' ({hidden} hidden by filters)' if hidden else ''
        self.result_hint.setText(f'{shown} cases displayed · {selected} selected for re-run{hidden_text}. '
                                 'These checkboxes do not change the report.')
        self.result_view.viewport().update()

    def prepare_rerun(self):
        if self._search_timer.isActive():
            self._search_timer.stop()
            self._filter_results(expand=True)
        if not self.rerun_button.isEnabled():
            return
        from runner.services.tree_results_service import QualificationAnalysisWorker
        self._preparing = True
        drafts = dict(reader=self.current, analysis=self.result_model.analysis, nodeids=self.rerun_nodeids(),
                      yaml=self.yaml, selections=self.selected_runs())
        self._launch_analysis(QualificationAnalysisWorker(index=self._index, drafts=drafts, parent=self))
        self._rerun_controls()
        self._refresh_overview()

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
        self.groups.setHorizontalHeaderLabels(['Group', 'Functions'] + [_name(reader) for reader in readers])
        self.groups.horizontalHeaderItem(1).setToolTip(
            'Each function is counted once, with its worst parameter-case verdict.')
        palette = {'not run': t.TEXT_MUTED, 'done': t.status_color(Status.PASSED)}
        for row, name in enumerate(groups):
            group_item = QTableWidgetItem(name)
            group_item.setToolTip(name)
            self.groups.setItem(row, 0, group_item)
            for column, reader in enumerate(readers, 2):
                state = lookup[reader].get(name)
                if state is None:
                    continue
                if self.groups.item(row, 1) is None:
                    tests = QTableWidgetItem(str(state.tests))
                    tests.setTextAlignment(Qt.AlignCenter)
                    self.groups.setItem(row, 1, tests)
                color = (t.status_color(Status.ERROR) if state.errors else
                         palette.get(state.label) or (t.status_color(Status.FAILED) if state.failed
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
        elif not any(selection.values()):
            text = 'Choose at least one run. You can also prepare the missing tests from Results.'
        elif empty:
            text = 'No results on ' + ', '.join(empty) + ': included in the report as not run.'
        else:
            text = ' · '.join(f'{_name(reader)} {self.stats[reader].cover.percent} %' for reader in selection)
        self.summary.setText(text)
        ok = self.analysis_ready and bool(selection) and any(selection.values())
        button = self.buttons.button(QDialogButtonBox.Ok)
        button.setEnabled(ok)
        button.setToolTip('' if ok else text)
        self._rerun_controls()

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
