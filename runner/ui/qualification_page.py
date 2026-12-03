"""Page Qualification : suivre une version au quotidien, sans fabriquer de rapport.

A gauche les qualifications ; au centre la couverture de chaque lecteur et
l'arbre groupes x lecteurs, filtrable ; a droite le detail de la ligne choisie,
avec son ticket Jira et son commentaire. Les runs archives l'alimentent seuls ;
les actions lancent un run classique sur ce qui manque ou a echoue.
"""
from datetime import datetime
import time

from PySide6.QtCore import QAbstractItemModel, QDate, QDateTime, QModelIndex, QRectF, QSortFilterProxyModel, Qt, QTime, QTimer
from PySide6.QtGui import QAction, QBrush, QColor, QFont, QPainter
from PySide6.QtWidgets import (QAbstractItemView, QButtonGroup, QCheckBox, QDateEdit, QDialog, QDialogButtonBox,
                               QFormLayout, QFrame, QHBoxLayout, QHeaderView, QLabel, QLineEdit, QListWidget,
                               QListWidgetItem, QMenu, QMessageBox, QPlainTextEdit, QPushButton, QSplitter,
                               QStyledItemDelegate, QToolButton, QTreeView, QTreeWidget, QTreeWidgetItem,
                               QVBoxLayout, QWidget)

from runner.domain import qualification_store as qs
from runner.domain.disabled_tests import workspace_key
from runner.domain.models import Kind, Status
from runner.domain.qualification_report import fingerprint, run_date, run_label
from runner.ui import icons, tokens as t

FILTERS = (('all', 'All'), ('failed', 'Failed'), ('missing', 'Not run'), ('disagree', 'Readers disagree'))
STATE_COLORS = {'done': Status.PASSED, 'failed': Status.FAILED, 'partial': Status.SKIPPED,
                'skipped': Status.SKIPPED, 'missing': None}


def _name(reader):
    return reader or 'No reader'


def _state_color(state):
    status = STATE_COLORS.get(state)
    return t.TEXT_MUTED if status is None else t.status_color(status)


def _muted(text, wrap=False):
    label = QLabel(text)
    label.setStyleSheet(f'color:{t.TEXT_MUTED};')
    label.setWordWrap(wrap)
    return label


# ---------------------------------------------------------------------------
# Modele de l'arbre
# ---------------------------------------------------------------------------

class BoardModel(QAbstractItemModel):
    """Arbre sur les noeuds du domaine : aucune copie par cellule, meme a 30000 tests."""

    NodeRole = Qt.UserRole + 1
    StateRole = Qt.UserRole + 2

    def __init__(self, parent=None):
        super().__init__(parent)
        self.board, self.readers, self.notes = None, (), {}

    def set_board(self, board, readers, notes):
        self.beginResetModel()
        self.board, self.readers, self.notes = board, tuple(readers), notes
        self.endResetModel()

    def node(self, index):
        return index.internalPointer() if index.isValid() else None

    def columns(self):
        return ['Name', 'Tests'] + [_name(r) for r in self.readers] + ['Jira', 'Comment']

    def columnCount(self, parent=QModelIndex()):
        return len(self.columns())

    def rowCount(self, parent=QModelIndex()):
        if self.board is None or parent.column() > 0:
            return 0
        node = self.node(parent)
        return len(node.children if node else self.board.roots)

    def index(self, row, column, parent=QModelIndex()):
        if self.board is None or not self.hasIndex(row, column, parent):
            return QModelIndex()
        node = self.node(parent)
        children = node.children if node else self.board.roots
        return self.createIndex(row, column, children[row])

    def parent(self, index):
        node = self.node(index)
        if node is None or node.parent is None:
            return QModelIndex()
        parent = node.parent
        siblings = parent.parent.children if parent.parent else self.board.roots
        return self.createIndex(siblings.index(parent), 0, parent)

    def headerData(self, section, orientation, role=Qt.DisplayRole):
        if orientation == Qt.Horizontal and role == Qt.DisplayRole:
            return self.columns()[section]
        return None

    def data(self, index, role=Qt.DisplayRole):
        node = self.node(index)
        if node is None:
            return None
        column = index.column()
        if role == self.NodeRole:
            return node
        reader_columns = range(2, 2 + len(self.readers))
        if column in reader_columns:
            cell = node.cells[self.readers[column - 2]]
            if role == Qt.DisplayRole:
                return cell.label(node.leaf)
            if role == self.StateRole:
                return cell.state
            return None
        if role == Qt.DisplayRole:
            if column == 0:
                return node.name
            if column == 1:
                cell = next(iter(node.cells.values()), None)
                if cell is None:
                    return ''
                return '' if node.kind is Kind.CASE else str(cell.tests if not node.leaf else len(node.cases))
            note = self.notes.get(node.key, {})
            text = note.get('jira' if column == 2 + len(self.readers) else 'comment', '')
            return text.splitlines()[0] if text else ''
        if role == Qt.FontRole and column == 0 and not node.leaf:
            font = QFont()
            font.setBold(True)
            return font
        if role == Qt.ForegroundRole and column == 2 + len(self.readers):
            return QBrush(QColor(t.ACCENT))
        if role == Qt.ToolTipRole and column == 0:
            return node.path
        if role == Qt.TextAlignmentRole and column == 1:
            return int(Qt.AlignCenter)
        return None

    def index_of(self, node, column=0):
        siblings = node.parent.children if node.parent else self.board.roots
        return self.createIndex(siblings.index(node), column, node)

    def refresh_notes(self, key):
        """Repeint les colonnes Jira et Comment de la ligne annotee."""
        node = self.board.nodes.get(key) if self.board else None
        if node is not None:
            self.dataChanged.emit(self.index_of(node, 2 + len(self.readers)),
                                  self.index_of(node, 3 + len(self.readers)))


