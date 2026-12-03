"""Choisir les runs, lire leurs resultats et preparer une reprise ciblee."""
from PySide6.QtCore import Qt, Signal, QTimer, QSignalBlocker
from PySide6.QtGui import QColor, QPainter, QPixmap
from PySide6.QtWidgets import (QAbstractItemView, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFrame,
                               QHBoxLayout, QHeaderView, QLabel, QLineEdit, QPushButton,
                               QGridLayout, QToolButton,
                               QVBoxLayout, QWidget, QTreeView, QMessageBox, QSizePolicy)

from runner.domain import qualification_report as q
from runner.domain.models import Status
from runner.ui import tokens as t, icons
from runner.ui.qualification_results import QualificationResultsModel, QualificationResultsFilter

def _name(reader):
    return reader or 'No reader'


class StatusBar(QWidget):
    """Verdicts empiles ; le vide correspond aux cas non executes."""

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
    """Lecteur compact, present seulement lorsqu'il est inclus."""

    chosen = Signal(object)
    included = Signal(object, bool)

    def __init__(self, reader, checked, parent=None):
        super().__init__(parent)
        self.reader, self.active, self.coverage = reader, checked, 0
        self.setObjectName('QualificationReader')
        layout = QHBoxLayout(self)
        layout.setContentsMargins(5, 3, 5, 3)
        self.button = QPushButton(_name(reader))
        self.button.setFlat(True)
        self.button.setCheckable(True)
        self.button.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        self.button.clicked.connect(lambda: self.chosen.emit(reader))
        layout.addWidget(self.button, 1)
        self.remove = QToolButton()
        self.remove.setIcon(icons.icon('mdi.close', t.TEXT_MUTED))
        self.remove.setToolTip('Remove reader from report; archived runs are kept')
        self.remove.setAccessibleName('Remove ' + _name(reader))
        self.remove.clicked.connect(lambda: self.included.emit(reader, False))
        layout.addWidget(self.remove)
        self.set_selected(False)
        self.setVisible(checked)

    def set_selected(self, selected):
        self.button.setChecked(selected)
        self.setStyleSheet(f'QFrame#QualificationReader {{background:{t.BG_RAISED};'
                           f'border:1px solid {t.ACCENT if selected else t.BORDER}; border-radius:6px;}}')

    def show_stats(self, stats, runs, results):
        from collections import Counter
        self.coverage = stats.cover.percent
        counts = Counter(result.status.label for result in results.values())
        name = self.button.fontMetrics().elidedText(_name(self.reader), Qt.ElideMiddle, 220)
        self.button.setText(f'{name}  {self.coverage} %')
        self.button.setToolTip(_name(self.reader) + '\n' + ' · '.join(
            f'{counts[status.label]} {status.label}' for status in
            (Status.PASSED, Status.FAILED, Status.ERROR, Status.SKIPPED))
            + f' · {stats.cover.cases - stats.cover.cases_run} NOT RUN\n{runs} included runs')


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
        self.runs, self.same = (), {}
        self.eligible, self.selections, self.stats, self.cards = {}, {}, {}, {}
        self.current = None
        self._index = None
        self._analyses = {}
        self._analysis_worker = None
        self._pending_readers = set()
        self._pending_done = None
        self._preview_error = ''
        self._preparing = False
        self._column_widths = {}
        # Small reports remain immediate; large histories never compute in a Qt slot.
        self._background = (len(self.nodeids) >= 2000 or len(self.entries) >= 100
                            or sum(len(e.test_statuses) + len(e.executions) for e in self.entries) >= 10000)
        self.setWindowTitle('Update qualification report' if update else 'Qualification report')
        self.rerun_request = None
        self._expanded_keys = set()
        self._results_initialized = False
        self._checks_by_reader = {}
        self._readers_seen = set(checked)
        self.source_dialog = None
        self._result_filter = 'all'
        self.setMinimumSize(880, 600)
        screen = self.screen().availableGeometry()
        self.resize(min(1180, screen.width() - 40), min(800, screen.height() - 80))
        self.setSizeGripEnabled(True)
        layout = QVBoxLayout(self)
        heading = QLabel('Qualification report')
        heading.setStyleSheet(f'font-size:{t.TEXT_LG + 3}px; font-weight:600;')
        from importlib.resources import files
        brand = QLabel()
        brand.setPixmap(QPixmap(str(files('runner').joinpath('report_assets/in-groupe.png'))).scaled(
            56, 38, Qt.KeepAspectRatio, Qt.SmoothTransformation))
        title_row = QHBoxLayout()
        title_row.addWidget(heading)
        title_row.addStretch()
        title_row.addWidget(brand)
        layout.addLayout(title_row)
        environment = QLabel(f'{workspace} · {yaml_label or "YAML " + (yaml or "none")}')
        environment.setWordWrap(True)
        environment.setStyleSheet(f'color:{t.TEXT_MUTED};')
        layout.addWidget(environment)

        toolbar = QHBoxLayout()
        self.sources_button = QPushButton('Choose runs')
        self.sources_button.setIcon(icons.icon('mdi.layers-outline', t.ACCENT))
        self.sources_button.clicked.connect(self.choose_runs)
        toolbar.addWidget(self.sources_button)
        toolbar.addStretch()
        self.add_reader_button = QPushButton('Add reader')
        self.add_reader_button.setIcon(icons.icon('mdi.plus', t.ACCENT))
        self.add_reader_button.clicked.connect(self.add_reader)
        toolbar.addWidget(self.add_reader_button)
        self.add_runs_button = QPushButton('Add runs')
        self.add_runs_button.setIcon(icons.icon('mdi.plus', t.ACCENT))
        self.add_runs_button.clicked.connect(self.choose_runs)
        toolbar.addWidget(self.add_runs_button)
        layout.addLayout(toolbar)
        self.reader_holder = QWidget()
        self.reader_layout = QGridLayout(self.reader_holder)
        self.reader_layout.setContentsMargins(0, 0, 0, 0)
        self.reader_layout.setSpacing(6)
        checked = set(checked)
        for reader in self.reader_names:
            card = ReaderCard(reader, reader in checked, self.reader_holder)
            card.chosen.connect(self.show_reader)
            card.included.connect(self._reader_included)
            self.cards[reader] = card
        layout.addWidget(self.reader_holder)
        self.reader_heading = QLabel('Loading history…')
        self.reader_heading.setWordWrap(True)
        self.reader_heading.setStyleSheet('font-weight:600;')
        layout.addWidget(self.reader_heading)
        self.coverage_label = QLabel()
        layout.addWidget(self.coverage_label)
        self.coverage_bar = StatusBar()
        layout.addWidget(self.coverage_bar)
        results_layout = layout
        status_row = QHBoxLayout()
        self.status_buttons = {}
        for key, label, status in (('all', 'All', None), ('problems', 'To re-run', None), ('failed', 'Failed', Status.FAILED),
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
        search_row = QHBoxLayout()
        search_row.addWidget(self.search_results, 1)
        self.differences = QCheckBox('Differences only')
        self.differences.toggled.connect(lambda *_: self._filter_results(expand=True))
        search_row.addWidget(self.differences)
        results_layout.addLayout(search_row)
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
        self.result_view.header().setStretchLastSection(False)
        self.result_view.header().setSectionResizeMode(0, QHeaderView.Stretch)
        self.result_view.header().setTextElideMode(Qt.ElideMiddle)
        self.result_view.header().sectionResized.connect(self._remember_width)
        self.result_view.doubleClicked.connect(self.show_case_sources)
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
        self.rerun_all_button = QPushButton('All readers…')
        self.rerun_all_button.clicked.connect(lambda: self.prepare_rerun(all_readers=True))
        result_actions.addWidget(self.rerun_all_button)
        self.rerun_button = QPushButton('Prepare re-run')
        self.rerun_button.setIcon(icons.icon('mdi.playlist-plus', t.ACCENT))
        self.rerun_button.clicked.connect(lambda: self.prepare_rerun())
        result_actions.addWidget(self.rerun_button)
        results_layout.addLayout(result_actions)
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
        self._initial_reader = current if current in checked else next(
            (r for r in self.reader_names if r in checked), None)
        self._selection_controls = [self.sources_button, self.add_runs_button, self.add_reader_button]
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
            self._run_pending()

    def _arrange_readers(self):
        active = self.selected_readers()
        self._readers_seen.update(active)
        if getattr(self, '_arranged_readers', None) == active:
            return
        self._arranged_readers = active
        # References conservees : ne jamais relire layout.itemAt avec PySide.
        for card in self.cards.values():
            self.reader_layout.removeWidget(card)
            card.setVisible(card.active)
        for i, reader in enumerate(self.selected_readers()):
            self.reader_layout.addWidget(self.cards[reader], i // 3, i % 3)

    def _reader_included(self, reader, checked):
        self.cards[reader].active = checked
        self._arrange_readers()
        if not checked and self.current == reader:
            self._checks_by_reader[reader] = set(self.result_model.checked)
            remaining = self.selected_readers()
            self.current = None
            self.result_model.checked.clear()
            if remaining:
                self.show_reader(remaining[0])
        self._refresh_overview()

    def show_reader(self, reader):
        """Les filtres et la reprise ciblent ce lecteur ; les autres restent visibles."""
        if self._index is None:
            self._initial_reader = reader
            return
        if self.current is not None:
            self._checks_by_reader[self.current] = set(self.result_model.checked)
        self.current = reader
        self.result_model.checked = set(self._checks_by_reader.get(reader, ()))
        for name, card in self.cards.items():
            card.set_selected(name == reader)
        self.reader_heading.setText('Filter / re-run: ' + _name(reader))
        self.runs = self.eligible[reader]
        self._pending_readers.add(reader)
        self._run_pending()
        self._refresh_overview()

    def choose_runs(self):
        if not self.analysis_ready:
            return
        from runner.ui.qualification_sources import QualificationRunsDialog
        dialog = QualificationRunsDialog(self)
        self.source_dialog = dialog
        if dialog.exec() == QDialog.Accepted:
            self.set_runs(dialog.selected())
        self.source_dialog = None
        dialog.deleteLater()

    def set_runs(self, chosen):
        """Appliquer une fois tous les choix, sans recalcul a chaque case cochee."""
        for reader in self.reader_names:
            self.selections[reader] = set(chosen.get(reader, ()))
            if self.selections[reader]:
                self.cards[reader].active = True
            self._pending_readers.add(reader)
        self._arrange_readers()
        if self.current not in self.selected_readers() and self.selected_readers():
            self.show_reader(self.selected_readers()[0])
        else:
            self._run_pending()
            self._refresh_overview()

    def add_reader(self):
        if not self.analysis_ready:
            return
        from runner.ui.qualification_sources import QualificationReaderDialog
        dialog = QualificationReaderDialog(self)
        self.source_dialog = dialog
        if dialog.exec() == QDialog.Accepted:
            reader = dialog.reader.currentData()
            if reader in self.cards:
                self.cards[reader].active = True
                self.selections[reader] = dialog.selected_runs()
                self._arrange_readers()
                self.show_reader(reader)
                self.set_result_filter('all')
        self.source_dialog = None
        dialog.deleteLater()

    # -- API utilisee par l'exporteur ----------------------------------------

    def selected_runs(self, reader=None):
        reader = self.current if reader is None else reader
        return tuple(entry for entry in self.eligible.get(reader, ()) if entry.id in self.selections.get(reader, ()))

    def selected_readers(self):
        return tuple(reader for reader in self.reader_names if self.cards[reader].active)

    def selection(self):
        """Runs retenus de chaque lecteur inclus."""
        return {reader: self.selected_runs(reader) for reader in self.selected_readers()}

    def known(self):
        return {reader: tuple(entry.id for entry in self.eligible[reader]) for reader in self.selected_readers()}

    def selected_level(self):
        return self.level.currentText()

    # -- Actions --------------------------------------------------------------

    def check_all(self, checked):
        if self.current is None:
            return
        self.selections[self.current] = {e.id for e in self.runs} if checked else set()
        self._pending_readers.add(self.current)
        self._run_pending()
        self._refresh_overview()

    def _present_analysis(self, analysis):
        self._present_results(analysis)

    def _present_results(self, analysis):
        from collections import Counter
        self.result_model.set_analysis(analysis)
        cover = analysis.stats.cover
        self.coverage_label.setText(f'{cover.cases} cases · {cover.tests} functions · Coverage {cover.percent} %'
                                    f' · {cover.cases_run} executed · {len(self.selections[self.current])} checked runs')
        counts = Counter(r.status for r in analysis.results.values())
        counts[Status.NOT_RUN] = cover.cases - cover.cases_run
        for key, label, status in (('all', 'All', None), ('problems', 'To re-run', None), ('failed', 'Failed', Status.FAILED),
                                  ('error', 'Error', Status.ERROR), ('not_run', 'Not run', Status.NOT_RUN),
                                  ('passed', 'Passed', Status.PASSED), ('skipped', 'Skipped', Status.SKIPPED)):
            count = (sum(counts[s] for s in (Status.FAILED, Status.ERROR, Status.NOT_RUN)) if key == 'problems'
                     else cover.cases if status is None else counts[status])
            self.status_buttons[key].setText(f'{label} {count}')
            self.status_buttons[key].setToolTip(f'{count} test cases · {_name(self.current)}')
        total = max(1, cover.cases)
        self.coverage_bar.set_parts(tuple((counts[status] / total, t.status_color(status)) for status in
                                          (Status.PASSED, Status.FAILED, Status.ERROR, Status.SKIPPED)))
        self._filter_results()

    def set_result_filter(self, key):
        self._result_filter = key
        for name, button in self.status_buttons.items():
            button.setChecked(name == key)
        self._filter_results(expand=True)

    def _filter_results(self, *, expand=False):
        if self.result_model.analysis is None:
            self.result_model.matching.clear()
            self.result_model.visible.clear()
            self.result_proxy.invalidateFilter()
            self._rerun_controls()
            return
        expanded = set(self._expanded_keys)
        self.result_proxy.apply(self._result_filter, self.search_results.text(), self.differences.isChecked())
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
                                     and not self._preparing and self.current in self.selected_readers())
        self.rerun_all_button.setVisible(len(self.selected_readers()) > 1)
        self.rerun_all_button.setEnabled(self.analysis_ready and not self._preparing and not self._preview_error)
        hidden_text = f' ({hidden} hidden by filters)' if hidden else ''
        self.result_hint.setText(f'{shown} cases displayed · {selected} selected for re-run{hidden_text}. '
                                 'These checkboxes do not change the report.')
        self.result_view.viewport().update()

    def prepare_rerun(self, *, confirm=True, all_readers=False):
        if self._search_timer.isActive():
            self._search_timer.stop()
            self._filter_results(expand=True)
        if not self.analysis_ready or self._preparing:
            return
        jobs = []
        targets = self.selected_readers() if all_readers else (self.current,)
        for reader in targets:
            if reader not in self.selected_readers():
                continue
            analysis = self._analyses[reader][1]
            if not all_readers:
                ids = self.rerun_nodeids()
            else:
                checked = self.result_model.checked if reader == self.current else self._checks_by_reader.get(reader)
                ids = tuple(n for n in self.nodeids if n in checked) if checked else tuple(
                    n for n in self.nodeids if n not in analysis.results
                    or analysis.results[n].status in (Status.FAILED, Status.ERROR))
            if ids:
                jobs.append(dict(reader=reader, analysis=analysis, nodeids=ids,
                                 yaml=self.yaml, selections=self.selected_runs(reader)))
        if not jobs:
            return
        if confirm and not self._confirm_rerun(jobs):
            return
        from runner.services.tree_results_service import QualificationAnalysisWorker
        self._preparing = True
        self._launch_analysis(QualificationAnalysisWorker(index=self._index, drafts=tuple(jobs), parent=self))
        self._rerun_controls()
        self._refresh_overview()

    def _confirm_rerun(self, jobs):
        from collections import Counter
        dialog = QDialog(self)
        dialog.setWindowTitle('Prepare re-run')
        dialog.resize(620, 250)
        layout = QVBoxLayout(dialog)
        for job in jobs:
            reader, analysis, ids = job['reader'], job['analysis'], job['nodeids']
            counts = Counter(analysis.results[n].status if n in analysis.results else Status.NOT_RUN for n in ids)
            label = QLabel(f'{_name(reader)} · {len(ids)} cases')
            label.setWordWrap(True)
            layout.addWidget(label)
            detail = QLabel(' · '.join(f'{count} {status.label}' for status, count in counts.items()))
            detail.setWordWrap(True)
            layout.addWidget(detail)
        layout.addWidget(QLabel('Archived YAML · new run drafts · no tests start automatically'))
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.button(QDialogButtonBox.Ok).setText('Prepare runs')
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        self.source_dialog = dialog
        accepted = dialog.exec() == QDialog.Accepted
        self.source_dialog = None
        dialog.deleteLater()
        return accepted

    def _refresh_overview(self):
        if self._index is None or self._preview_error:
            return
        readers = self.selected_readers()
        self._arrange_readers()
        self.sources_button.setText(f'Choose runs ({sum(len(self.selections[r]) for r in readers)})')
        self.add_reader_button.setEnabled(self.analysis_ready and len(readers) < len(self.reader_names))
        self.add_runs_button.setEnabled(self.analysis_ready)
        self.sources_button.setEnabled(self.analysis_ready)
        self.differences.setEnabled(len(readers) > 1 and self.analysis_ready)
        self.result_view.setEnabled(self.analysis_ready and bool(readers))
        self.search_results.setEnabled(self.analysis_ready and bool(readers))
        for button in self.status_buttons.values():
            button.setEnabled(self.analysis_ready and bool(readers))
        if len(readers) < 2 and self.differences.isChecked():
            self.differences.setChecked(False)
        if self.analysis_ready:
            analyses = {r: self._analyses[r][1] for r in readers}
            if not readers:
                self.result_model.set_analysis(None)
                self.result_model.checked.clear()
                self.reader_heading.setText('Add a reader to begin')
                self.coverage_label.clear()
                self.coverage_bar.set_parts(())
                self.current = None
            changed_columns = readers != self.result_model.readers
            header_blocker = QSignalBlocker(self.result_view.header())
            self.result_model.set_comparison(readers, analyses, self.current)
            if changed_columns:
                for col in range(1, self.result_model.columnCount()):
                    self.result_view.header().setSectionResizeMode(col, QHeaderView.Interactive)
                    reader = readers[col - 1]
                    width = min(340, max(185, self.result_view.header().fontMetrics().horizontalAdvance(
                        _name(reader)) + 36))
                    self.result_view.setColumnWidth(col, self._column_widths.get(reader, width))
            del header_blocker
            self._filter_results()
        selection = self.selection()
        empty = [_name(reader) for reader, runs in selection.items() if not runs]
        if not self.analysis_ready:
            text = 'Updating coverage…'
        elif not selection:
            text = 'Add a reader or choose runs.'
        elif not any(selection.values()):
            text = 'No runs selected. All requested cases are NOT RUN.'
        elif empty:
            text = 'No results on ' + ', '.join(empty) + ': included in the report as not run.'
        else:
            text = ' · '.join(f'{_name(reader)} {self.stats[reader].cover.percent} %' for reader in selection)
        self.summary.setText(text)
        ok = self.analysis_ready and bool(selection) and any(selection.values())
        self.buttons.button(QDialogButtonBox.Ok).setEnabled(ok)
        self._rerun_controls()

    def _remember_width(self, column, _old, width):
        readers = self.result_model.readers
        if 0 < column <= len(readers):
            self._column_widths[readers[column - 1]] = width

    def show_case_sources(self, index):
        if not index.isValid() or not self.analysis_ready:
            return
        node = self.result_proxy.mapToSource(index).internalPointer()
        dialog = QDialog(self)
        dialog.setWindowTitle('Result sources')
        dialog.resize(640, 300)
        layout = QVBoxLayout(dialog)
        title = QLabel(node.row.path)
        title.setWordWrap(True)
        layout.addWidget(title)
        for reader in self.selected_readers():
            status, label, color, done, source, sources, total = self.result_model.summary(node, reader)
            verdict = QLabel(f'{_name(reader)} · {label} · {done}/{total} cases executed')
            verdict.setStyleSheet(f'color:{color};')
            layout.addWidget(verdict)
            detail = QLabel(f'{q.run_label(source)} · {q.run_date(source)}' if source else
                            f'{sources} source runs' if sources else 'No executed result in the included runs')
            detail.setWordWrap(True)
            layout.addWidget(detail)
        buttons = QDialogButtonBox(QDialogButtonBox.Close)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        self.source_dialog = dialog
        dialog.exec()
        self.source_dialog = None
        dialog.deleteLater()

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
