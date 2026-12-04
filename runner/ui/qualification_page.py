"""Page Qualification : suivre une version au quotidien, sans fabriquer de rapport.

A gauche les qualifications ; au centre la couverture de chaque lecteur et
l'arbre groupes x lecteurs, filtrable ; a droite le detail de la ligne choisie,
avec son ticket Jira et son commentaire. Les runs archives l'alimentent seuls ;
les actions lancent un run classique sur ce qui manque ou a echoue.
"""
from collections import Counter
from datetime import datetime
from pathlib import Path
import re
import time

from PySide6.QtCore import QAbstractItemModel, QModelIndex, QRectF, QSortFilterProxyModel, Qt, QThread, QTimer, QUrl
from PySide6.QtGui import QAction, QBrush, QColor, QDesktopServices, QFont, QPainter
from PySide6.QtWidgets import (QAbstractItemView, QButtonGroup, QCheckBox, QDialog, QDialogButtonBox, QFileDialog,
                               QFormLayout, QFrame, QGridLayout, QHBoxLayout, QHeaderView, QLabel, QLineEdit, QListWidget,
                               QListWidgetItem, QMenu, QCompleter, QInputDialog, QMessageBox, QPlainTextEdit, QPushButton, QRadioButton,
                               QSplitter, QStyledItemDelegate, QTableWidget, QTableWidgetItem, QTreeView,
                               QTreeWidget, QTreeWidgetItem,
                               QVBoxLayout, QWidget)

from runner.domain import qualification_store as qs
from runner.domain.qualification_export import export_xlsx, import_notes
from runner.domain.disabled_tests import workspace_key
from runner.domain.models import Kind, Status
from runner.domain.qualification_store import fingerprint, run_date, run_label
from runner.ui import icons, tokens as t

READERS_PER_ROW = 5
COMPARE_FILTERS = (('all', 'All'), ('Regression', 'Regressions'), ('Fixed', 'Fixed'),
                   ('Still failing', 'Still failing'), ('New', 'New'), ('Not rerun', 'Not rerun'))
FILTERS = (('all', 'All'), ('failed', 'Failed'), ('untriaged', 'Failed, no ticket'), ('missing', 'Not run'),
           ('disagree', 'Readers disagree'))
STATE_COLORS = {'done': Status.PASSED, 'failed': Status.FAILED, 'partial': Status.SKIPPED,
                'skipped': Status.SKIPPED, 'missing': None}


def _name(reader):
    return reader or 'No reader'


def short_names(readers):
    """Noms affiches : le prefixe commun (souvent le modele du lecteur) n'est montre qu'une fois.

    « OnmikeyCardman 3x21 Reader 1 » ... « Reader 15 » tronquait toutes les
    colonnes au meme endroit : on ne lisait plus que le prefixe.
    """
    names = [_name(reader) for reader in readers]
    if len(names) < 2:
        return dict(zip(readers, names))
    words = [name.split(' ') for name in names]
    common = 0
    while all(len(w) > common + 1 for w in words) and len({w[common] for w in words}) == 1:
        common += 1
    # « Reader 1 » se lit mieux que « 1 » : un numero seul garde le mot qui le precede.
    if common and all(len(w) == common + 1 and w[-1].isdigit() for w in words):
        common -= 1
    return {reader: ' '.join(w[common:]) for reader, w in zip(readers, words)}


def run_groups(entries, workspace):
    """Runs archives du projet, un par execution (tous lecteurs confondus), recents d'abord."""
    key, groups = workspace_key(workspace), {}
    for entry in entries:
        if workspace_key(entry.workspace) == key:
            groups.setdefault(entry.id, []).append(entry)
    found = [(min(e.timestamp for e in members), members) for members in groups.values()]
    return sorted(found, key=lambda item: item[0], reverse=True)