class BoardFilter(QSortFilterProxyModel):
    """Filtres d'un clic et recherche ; un parent reste visible si un enfant correspond."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.mode, self.text = 'all', ''
        self.setRecursiveFilteringEnabled(True)
        self.setAutoAcceptChildRows(True)

    def set_filter(self, mode=None, text=None):
        if mode is not None:
            self.mode = mode
        if text is not None:
            self.text = text.strip().casefold()
        # invalidateFilter est depreciee depuis Qt 6.10 ; la CI reste en 6.8.
        if hasattr(self, 'beginFilterChange'):
            self.beginFilterChange()
            self.endFilterChange()
        else:
            self.invalidateFilter()

    def filterAcceptsRow(self, row, parent):
        index = self.sourceModel().index(row, 0, parent)
        node = self.sourceModel().node(index)
        if node is None:
            return False
        if self.text and self.text not in node.name.casefold():
            return False
        if self.mode == 'all':
            return True
        if not node.leaf:
            return False
        if self.mode == 'failed':
            return any(cell.verdict in qs.BAD for cell in node.cells.values())
        if self.mode == 'missing':
            return node.incomplete
        return node.disagree


class StateDelegate(QStyledItemDelegate):
    """Pastille coloree par lecteur ; la feuille de style ne couvre pas les fonds de cellule."""

    def paint(self, painter, option, index):
        state = index.data(BoardModel.StateRole)
        if state is None:
            super().paint(painter, option, index)
            return
        color = QColor(_state_color(state))
        painter.save()
        painter.setRenderHint(QPainter.Antialiasing)
        rect = QRectF(option.rect).adjusted(4, 3, -4, -3)
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor(t.blend(color.name(), t.BG_SURFACE, 0.18)))
        painter.drawRoundedRect(rect, 4, 4)
        painter.setPen(color)
        font = QFont(option.font)
        font.setBold(state != 'missing')
        painter.setFont(font)
        painter.drawText(rect, Qt.AlignCenter, index.data(Qt.DisplayRole) or '')
        painter.restore()


class CoverageBar(QWidget):
    """Barre empilee : reussis, echecs, ignores ; le vide reste a lancer."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedHeight(8)
        self.parts = ()

    def set_parts(self, parts):
        self.parts = tuple(parts)
        self.update()

    def paintEvent(self, _event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor(t.BG_INPUT))
        painter.drawRoundedRect(self.rect(), 4, 4)
        x = 0.0
        for share, color in self.parts:
            width = share * self.width()
            painter.setBrush(QColor(color))
            painter.drawRect(QRectF(x, 0, width, self.height()))
            x += width
        painter.end()


class ReaderSummary(QFrame):
    """Un lecteur en une ligne : couverture, barre et echecs."""

    def __init__(self, reader, parent=None):
        super().__init__(parent)
        self.setObjectName('QualificationReader')
        self.setStyleSheet(f'QFrame#QualificationReader {{background:{t.BG_RAISED}; border:1px solid {t.BORDER};'
                           f' border-radius:{t.RADIUS_LG}px;}}')
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 8, 12, 8)
        layout.setSpacing(4)
        top = QHBoxLayout()
        title = QLabel(_name(reader))
        title.setStyleSheet('font-weight:600;')
        self.percent = QLabel()
        self.percent.setStyleSheet(f'font-size:{t.TEXT_LG + 5}px; font-weight:700;')
        top.addWidget(title)
        top.addStretch()
        top.addWidget(self.percent)
        layout.addLayout(top)
        self.bar = CoverageBar()
        layout.addWidget(self.bar)
        self.legend = QLabel()
        self.legend.setTextFormat(Qt.RichText)
        layout.addWidget(self.legend)

    def show_cell(self, cell, runs):
        self.percent.setText(f'{cell.percent} %')
        tests = max(1, cell.tests)
        passed = cell.complete - cell.failed - cell.skipped
        self.bar.set_parts(((max(0, passed) / tests, t.status_color(Status.PASSED)),
                            (cell.failed / tests, t.status_color(Status.FAILED)),
                            (cell.skipped / tests, t.status_color(Status.SKIPPED)),
                            ((cell.run - cell.complete) / tests, t.blend(t.status_color(Status.SKIPPED), t.BG_INPUT, 0.45))))
        failed = (f'<span style="color:{t.status_color(Status.FAILED)}">{cell.failed} failed</span>'
                  if cell.failed else '0 failed')
        self.legend.setText(f'<span style="color:{t.TEXT_MUTED}">{cell.run}/{cell.tests} tests run · {failed}'
                            f' · {cell.tests - cell.run} not run · {runs} run{"s" if runs != 1 else ""}</span>')


# ---------------------------------------------------------------------------
# Dialogues
# ---------------------------------------------------------------------------