def _state_color(state):
    if state == 'info':
        return t.ACCENT
    if state == 'same':
        return t.TEXT_FAINT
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
        self.board, self.readers, self.notes, self.labels = None, (), {}, {}
        self.comparison = None

    def set_board(self, board, readers, notes, labels=None, comparison=None):
        """En comparaison, une colonne par lecteur commun, et ce qui a change."""
        self.beginResetModel()
        self.comparison = comparison
        readers = comparison.readers if comparison is not None else readers
        self.board, self.readers, self.notes = board, tuple(readers), notes
        self.labels = labels or {reader: _name(reader) for reader in self.readers}
        self.endResetModel()

    def node(self, index):
        return index.internalPointer() if index.isValid() else None

    def columns(self):
        return ['Name', 'Tests'] + [self.labels.get(r, _name(r)) for r in self.readers] + ['Jira', 'Comment']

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
        if orientation == Qt.Horizontal and role == Qt.ToolTipRole and 2 <= section < 2 + len(self.readers):
            return _name(self.readers[section - 2])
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
            reader = self.readers[column - 2]
            cell = node.cells[reader]
            if self.comparison is not None:
                if node.leaf:
                    label = node.changes.get(reader, '')
                    state = qs.CHANGE_STATES.get(label, 'missing')
                else:
                    # Une cellule de groupe ne montre que le changement le plus
                    # important : deux libelles debordaient de la colonne.
                    counts = node.change_counts.get(reader, {})
                    label, state = qs.change_label(counts, limit=1), qs.change_state(counts)
                if role == Qt.DisplayRole:
                    return label or '—'
                if role == self.StateRole:
                    return state
                if role == Qt.ToolTipRole and not node.leaf:
                    counts = node.change_counts.get(reader, {})
                    return '\n'.join(qs.change_words(name, counts[name]) for name in qs.CHANGES if counts.get(name))
                if role == Qt.ToolTipRole and node.leaf:
                    base = node.base.get(reader)
                    return (f'{self.comparison.base.name}: {base.label if base else "not run"} → '
                            f'{cell.verdict.label if cell.verdict else "not run"}')
                return None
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
            if column == 2 + len(self.readers):
                return jira_text(node)
            text = self.notes.get(node.key, {}).get('comment', '')
            return text.splitlines()[0] if text else ''
        if role == Qt.FontRole and column == 0 and not node.leaf:
            font = QFont()
            font.setBold(True)
            return font
        if role == Qt.ForegroundRole and column == 2 + len(self.readers):
            # Les tickets herites des tests se lisent en gris : ce ne sont pas
            # ceux du groupe lui-meme.
            return QBrush(QColor(t.ACCENT if getattr(node, 'own_text', '') else t.TEXT_MUTED))
        if role == Qt.ToolTipRole and column == 2 + len(self.readers):
            own, below = getattr(node, 'own_tickets', []), getattr(node, 'child_tickets', [])
            lines = ([f'On this row: {", ".join(own)}'] if own else []) + (
                [f'On tests below: {", ".join(below)}'] if below else [])
            return '\n'.join(lines) or None
        if role == Qt.ToolTipRole and column == 0:
            return node.path
        if role == Qt.TextAlignmentRole and column == 1:
            return int(Qt.AlignCenter)
        return None

    def index_of(self, node, column=0):
        siblings = node.parent.children if node.parent else self.board.roots
        return self.createIndex(siblings.index(node), column, node)

    def refresh_notes(self, keys):
        """Repeint Jira et Comment des lignes annotees et de leurs parents (tickets herites)."""
        if self.board is None:
            return
        qs.annotate_tickets(self.board, self.notes)
        seen = set()
        for key in ([keys] if isinstance(keys, str) else keys):
            node = self.board.nodes.get(key)
            while node is not None and id(node) not in seen:
                seen.add(id(node))
                self.dataChanged.emit(self.index_of(node, 2 + len(self.readers)),
                                      self.index_of(node, 3 + len(self.readers)))
                node = node.parent


def jira_text(node):
    """Texte de la colonne Jira : tickets de la ligne, sinon « ↳ » ceux de ses tests."""
    own, below = getattr(node, 'own_tickets', []), getattr(node, 'child_tickets', [])
    if own:
        return ', '.join(own)
    text = getattr(node, 'own_text', '')
    if text:
        return text.splitlines()[0]
    if below:
        shown = ', '.join(below[:3])
        return f'↳ {shown}' + (f' +{len(below) - 3}' if len(below) > 3 else '')
    return ''


def ticketed(node):
    """Un ticket sur la ligne ou sur l'un de ses parents."""
    while node is not None:
        if getattr(node, 'own_text', ''):
            return True
        node = node.parent
    return False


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
        if self.mode == 'untriaged':
            # Echecs que personne n'a encore analyses : aucun ticket sur la
            # ligne ni sur un parent (un ticket de groupe couvre ses tests).
            return (any(cell.verdict in qs.BAD for cell in node.cells.values())
                    and not ticketed(node))
        if self.mode == 'missing':
            return node.incomplete
        if self.mode == 'disagree':
            return node.disagree
        # Comparaison : le mode est un changement (Regression, Fixed...).
        return self.mode in getattr(node, 'changes', {}).values()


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

    def __init__(self, reader, label=None, parent=None):
        super().__init__(parent)
        self.setObjectName('QualificationReader')
        self.setToolTip(_name(reader))
        self.setStyleSheet(f'QFrame#QualificationReader {{background:{t.BG_RAISED}; border:1px solid {t.BORDER};'
                           f' border-radius:{t.RADIUS_LG}px;}}')
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 8, 12, 8)
        layout.setSpacing(4)
        top = QHBoxLayout()
        title = QLabel(label or _name(reader))
        title.setStyleSheet('font-weight:600;')
        title.setMinimumWidth(40)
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
        # Legende courte : cinq lecteurs cote a cote la coupaient en fin de ligne.
        self.legend.setText(f'<span style="color:{t.TEXT_MUTED}">{cell.run}/{cell.tests} run · {failed}</span>')
        self.legend.setToolTip(f'{cell.run} of {cell.tests} tests run · {cell.failed} failed · '
                               f'{cell.tests - cell.run} not run · {runs} run{"s" if runs != 1 else ""} used')


    def show_changes(self, totals, base):
        """En comparaison : ce qui a change, sous la couverture actuelle."""
        if totals is None:
            self.legend.setText(f'<span style="color:{t.TEXT_FAINT}">Not in {base}</span>')
            return
        parts = []
        for name, status in (('Regression', Status.FAILED), ('Fixed', Status.PASSED), ('Still failing', Status.SKIPPED)):
            count = totals.get(name, 0)
            text = qs.change_words(name, count)
            parts.append(f'<span style="color:{t.status_color(status)}">{text}</span>' if count else text)
        self.legend.setText(f'<span style="color:{t.TEXT_MUTED}">' + ' · '.join(parts) + '</span>')
        self.legend.setToolTip('\n'.join(f'{name}: {totals.get(name, 0)}' for name in qs.CHANGES))


# ---------------------------------------------------------------------------
# Dialogues
# ---------------------------------------------------------------------------

class StartPicker(QWidget):
    """Point de depart d'une qualification : le prochain run, ou un run archive precis.

    Une date melangeait les runs du matin et ceux de l'apres-midi ; choisir le
    premier run de la version est exact, et le calendrier n'est plus utile.
    """

    def __init__(self, groups, yaml, since=None, parent=None):
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.next = QRadioButton('From the next run')
        self.archived = QRadioButton('From an archived run (this run and every newer one)')
        layout.addWidget(self.next)
        layout.addWidget(self.archived)
        self.tree = QTreeWidget()
        self.tree.setRootIsDecorated(False)
        self.tree.setHeaderLabels(['Date', 'Run', 'Readers', 'Results', 'YAML'])
        self.groups = groups
        for timestamp, members in groups:
            counts = Counter()
            for entry in members:
                counts.update({name: int(value) for name, value in entry.counts.items()})
            results = ' · '.join(f'{counts[name]} {label}' for name, label in
                                 (('PASSED', 'passed'), ('FAILED', 'failed'), ('ERROR', 'error'), ('SKIPPED', 'skipped'))
                                 if counts[name])
            same = any(qs.run_fingerprint(entry) == yaml for entry in members)
            item = QTreeWidgetItem([datetime.fromtimestamp(timestamp).strftime('%Y-%m-%d %H:%M'),
                                    run_label(members[0]), str(len(members)), results or '—',
                                    'Same' if same else 'Other YAML'])
            item.setToolTip(2, '\n'.join(_name(entry.reader) for entry in members))
            if not same:
                item.setForeground(4, QBrush(QColor(t.status_color(Status.SKIPPED))))
            self.tree.addTopLevelItem(item)
        for column in range(5):
            self.tree.resizeColumnToContents(column)
        self.tree.setMinimumHeight(200)
        layout.addWidget(self.tree, 1)
        self.tree.itemSelectionChanged.connect(lambda: self.archived.setChecked(True))
        if since is not None:
            index = next((i for i, (timestamp, _) in enumerate(groups) if timestamp <= since + 1
                          and timestamp >= since - 1), None)
            if index is not None:
                self.tree.setCurrentItem(self.tree.topLevelItem(index))
            self.archived.setChecked(True)
        else:
            self.next.setChecked(True)
        if not groups:
            self.archived.setEnabled(False)
            self.tree.setEnabled(False)

    def since(self):
        """Horodatage de depart, ou None si un run archive est demande sans selection."""
        if self.next.isChecked():
            return time.time()
        item = self.tree.currentItem()
        if item is None:
            return None
        return self.groups[self.tree.indexOfTopLevelItem(item)][0]


class NewQualificationDialog(QDialog):
    def __init__(self, parent, readers, previous=None, groups=(), yaml='', labels=None):
        super().__init__(parent)
        self.setWindowTitle('New qualification')
        layout = QVBoxLayout(self)
        form = QFormLayout()
        self.name = QLineEdit()
        self.name.setPlaceholderText('FW 2.1')
        self.name.setMaxLength(80)
        form.addRow('Name', self.name)
        self.readers = QListWidget()
        self.readers.setMaximumHeight(150)
        for reader in readers:
            item = QListWidgetItem(_name(reader))
            item.setData(Qt.UserRole, reader)
            item.setFlags(item.flags() | Qt.ItemIsUserCheckable)
            item.setCheckState(Qt.Checked)
            self.readers.addItem(item)
        form.addRow('Readers', self.readers)
        layout.addLayout(form)
        title = QLabel('Start')
        title.setStyleSheet('font-weight:600;')
        layout.addWidget(title)
        self.start = StartPicker(groups, yaml)
        layout.addWidget(self.start, 1)
        layout.addWidget(_muted('Runs with the current YAML on these readers count automatically from this point.',
                                wrap=True))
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
        self.resize(720, 620)

    def selected_readers(self):
        return tuple(self.readers.item(i).data(Qt.UserRole) for i in range(self.readers.count())
                     if self.readers.item(i).checkState() == Qt.Checked)

    def since_timestamp(self):
        return self.start.since()

    def _accept(self):
        if not self.name.text().strip():
            self.error.setText('Give the qualification a name, for example FW 2.1.')
        elif not self.selected_readers():
            self.error.setText('Choose at least one reader.')
        elif self.since_timestamp() is None:
            self.error.setText('Select the first run of this version in the list.')
        else:
            self.accept()
            return
        self.error.show()


class StartDialog(QDialog):
    """Deplace le point de depart d'une qualification existante."""

    def __init__(self, parent, groups, yaml, since):
        super().__init__(parent)
        self.setWindowTitle('Change start')
        self.resize(720, 480)
        layout = QVBoxLayout(self)
        self.start = StartPicker(groups, yaml, since)
        layout.addWidget(self.start, 1)
        self.error = QLabel('Select a run in the list.')
        self.error.setStyleSheet(f'color:{t.status_color(Status.FAILED)};')
        self.error.hide()
        layout.addWidget(self.error)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self._accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def _accept(self):
        if self.start.since() is None:
            self.error.show()
            return
        self.accept()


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