class NewQualificationDialog(QDialog):
    def __init__(self, parent, readers, previous=None):
        super().__init__(parent)
        self.setWindowTitle('New qualification')
        layout = QVBoxLayout(self)
        form = QFormLayout()
        self.name = QLineEdit()
        self.name.setPlaceholderText('FW 2.1')
        self.name.setMaxLength(80)
        form.addRow('Name', self.name)
        self.readers = QListWidget()
        self.readers.setMaximumHeight(140)
        for reader in readers:
            item = QListWidgetItem(_name(reader))
            item.setData(Qt.UserRole, reader)
            item.setFlags(item.flags() | Qt.ItemIsUserCheckable)
            item.setCheckState(Qt.Checked)
            self.readers.addItem(item)
        form.addRow('Readers', self.readers)
        self.since = QDateEdit(QDate.currentDate())
        self.since.setCalendarPopup(True)
        self.since.setDisplayFormat('yyyy-MM-dd')
        form.addRow('Count runs from', self.since)
        layout.addLayout(form)
        layout.addWidget(_muted('Every run archived from this date with the current YAML on these readers counts '
                                'automatically. Pick an earlier date to reuse runs already made.', wrap=True))
        self.copy_notes = QCheckBox(f'Reuse Jira tickets and comments from {previous}' if previous else '')
        self.copy_notes.setChecked(bool(previous))
        self.copy_notes.setVisible(bool(previous))
        layout.addWidget(self.copy_notes)
        self.error = QLabel()
        self.error.setStyleSheet(f'color:{t.status_color(Status.FAILED)};')
        self.error.hide()
        layout.addWidget(self.error)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.button(QDialogButtonBox.Ok).setText('Create')
        buttons.accepted.connect(self._accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self.resize(460, 380)

    def selected_readers(self):
        return tuple(self.readers.item(i).data(Qt.UserRole) for i in range(self.readers.count())
                     if self.readers.item(i).checkState() == Qt.Checked)

    def since_timestamp(self):
        return QDateTime(self.since.date(), QTime(0, 0)).toSecsSinceEpoch()

    def _accept(self):
        if not self.name.text().strip():
            self.error.setText('Give the qualification a name, for example FW 2.1.')
        elif not self.selected_readers():
            self.error.setText('Choose at least one reader.')
        else:
            self.accept()
            return
        self.error.show()


class RunsDialog(QDialog):
    """Runs pris en compte, par lecteur ; decocher ecarte un run douteux."""

    def __init__(self, parent, tracker, entries):
        super().__init__(parent)
        self.setWindowTitle('Runs used')
        self.resize(760, 480)
        layout = QVBoxLayout(self)
        layout.addWidget(_muted('Runs are added automatically. Uncheck a run to leave it out, '
                                'for example after a bench problem.', wrap=True))
        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(['Run', 'Date', 'Results'])
        excluded = set(tracker.qualification.excluded)
        for reader in tracker.qualification.readers:
            parent = QTreeWidgetItem([_name(reader), '', ''])
            parent.setFirstColumnSpanned(True)
            self.tree.addTopLevelItem(parent)
            for entry in reversed(tracker.eligible(entries, reader, ignore_exclusions=True)):
                item = QTreeWidgetItem([run_label(entry), run_date(entry), entry.summary])
                item.setData(0, Qt.UserRole, qs.run_key(entry))
                item.setFlags(item.flags() | Qt.ItemIsUserCheckable)
                item.setCheckState(0, Qt.Unchecked if qs.run_key(entry) in excluded else Qt.Checked)
                parent.addChild(item)
            parent.setExpanded(True)
        for column in range(3):
            self.tree.resizeColumnToContents(column)
        layout.addWidget(self.tree)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def excluded(self):
        keys = []
        for i in range(self.tree.topLevelItemCount()):
            parent = self.tree.topLevelItem(i)
            for j in range(parent.childCount()):
                if parent.child(j).checkState(0) == Qt.Unchecked:
                    keys.append(parent.child(j).data(0, Qt.UserRole))
        return tuple(keys)


# ---------------------------------------------------------------------------
# Page
# ---------------------------------------------------------------------------

class QualificationPage(QWidget):
    def __init__(self, history, window, store=None):
        super().__init__(window)
        self.history, self.window = history, window
        self.store = store or qs.QualificationStore(history.racine.parent / 'qualifications')
        self.qualifications, self.trackers, self.boards = [], {}, {}
        self.current = None
        self._dirty = True
        self._loading_note = False
        self._note_key = None
        self._save_timer = QTimer(self)
        self._save_timer.setSingleShot(True)
        self._save_timer.setInterval(400)
        self._save_timer.timeout.connect(self._save_note)

        root = QHBoxLayout(self)
        root.setContentsMargins(t.SPACE_4, t.SPACE_4, t.SPACE_4, t.SPACE_4)
        splitter = QSplitter(Qt.Horizontal)
        splitter.addWidget(self._build_list())
        splitter.addWidget(self._build_board())
        splitter.addWidget(self._build_detail())
        splitter.setStretchFactor(1, 1)
        splitter.setSizes([210, 900, 290])
        root.addWidget(splitter)

    # -- Construction ---------------------------------------------------------

    def _build_list(self):
        panel = QWidget()
        column = QVBoxLayout(panel)
        column.setContentsMargins(0, 0, 0, 0)
        title = QLabel('Qualifications')
        title.setStyleSheet('font-weight:600;')
        column.addWidget(title)
        self.new_button = QPushButton('New qualification')
        self.new_button.setIcon(icons.icon('mdi.plus', t.TEXT_MUTED))
        self.new_button.clicked.connect(self.new_qualification)
        column.addWidget(self.new_button)
        self.list = QListWidget()
        self.list.currentRowChanged.connect(self._select_row)
        column.addWidget(self.list, 1)
        return panel

    def _build_board(self):
        panel = QWidget()
        column = QVBoxLayout(panel)
        column.setContentsMargins(t.SPACE_2, 0, t.SPACE_2, 0)
        head = QHBoxLayout()
        self.title = QLabel()
        self.title.setStyleSheet(f'font-size:{t.TEXT_LG + 4}px; font-weight:700;')
        head.addWidget(self.title)
        head.addStretch()
        self.runs_button = QPushButton('Runs used…')
        self.runs_button.clicked.connect(self.edit_runs)
        head.addWidget(self.runs_button)
        self.more_button = QToolButton()
        self.more_button.setText('…')
        self.more_button.setPopupMode(QToolButton.InstantPopup)
        self.more_menu = QMenu(self.more_button)
        self.close_action = self.more_menu.addAction('Close qualification', self.toggle_closed)
        self.delete_action = self.more_menu.addAction('Delete qualification', self.delete_qualification)
        self.more_button.setMenu(self.more_menu)
        head.addWidget(self.more_button)
        column.addLayout(head)
        self.meta = _muted('', wrap=True)
        column.addWidget(self.meta)
        self.banner = QLabel()
        self.banner.setWordWrap(True)
        self.banner.setStyleSheet(f'color:{t.status_color(Status.SKIPPED)};')
        self.banner.hide()
        column.addWidget(self.banner)
        self.readers_row = QHBoxLayout()
        self.readers_row.setSpacing(t.SPACE_2)
        self._reader_widgets = []
        column.addLayout(self.readers_row)

        bar = QHBoxLayout()
        self.filter_group = QButtonGroup(self)
        self.filter_buttons = {}
        for key, label in FILTERS:
            button = QPushButton(label)
            button.setCheckable(True)
            button.setChecked(key == 'all')
            button.clicked.connect(lambda _=False, key=key: self.proxy.set_filter(mode=key))
            self.filter_group.addButton(button)
            self.filter_buttons[key] = button
            bar.addWidget(button)
        bar.addSpacing(t.SPACE_2)
        self.search = QLineEdit()
        self.search.setPlaceholderText('Search a group or a test…')
        self.search.setClearButtonEnabled(True)
        # Filtrer 30000 tests prend environ une seconde : on attend la fin
        # de la frappe plutot que de refiltrer a chaque lettre.
        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(300)
        self._search_timer.timeout.connect(lambda: self._search(self.search.text()))
        self.search.textChanged.connect(lambda _: self._search_timer.start())
        bar.addWidget(self.search, 1)
        column.addLayout(bar)

        self.model = BoardModel(self)
        self.proxy = BoardFilter(self)
        self.proxy.setSourceModel(self.model)
        self.view = QTreeView()
        self.view.setModel(self.proxy)
        self.view.setItemDelegate(StateDelegate(self.view))
        self.view.setUniformRowHeights(True)
        self.view.setAlternatingRowColors(False)
        self.view.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.view.selectionModel().currentChanged.connect(lambda current, _: self._show_detail(current))
        column.addWidget(self.view, 1)

        actions = QHBoxLayout()
        self.missing_button = QPushButton('Run missing')
        self.missing_button.setIcon(icons.icon('mdi.play', t.TEXT_MUTED))
        self.failed_button = QPushButton('Rerun failed')
        self.failed_button.setIcon(icons.icon('mdi.replay', t.TEXT_MUTED))
        actions.addWidget(self.missing_button)
        actions.addWidget(self.failed_button)
        actions.addStretch()
        column.addLayout(actions)

        self.empty = QLabel('Create a qualification to follow a version: every run you archive on its readers '
                            'counts automatically.')
        self.empty.setWordWrap(True)
        self.empty.setAlignment(Qt.AlignCenter)
        self.empty.setStyleSheet(f'color:{t.TEXT_MUTED}; padding:40px;')
        column.addWidget(self.empty)
        self.board_widgets = [self.title, self.runs_button, self.more_button, self.meta, self.view,
                              self.missing_button, self.failed_button, self.search,
                              *self.filter_buttons.values()]
        return panel

    def _build_detail(self):
        panel = QWidget()
        column = QVBoxLayout(panel)
        column.setContentsMargins(t.SPACE_2, 0, 0, 0)
        self.detail_title = QLabel('Select a row')
        self.detail_title.setStyleSheet('font-weight:600;')
        self.detail_title.setWordWrap(True)
        column.addWidget(self.detail_title)
        self.detail_path = _muted('', wrap=True)
        column.addWidget(self.detail_path)
        self.detail_body = QLabel()
        self.detail_body.setTextFormat(Qt.RichText)
        self.detail_body.setWordWrap(True)
        self.detail_body.setAlignment(Qt.AlignTop)
        column.addWidget(self.detail_body)
        column.addWidget(_muted('Jira ticket'))
        self.jira = QLineEdit()
        self.jira.setPlaceholderText('CARD-1423 or a Jira link')
        self.jira.textEdited.connect(self._note_edited)
        column.addWidget(self.jira)
        column.addWidget(_muted('Comment'))
        self.comment = QPlainTextEdit()
        self.comment.textChanged.connect(self._note_edited)
        column.addWidget(self.comment, 1)
        self.saved = _muted('')
        column.addWidget(self.saved)
        self._set_detail_enabled(False)
        return panel

    # -- Donnees --------------------------------------------------------------

    def context(self):
        return self.window._selected_run_context()

    def history_changed(self):
        """Appele apres l'archivage d'un run : rafraichi seulement si la page est visible."""
        self._dirty = True
        if self.isVisible():
            self.refresh()

    def refresh(self):
        selected = self.current.id if self.current else None
        self.qualifications = self.store.all()
        self.list.blockSignals(True)
        self.list.clear()
        for q in self.qualifications:
            state = 'in progress' if q.open else f'closed {datetime.fromtimestamp(q.closed):%Y-%m-%d}'
            item = QListWidgetItem(f'{q.name}\n{state} · {len(q.readers)} reader' + ('s' if len(q.readers) > 1 else ''))
            item.setData(Qt.UserRole, q.id)
            self.list.addItem(item)
        self.list.blockSignals(False)
        ids = [q.id for q in self.qualifications]
        row = ids.index(selected) if selected in ids else (0 if ids else -1)
        self.list.setCurrentRow(row)
        self._select_row(row)

    def _select_row(self, row):
        self.current = self.qualifications[row] if 0 <= row < len(self.qualifications) else None
        self._show_board()

    def _board(self, q):
        """Recalcule seulement si un run est arrive ou si la collecte a change."""
        entries = self.history.entries()
        tracker = self.trackers.get(q.id)
        if tracker is None or tracker.qualification is not q:
            old = tracker
            tracker = self.trackers[q.id] = qs.Tracker(q)
            if old is not None and old.qualification.readers == q.readers and old.qualification.excluded == q.excluded:
                tracker.outcomes, tracker.used = old.outcomes, old.used
        changed = tracker.update(entries)
        context = self.context()
        collected = (context.workspace is not None and workspace_key(context.workspace.path) == q.workspace
                     and bool(context.model._by_nodeid))
        nodeids = tuple(context.model.nodeids()) if collected else tuple(qs.history_nodeids(entries, q.workspace))
        cached = self.boards.get(q.id)
        if cached is None or changed or cached[0] != nodeids:
            board = qs.build_board(nodeids, tracker)
            board.from_history = not collected
            self.boards[q.id] = (nodeids, board)
        return tracker, self.boards[q.id][1], entries

    def _show_board(self):
        q = self.current
        for widget in self.board_widgets:
            widget.setVisible(q is not None)
        self.empty.setVisible(q is None)
        for widget in self._reader_widgets:
            widget.setParent(None)
            widget.deleteLater()
        self._reader_widgets = []
        if q is None:
            self.model.set_board(None, (), {})
            self.banner.hide()
            self._set_detail_enabled(False)
            return
        tracker, board, entries = self._board(q)
        self.title.setText(q.name)
        runs = {reader: len(tracker.used[reader]) for reader in q.readers}
        state = 'runs added automatically' if q.open else f'closed {datetime.fromtimestamp(q.closed):%Y-%m-%d}'
        context = self.context()
        project = (context.workspace.path if context.workspace is not None
                   and workspace_key(context.workspace.path) == q.workspace else q.workspace)
        total = sum(runs.values())
        self.meta.setText(f'{project} · YAML {q.yaml or "none"} · since '
                          f'{datetime.fromtimestamp(q.since):%Y-%m-%d} · {total} run{"s" if total != 1 else ""} · {state}')
        self.close_action.setText('Reopen qualification' if not q.open else 'Close qualification')
        current_yaml = self._current_yaml()
        if board.from_history:
            self.banner.setText('This project is not collected in Run Tests: only tests from archived runs are '
                                'shown, so tests never run are missing. Load the project to see full coverage.')
        elif current_yaml is not None and current_yaml != q.yaml:
            self.banner.setText('The YAML loaded in Run Tests differs from this qualification: '
                                'new runs will not count until you load the same configuration.')
        self.banner.setVisible(board.from_history or (current_yaml is not None and current_yaml != q.yaml))
        for reader in q.readers:
            summary = ReaderSummary(reader)
            summary.show_cell(board.totals[reader], runs[reader])
            self.readers_row.addWidget(summary, 1)
            self._reader_widgets.append(summary)
        self.model.set_board(board, q.readers, q.notes)
        header = self.view.header()
        header.setSectionResizeMode(0, QHeaderView.Stretch)
        for column in range(1, self.model.columnCount()):
            header.setSectionResizeMode(column, QHeaderView.Interactive)
            header.resizeSection(column, 70 if column == 1 else 140 if column < 2 + len(q.readers) else 120)
        header.setStretchLastSection(False)
        self.view.expandToDepth(0)
        self._fill_action_menus(board, q)
        self._show_detail(self.view.currentIndex())

    def _current_yaml(self):
        context = self.context()
        if context.workspace is None or not context.workspace.config_path:
            return None if context.workspace is None else ''
        try:
            with open(context.workspace.config_path, encoding='utf-8-sig') as stream:
                return fingerprint(stream.read())
        except (OSError, UnicodeError):
            return None

    def _fill_action_menus(self, board, q):
        for button, collect, verb in ((self.missing_button, board.missing, 'Run missing'),
                                      (self.failed_button, board.failing, 'Rerun failed')):
            menu = QMenu(button)
            total = 0
            for reader in q.readers:
                nodeids = collect(reader)
                total += len(nodeids)
                action = menu.addAction(f'{_name(reader)} · {len(nodeids)} tests')
                action.setEnabled(bool(nodeids) and q.open)
                action.triggered.connect(lambda _=False, r=reader, ids=nodeids, v=verb: self.run_on(r, ids, v))
            button.setMenu(menu)
            button.setEnabled(bool(total) and q.open)
            button.setToolTip('' if q.open else 'Reopen the qualification to run tests for it')

    def _search(self, text):
        self.proxy.set_filter(text=text)
        if text:
            self.view.expandAll()

    # -- Detail et annotations -------------------------------------------------

    def _set_detail_enabled(self, enabled):
        for widget in (self.jira, self.comment):
            widget.setEnabled(enabled)

    def _show_detail(self, index):
        self._save_now()
        node = self.proxy.mapToSource(index).internalPointer() if index.isValid() else None
        self._note_key = node.key if node else None
        self._loading_note = True
        if node is None or self.current is None:
            self.detail_title.setText('Select a row')
            self.detail_path.setText('')
            self.detail_body.setText('')
            self.jira.clear()
            self.comment.clear()
            self._set_detail_enabled(False)
            self._loading_note = False
            return
        self.detail_title.setText(node.name)
        self.detail_path.setText(node.path)
        lines = []
        for reader in self.current.readers:
            cell = node.cells[reader]
            color = _state_color(cell.state)
            lines.append(f'<b>{_name(reader)}</b> · <span style="color:{color}">{cell.label(node.leaf)}</span>')
            own = node.history.get(reader, {})
            if node.leaf and len(node.cases) == 1 and own:
                outcome = next(iter(own.values()))
                steps = ' → '.join(f'{run_date(e)} {s.label} ({run_label(e)})' for e, s in outcome.history[-4:])
                lines.append(f'<span style="color:{t.TEXT_MUTED}">{steps}</span>')
                if outcome.unstable:
                    lines.append(f'<span style="color:{t.status_color(Status.SKIPPED)}">Unstable in its latest run</span>')
            elif not node.leaf:
                lines.append(f'<span style="color:{t.TEXT_MUTED}">{cell.run}/{cell.tests} tests run · '
                             f'{cell.failed} failed</span>')
        self.detail_body.setText('<br>'.join(lines))
        note = self.current.note(node.key)
        self.jira.setText(note.get('jira', ''))
        self.comment.setPlainText(note.get('comment', ''))
        self._set_detail_enabled(True)
        self.saved.setText('')
        self._loading_note = False

    def _note_edited(self, *_):
        if not self._loading_note and self._note_key:
            self.saved.setText('Saving…')
            self._save_timer.start()

    def _save_now(self):
        if self._save_timer.isActive():
            self._save_timer.stop()
            self._save_note()

    def _save_note(self):
        q, key = self.current, self._note_key
        if q is None or key is None:
            return
        jira, comment = self.jira.text().strip(), self.comment.toPlainText().strip()
        if jira or comment:
            q.notes[key] = {'jira': jira, 'comment': comment}
        else:
            q.notes.pop(key, None)
        try:
            self.store.save(q)
            self.saved.setText('Saved')
        except OSError as exc:
            self.saved.setText(f'Could not save: {exc}')
        self.model.refresh_notes(key)

    # -- Actions --------------------------------------------------------------

    def new_qualification(self):
        context = self.context()
        if context.workspace is None:
            QMessageBox.information(self, 'No project', 'Load a project in Run Tests, then create its qualification.')
            return
        entries = self.history.entries()
        key = workspace_key(context.workspace.path)
        readers = list(dict.fromkeys([reader.name for reader in context.workspace.readers]
                                     + [e.reader for e in entries if workspace_key(e.workspace) == key])) or ['']
        previous = self.store.for_workspace(context.workspace.path)
        latest = max(previous, key=lambda q: q.created).name if previous else None
        dialog = NewQualificationDialog(self, readers, latest)
        try:
            if dialog.exec() != QDialog.Accepted:
                return
            options = dict(name=dialog.name.text(), readers=dialog.selected_readers(),
                           since=dialog.since_timestamp(), copy_notes=dialog.copy_notes.isChecked())
        finally:
            dialog.deleteLater()
        try:
            q = self.store.create(workspace=context.workspace.path, yaml=self._current_yaml() or '', **options)
        except (OSError, ValueError) as exc:
            QMessageBox.warning(self, 'Cannot create the qualification', str(exc))
            return
        self.current = q
        self.refresh()

    def edit_runs(self):
        q = self.current
        if q is None:
            return
        tracker, _, entries = self._board(q)
        dialog = RunsDialog(self, tracker, entries)
        try:
            if dialog.exec() != QDialog.Accepted:
                return
            q.excluded = dialog.excluded()
        finally:
            dialog.deleteLater()
        self.store.save(q)
        self.trackers.pop(q.id, None)
        self.boards.pop(q.id, None)
        self._show_board()

    def toggle_closed(self):
        q = self.current
        if q is None:
            return
        q.closed = None if q.closed else time.time()
        self.store.save(q)
        self.trackers.pop(q.id, None)
        self.boards.pop(q.id, None)
        self.refresh()

    def delete_qualification(self):
        q = self.current
        if q is None:
            return
        answer = QMessageBox.question(self, 'Delete qualification',
            f'Delete {q.name} and its Jira tickets and comments? Archived runs are kept.',
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        if answer != QMessageBox.Yes:
            return
        self.store.delete(q)
        self.current = None
        self.refresh()

    def run_on(self, reader, nodeids, verb):
        """Lance un run classique : memes regles, meme archivage, la page suit."""
        q = self.current
        context = self.context()
        if context.workspace is None or workspace_key(context.workspace.path) != q.workspace:
            QMessageBox.information(self, verb, 'Load this project in Run Tests first.')
            return
        if context.service.busy or context._stress_worker is not None or context._collecting:
            QMessageBox.information(self, verb, 'Wait for the current run or collection to finish.')
            return
        declared = {r.name for r in context.workspace.readers}
        if declared and reader not in declared:
            QMessageBox.information(self, verb, f'{_name(reader)} is not configured in the current YAML.')
            return
        known = getattr(context.model, '_by_nodeid', {})
        nodeids = [nodeid for nodeid in nodeids if nodeid in known]
        if not nodeids:
            QMessageBox.information(self, verb, 'These tests are not in the current collection.')
            return
        warning = ('\n\nThe YAML loaded in Run Tests differs from this qualification: '
                   'these results will not count.' if self._current_yaml() != q.yaml else '')
        answer = QMessageBox.question(self, verb, f'{verb}: run {len(nodeids)} tests on {_name(reader)}?{warning}',
                                      QMessageBox.Yes | QMessageBox.No, QMessageBox.Yes)
        if answer != QMessageBox.Yes:
            return
        if context.profile_tree_button.isChecked():
            context.profile_tree_button.setChecked(False)
        if len(context.workspace.readers) > 1:
            context.readers_bar.select_names(context.workspace.readers, [reader])
        context.model.set_checked_nodeids(nodeids)
        self.window._show_page('workspace')
        context._start(nodeids)