def _leaves(node):
    """Lignes qui portent un verdict : parametres, ou tests sans parametres."""
    if node.kind is Kind.CASE or (node.kind is Kind.TEST and not node.children):
        yield node
    for child in node.children:
        yield from _leaves(child)


class ExportWorker(QThread):
    """Ecrit le classeur hors du fil UI ; il ne recoit aucun objet Qt."""

    def __init__(self, destination, qualification, board, runs, labels, parent=None, comparison=None):
        super().__init__(parent)
        self.destination = destination
        self.comparison = comparison
        self.args = (qualification, board, runs, labels)
        self.result = (False, 'Export did not complete.')

    def run(self):
        qualification, board, runs, labels = self.args
        try:
            export_xlsx(self.destination, qualification, board, runs, labels, self.comparison)
            self.result = (True, '')
        except ValueError as exc:
            self.result = (False, str(exc))
        except Exception as exc:
            self.result = (False, f'{type(exc).__name__}: {exc}')


class QualificationPage(QWidget):
    def __init__(self, history, window, store=None):
        super().__init__(window)
        self.history, self.window = history, window
        self.store = store or qs.QualificationStore(history.racine.parent / 'qualifications')
        self.qualifications, self.trackers, self.boards = [], {}, {}
        self.current = None
        self.compare_id = None
        self.export_worker = None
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
        splitter.setSizes([200, 880, 360])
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
        self.export_button = QPushButton('Export Excel')
        self.export_button.setIcon(icons.icon('mdi.file-excel-outline', t.TEXT_MUTED))
        self.export_button.setToolTip('Write a workbook to share: overview, one sheet per level '
                                      '(groups to parameters) and runs used')
        self.export_button.clicked.connect(lambda: self.export())
        head.addWidget(self.export_button)
        self.compare_button = QPushButton('Compare with…')
        self.compare_button.setIcon(icons.icon('mdi.compare-horizontal', t.TEXT_MUTED))
        self.compare_button.setToolTip('Show what changed since another qualification of this project')
        self.compare_button.setMenu(QMenu(self.compare_button))
        head.addWidget(self.compare_button)
        self.runs_button = QPushButton('Runs used…')
        self.runs_button.clicked.connect(self.edit_runs)
        head.addWidget(self.runs_button)
        self.more_button = QPushButton()
        self.more_button.setIcon(icons.icon('mdi.dots-horizontal', t.TEXT_MUTED))
        self.more_button.setToolTip('More qualification actions')
        self.more_menu = QMenu(self.more_button)
        self.start_action = self.more_menu.addAction('Change start…', self.change_start)
        self.close_action = self.more_menu.addAction('Close qualification', self.toggle_closed)
        self.import_action = self.more_menu.addAction('Import notes from a 1.10.0 report…', self.import_notes)
        self.more_menu.addSeparator()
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
        self.readers_row = QGridLayout()
        self.readers_row.setSpacing(t.SPACE_2)
        self._reader_widgets = []
        column.addLayout(self.readers_row)

        bar = QHBoxLayout()
        self.filter_group = QButtonGroup(self)
        self.filter_buttons, self.compare_buttons = {}, {}
        for buttons, filters in ((self.filter_buttons, FILTERS), (self.compare_buttons, COMPARE_FILTERS)):
            for key, label in filters:
                button = QPushButton(label)
                button.setCheckable(True)
                button.setChecked(key == 'all' and buttons is self.filter_buttons)
                button.clicked.connect(lambda _=False, key=key: self.proxy.set_filter(mode=key))
                self.filter_group.addButton(button)
                buttons[key] = button
                bar.addWidget(button)
        for button in self.compare_buttons.values():
            button.hide()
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
        # Plusieurs lignes a la fois : un meme defaut touche souvent plusieurs tests.
        self.view.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.view.setContextMenuPolicy(Qt.CustomContextMenu)
        self.view.customContextMenuRequested.connect(self._context_menu)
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
        self.board_widgets = [self.title, self.export_button, self.compare_button, self.runs_button, self.more_button, self.meta, self.view,
                              self.missing_button, self.failed_button, self.search,
                              ]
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
        # Un tableau par lecteur : des noms longs dans du texte libre se
        # coupaient a chaque mot et le verdict se perdait au milieu.
        self.detail_table = QTableWidget(0, 3)
        self.detail_table.setHorizontalHeaderLabels(['Reader', 'Verdict', 'Last run'])
        self.detail_table.verticalHeader().setVisible(False)
        self.detail_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.detail_table.setSelectionMode(QAbstractItemView.NoSelection)
        self.detail_table.setWordWrap(False)
        header = self.detail_table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeToContents)
        header.setSectionResizeMode(1, QHeaderView.ResizeToContents)
        header.setSectionResizeMode(2, QHeaderView.Stretch)
        column.addWidget(self.detail_table)
        self.detail_note = _muted('', wrap=True)
        column.addWidget(self.detail_note)
        # Les runs qui ont donne ces verdicts prennent la place restante :
        # c'est la que l'on comprend une ligne, avant d'y mettre un ticket.
        title = QLabel('Recent runs')
        title.setStyleSheet('font-weight:600;')
        column.addWidget(title)
        self.detail_runs = QTreeWidget()
        self.detail_runs.setRootIsDecorated(False)
        self.detail_runs.setHeaderLabels(['Date', 'Reader', 'Run', 'Result'])
        self.detail_runs.setSelectionMode(QAbstractItemView.NoSelection)
        column.addWidget(self.detail_runs, 1)
        column.addWidget(_muted('Jira ticket'))
        self.jira = QLineEdit()
        self.jira.setPlaceholderText('CARD-1423, several tickets or a Jira link')
        self.jira_completer = QCompleter([], self.jira)
        self.jira_completer.setCaseSensitivity(Qt.CaseInsensitive)
        self.jira_completer.setFilterMode(Qt.MatchContains)
        self.jira.setCompleter(self.jira_completer)
        self.jira_completer.activated.connect(lambda _: self._note_edited())
        self.jira.textEdited.connect(self._note_edited)
        column.addWidget(self.jira)
        column.addWidget(_muted('Comment'))
        self.comment = QPlainTextEdit()
        self.comment.setPlaceholderText('What was found, who is on it…')
        line = self.comment.fontMetrics().lineSpacing()
        self.comment.setFixedHeight(line * 4 + 16)
        self.comment.textChanged.connect(self._note_edited)
        column.addWidget(self.comment)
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
        previous = self.current.id if self.current else None
        self.current = self.qualifications[row] if 0 <= row < len(self.qualifications) else None
        if self.current is None or self.current.id != previous:
            self.compare_id = None
        self._show_board()

    def _tracker(self, q, entries):
        tracker = self.trackers.get(q.id)
        if tracker is None or tracker.qualification is not q:
            old = tracker
            tracker = self.trackers[q.id] = qs.Tracker(q)
            if old is not None and old.qualification.readers == q.readers and old.qualification.excluded == q.excluded:
                tracker.outcomes, tracker.used = old.outcomes, old.used
        return tracker, tracker.update(entries)

    def _board(self, q):
        """Recalcule seulement si un run est arrive ou si la collecte a change."""
        entries = self.history.entries()
        tracker, changed = self._tracker(q, entries)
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
            for button in (*self.filter_buttons.values(), *self.compare_buttons.values()):
                button.hide()
            self.model.set_board(None, (), {})
            self.banner.hide()
            self._set_detail_enabled(False)
            return
        tracker, board, entries = self._board(q)
        comparison = self._comparison(q, board, entries)
        self.title.setText(q.name if comparison is None else f'{q.name}  vs  {comparison.base.name}')
        self._fill_compare_menu(q, comparison)
        for buttons, visible in ((self.filter_buttons, comparison is None), (self.compare_buttons, comparison is not None)):
            for button in buttons.values():
                button.setVisible(visible)
        if (comparison is None) != (self.proxy.mode in dict(FILTERS)):
            self.proxy.set_filter(mode='all')
            (self.filter_buttons if comparison is None else self.compare_buttons)['all'].setChecked(True)
        runs = {reader: len(tracker.used[reader]) for reader in q.readers}
        state = 'runs added automatically' if q.open else f'closed {datetime.fromtimestamp(q.closed):%Y-%m-%d}'
        context = self.context()
        project = (context.workspace.path if context.workspace is not None
                   and workspace_key(context.workspace.path) == q.workspace else q.workspace)
        total = sum(runs.values())
        self.meta.setText(f'{project} · YAML {q.yaml or "none"} · from '
                          f'{datetime.fromtimestamp(q.since):%Y-%m-%d %H:%M} · {total} run{"s" if total != 1 else ""} · {state}')
        self.close_action.setText('Reopen qualification' if not q.open else 'Close qualification')
        current_yaml = self._current_yaml()
        if board.from_history:
            self.banner.setText('This project is not collected in Run Tests: only tests from archived runs are '
                                'shown, so tests never run are missing. Load the project to see full coverage.')
        elif current_yaml is not None and current_yaml != q.yaml:
            self.banner.setText('The YAML loaded in Run Tests differs from this qualification: '
                                'new runs will not count until you load the same configuration.')
        self.banner.setVisible(board.from_history or (current_yaml is not None and current_yaml != q.yaml))
        if comparison is not None:
            removed = sum(comparison.removed.values())
            others = [_name(r) for r in q.readers if r not in comparison.readers]
            self.meta.setText(self.meta.text() + f' · compared with {comparison.base.name} on '
                              f'{len(comparison.readers)} common reader' + ('s' if len(comparison.readers) != 1 else '')
                              + (f' ({", ".join(others)} not in {comparison.base.name})' if others else '')
                              + (f' · {removed} tests of {comparison.base.name} no longer collected' if removed else ''))
        labels = short_names(q.readers)
        per_row = min(len(q.readers), READERS_PER_ROW)
        for index, reader in enumerate(q.readers):
            summary = ReaderSummary(reader, labels[reader])
            summary.show_cell(board.totals[reader], runs[reader])
            if comparison is not None:
                summary.show_changes(qs.change_totals(board, reader) if reader in comparison.readers else None,
                                     comparison.base.name)
            self.readers_row.addWidget(summary, index // per_row, index % per_row)
            self._reader_widgets.append(summary)
        for column in range(READERS_PER_ROW):
            self.readers_row.setColumnStretch(column, 1 if column < per_row else 0)
        qs.annotate_tickets(board, q.notes)
        self.model.set_board(board, q.readers, q.notes, labels, comparison)
        self._refresh_completer()
        shown = self.model.readers
        header = self.view.header()
        # Le nom garde une largeur lisible meme avec beaucoup de lecteurs : en
        # Stretch, cinq colonnes de lecteurs le reduisaient a « sec… ».
        # C'est le commentaire, en dernier, qui prend la place restante.
        for column in range(self.model.columnCount()):
            header.setSectionResizeMode(column, QHeaderView.Interactive)
        reader_width = (130 if len(shown) <= 4 else 110) + (20 if comparison is not None else 0)
        header.resizeSection(0, 340)
        header.resizeSection(1, 56)
        for column in range(2, 2 + len(shown)):
            header.resizeSection(column, reader_width)
        header.resizeSection(2 + len(shown), 110)
        header.setStretchLastSection(True)
        header.setMinimumSectionSize(48)
        self.view.expandToDepth(0)
        self._fill_action_menus(board, q)
        self._show_detail(self.view.currentIndex())

    # -- Comparaison ----------------------------------------------------------

    def _comparison(self, q, board, entries):
        base = next((item for item in self.qualifications if item.id == self.compare_id and item.id != q.id), None)
        if base is None or base.workspace != q.workspace:
            self.compare_id = None
            return None
        base_tracker, _ = self._tracker(base, entries)
        comparison = qs.compare(board, base_tracker, q.readers)
        if not comparison.readers:
            self.compare_id = None
            QMessageBox.information(self, 'Compare', f'{q.name} and {base.name} have no reader in common.')
            return None
        return comparison

    def _fill_compare_menu(self, q, comparison):
        menu = self.compare_button.menu()
        menu.clear()
        others = [item for item in self.qualifications if item.id != q.id and item.workspace == q.workspace]
        for item in others:
            state = 'in progress' if item.open else f'closed {datetime.fromtimestamp(item.closed):%Y-%m-%d}'
            action = menu.addAction(f'{item.name} · {state}', lambda item=item: self.compare_with(item.id))
            action.setCheckable(True)
            action.setChecked(comparison is not None and comparison.base.id == item.id)
        if comparison is not None:
            menu.addSeparator()
            menu.addAction('Stop comparing', lambda: self.compare_with(None))
        self.compare_button.setEnabled(bool(others))
        self.compare_button.setToolTip('' if others else 'Create another qualification of this project to compare')
        self.compare_button.setText('Compare with…' if comparison is None else f'Comparing with {comparison.base.name}')

    def compare_with(self, qualification_id):
        self.compare_id = qualification_id
        self._show_board()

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
                action.setData(reader)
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
            self.detail_table.setRowCount(0)
            self.detail_runs.clear()
            self.detail_note.setText('')
            self.jira.clear()
            self.comment.clear()
            self._set_detail_enabled(False)
            self._loading_note = False
            return
        self.detail_title.setText(node.name)
        self.detail_path.setText(node.path)
        labels = short_names(self.current.readers)
        comparison = self.model.comparison
        readers = comparison.readers if comparison is not None else self.current.readers
        self.detail_table.setColumnCount(4 if comparison is not None else 3)
        self.detail_table.setColumnHidden(2, False)
        self.detail_table.setHorizontalHeaderLabels(
            ['Reader', 'Verdict', comparison.base.name, 'Change'] if comparison is not None
            else ['Reader', 'Verdict', 'Last run'])
        self.detail_table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeToContents
                                                                  if comparison is not None else QHeaderView.Stretch)
        if comparison is not None:
            self.detail_table.horizontalHeader().setSectionResizeMode(3, QHeaderView.Stretch)
        self.detail_table.setRowCount(len(readers))
        unstable, earlier = [], []
        for row, reader in enumerate(readers):
            cell = node.cells[reader]
            name = QTableWidgetItem(labels[reader])
            name.setToolTip(_name(reader))
            verdict = QTableWidgetItem(cell.label(node.leaf))
            verdict.setForeground(QBrush(QColor(_state_color(cell.state))))
            own = node.history.get(reader, {})
            latest = max(own.values(), key=lambda outcome: outcome.entry.timestamp, default=None)
            text, tip = '', ''
            if node.leaf and latest is not None:
                tries = max(outcome.tries for outcome in own.values())
                text = f'{run_label(latest.entry)} · {run_date(latest.entry)}' + (f' · {tries} tries' if tries > 1 else '')
                if len(node.cases) == 1:
                    tip = ' → '.join(f'{run_date(e)} {s.label} ({run_label(e)})' for e, s in latest.history)
                if any(outcome.unstable for outcome in own.values()):
                    unstable.append(labels[reader])
                # Un SKIPPED recent reste le verdict, mais on dit ce qu'il cache.
                was = sorted({outcome.was.label for outcome in own.values() if outcome.was})
                if was:
                    earlier.append(f'{labels[reader]} was {" / ".join(was)} before')
            elif not node.leaf:
                text = f'{cell.run}/{cell.tests} tests run'
            last = QTableWidgetItem(text)
            last.setToolTip(tip or text)
            items = [name, verdict, last]
            if comparison is not None:
                if node.leaf:
                    base = node.base.get(reader)
                    before = QTableWidgetItem(base.label if base else 'not run')
                    label = node.changes.get(reader, '')
                    state = qs.CHANGE_STATES.get(label, 'missing')
                else:
                    counts = node.change_counts.get(reader, {})
                    before = QTableWidgetItem('')
                    label, state = qs.change_label(counts, limit=1), qs.change_state(counts)
                after = QTableWidgetItem(label or '—')
                after.setForeground(QBrush(QColor(_state_color(state))))
                items = [name, verdict, before, after]
            for column, item in enumerate(items):
                self.detail_table.setItem(row, column, item)
        # La colonne de la version de base est vide pour un groupe : on la masque.
        if comparison is not None:
            self.detail_table.setColumnHidden(2, not node.leaf)
        rows_height = sum(self.detail_table.rowHeight(r) for r in range(self.detail_table.rowCount()))
        self.detail_table.setFixedHeight(min(self.detail_table.horizontalHeader().height() + rows_height + 4, 260))
        self._show_recent_runs(node, labels)
        below = getattr(node, 'child_tickets', [])
        notes = (['Unstable in its latest run on ' + ', '.join(unstable)] if unstable else []) + (
            ['Skipped now: ' + '; '.join(earlier)] if earlier else []) + (
            ['Tickets on tests below: ' + ', '.join(below)] if below else [])
        self.detail_note.setText('\n'.join(notes))
        note = self.current.note(node.key)
        self.jira.setText(note.get('jira', ''))
        self.comment.setPlainText(note.get('comment', ''))
        self._set_detail_enabled(True)
        self.saved.setText('')
        self._loading_note = False

    def _show_recent_runs(self, node, labels, limit=100):
        """Runs ayant donne un verdict sous cette ligne, les plus recents d'abord."""
        found = {}
        for leaf in _leaves(node):
            for reader, outcomes in leaf.history.items():
                for outcome in outcomes.values():
                    for entry, status in outcome.history:
                        key = (entry.timestamp, entry.id, reader)
                        found.setdefault(key, (entry, reader, Counter()))[2][status] += 1
        self.detail_runs.clear()
        for key in sorted(found, reverse=True)[:limit]:
            entry, reader, counts = found[key]
            if sum(counts.values()) == 1:
                result = next(iter(counts)).label
            else:
                result = ' · '.join(f'{counts[s]} {s.label.lower()}' for s in
                                    (Status.FAILED, Status.ERROR, Status.SKIPPED, Status.PASSED) if counts[s])
            # Date courte : le panneau est etroit et le resultat est ce qu'on lit.
            item = QTreeWidgetItem([datetime.fromtimestamp(entry.timestamp).strftime('%m-%d %H:%M'),
                                    labels.get(reader, _name(reader)), run_label(entry), result])
            item.setToolTip(0, run_date(entry))
            item.setToolTip(1, _name(reader))
            item.setToolTip(3, result)
            bad = counts[Status.FAILED] + counts[Status.ERROR]
            item.setForeground(3, QBrush(QColor(t.status_color(Status.FAILED if bad else Status.PASSED))))
            self.detail_runs.addTopLevelItem(item)
        if not found:
            empty = QTreeWidgetItem(['', '', 'No run yet on these readers', ''])
            empty.setForeground(2, QBrush(QColor(t.TEXT_MUTED)))
            self.detail_runs.addTopLevelItem(empty)
        for column in range(3):
            self.detail_runs.resizeColumnToContents(column)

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
        self._refresh_completer()

    # -- Tickets Jira ---------------------------------------------------------

    def known_tickets(self):
        """Tickets deja utilises dans le projet, toutes qualifications confondues."""
        q = self.current
        if q is None:
            return []
        same = [item for item in self.qualifications if item.workspace == q.workspace and item.id != q.id]
        return qs.known_tickets([q, *same])

    def _refresh_completer(self):
        self.jira_completer.model().setStringList(self.known_tickets())

    def selected_nodes(self):
        rows = self.view.selectionModel().selectedRows(0)
        return [self.proxy.mapToSource(index).internalPointer() for index in rows]

    def _context_menu(self, position):
        menu = self.ticket_menu(self.selected_nodes())
        if menu is not None:
            menu.exec(self.view.viewport().mapToGlobal(position))
            menu.deleteLater()

    def ticket_menu(self, nodes):
        """Menu Jira des lignes choisies ; construit a part pour etre verifie sans l'ouvrir."""
        if not nodes or self.current is None:
            return None
        menu = QMenu(self.view)
        count = f'{len(nodes)} rows' if len(nodes) > 1 else nodes[0].name
        link = menu.addMenu(f'Link Jira ticket to {count}')
        known = self.known_tickets()
        for ticket in known[:15]:
            link.addAction(ticket, lambda ticket=ticket: self.link_ticket(nodes, ticket))
        if known:
            link.addSeparator()
        link.addAction('New ticket…', lambda: self.new_ticket(nodes))
        remove = menu.addAction('Remove Jira tickets', lambda: self.unlink_tickets(nodes))
        remove.setEnabled(any(getattr(node, 'own_text', '') for node in nodes))
        return menu

    def new_ticket(self, nodes):
        ticket, ok = QInputDialog.getText(self, 'Link Jira ticket', 'Jira ticket or link:')
        keys = qs.ticket_keys(ticket) if ok else []
        if ok and ticket.strip():
            self.link_ticket(nodes, ticket.strip() if not keys or ticket.startswith('http') else keys[0])

    def link_ticket(self, nodes, ticket):
        self._save_now()
        q = self.current
        qs.link_ticket(q, [node.key for node in nodes], ticket)
        self._save_tickets(nodes)

    def unlink_tickets(self, nodes):
        self._save_now()
        qs.unlink_tickets(self.current, [node.key for node in nodes])
        self._save_tickets(nodes)

    def _save_tickets(self, nodes):
        try:
            self.store.save(self.current)
        except OSError as exc:
            QMessageBox.warning(self, 'Could not save', str(exc))
        self.model.refresh_notes([node.key for node in nodes])
        self._refresh_completer()
        if self.proxy.mode == 'untriaged':
            # Les echecs qui viennent d'etre lies a un ticket quittent la liste.
            self.proxy.set_filter()
        self._show_detail(self.view.currentIndex())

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
        dialog = NewQualificationDialog(self, readers, latest, run_groups(entries, context.workspace.path),
                                        self._current_yaml() or '')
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

    # -- Export Excel -----------------------------------------------------------

    def export_key(self):
        return 'qualification_export/folder'

    def export(self):
        q = self.current
        if q is None or self.export_worker is not None:
            return
        tracker, board, entries = self._board(q)
        settings = getattr(self.window, 'settings', None)
        folder = str(settings.value(self.export_key(), '') or '') if settings is not None else ''
        name = re.sub(r'[^A-Za-z0-9._-]+', '_', f'Qualification_{q.name}_{datetime.now():%Y-%m-%d}')
        destination, _ = QFileDialog.getSaveFileName(self, 'Export qualification to Excel',
                                                     str(Path(folder or Path.home()) / f'{name}.xlsx'),
                                                     'Excel workbook (*.xlsx)')
        if not destination:
            return
        if not destination.lower().endswith('.xlsx'):
            destination += '.xlsx'
        runs = {reader: tracker.runs(entries, reader) for reader in q.readers}
        # Copie des notes : la saisie peut continuer pendant l'ecriture.
        snapshot = qs.Qualification(**{**q.__dict__, 'notes': {k: dict(v) for k, v in q.notes.items()}})
        comparison = self._comparison(q, board, entries) if self.compare_id else None
        worker = ExportWorker(Path(destination), snapshot, board, runs, short_names(q.readers), self,
                              comparison=comparison)
        self.export_worker = worker
        self.export_button.setEnabled(False)
        self.export_button.setText('Exporting…')
        worker.finished.connect(self._export_finished)
        worker.start()

    def _export_finished(self):
        worker, self.export_worker = self.export_worker, None
        self.export_button.setEnabled(True)
        self.export_button.setText('Export Excel')
        ok, message = worker.result
        if getattr(self.window, '_close_after_qualification_export', False):
            worker.deleteLater()
            return
        if ok:
            settings = getattr(self.window, 'settings', None)
            if settings is not None:
                settings.setValue(self.export_key(), str(worker.destination.parent))
            self.offer_open(worker.destination)
        else:
            QMessageBox.critical(self, 'Export failed', message)
        worker.deleteLater()

    def offer_open(self, path):
        dialog = QMessageBox(QMessageBox.Information, 'Export complete', f'Workbook saved:\n{path}',
                             QMessageBox.Close, self)
        dialog.setTextFormat(Qt.PlainText)
        open_button = dialog.addButton('Open Excel', QMessageBox.ActionRole)
        dialog.setAttribute(Qt.WA_DeleteOnClose)

        def clicked(button):
            if button is open_button and not QDesktopServices.openUrl(QUrl.fromLocalFile(str(path.resolve()))):
                QMessageBox.warning(self, 'Unable to open Excel', f'Open the workbook manually:\n{path}')
        dialog.buttonClicked.connect(clicked)
        dialog.open()

    def import_notes(self):
        q = self.current
        if q is None:
            return
        path, _ = QFileDialog.getOpenFileName(self, 'Import notes from a 1.10.0 report', '',
                                              'Excel workbook (*.xlsx)')
        if not path:
            return
        try:
            imported, skipped = import_notes(path, q)
            self.store.save(q)
        except (OSError, ValueError, KeyError) as exc:
            QMessageBox.warning(self, 'Cannot import notes', str(exc))
            return
        self._show_board()
        QMessageBox.information(self, 'Notes imported',
            f'{imported} Jira tickets or comments imported.'
            + (f' {skipped} rows already had notes here and were kept.' if skipped else ''))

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

    def change_start(self):
        q = self.current
        if q is None:
            return
        context = self.context()
        project = context.workspace.path if context.workspace is not None else q.workspace
        dialog = StartDialog(self, run_groups(self.history.entries(), project), q.yaml, q.since)
        try:
            if dialog.exec() != QDialog.Accepted:
                return
            q.since = dialog.start.since()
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
