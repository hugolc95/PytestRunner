"""Arbre virtuel : aucun widget par test, meme pour 30 000 cas."""
from collections import Counter
from dataclasses import dataclass, field

from PySide6.QtCore import QAbstractItemModel, QModelIndex, QSortFilterProxyModel, Qt, Signal
from PySide6.QtGui import QBrush, QColor

from runner.domain import qualification_report as q
from runner.domain.models import Kind, Status, worst
from runner.ui import icons, tokens as t


@dataclass(eq=False)
class ResultNode:
    row: object
    parent: object = None
    children: list = field(default_factory=list)
    position: int = 0


class QualificationResultsModel(QAbstractItemModel):
    checks_changed = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.roots, self.nodes, self.leaves = [], {}, {}
        self.analysis = None
        self.checked, self.matching, self.visible = set(), set(), set()
        self._summaries = {}

    def load(self, rows):
        self.beginResetModel()
        self.roots, self.nodes, self.leaves = [], {}, {}
        stack = []
        for row in rows:
            while stack and stack[-1].row.depth >= row.depth:
                stack.pop()
            if row.kind is Kind.CLASS:
                continue  # Meme presentation que le tree principal.
            parent = stack[-1] if stack else None
            siblings = parent.children if parent else self.roots
            node = ResultNode(row, parent, position=len(siblings))
            siblings.append(node)
            self.nodes[row.key] = node
            stack.append(node)
        # Le prefixe commun du projet n'aide pas a choisir un test.
        while len(self.roots) == 1 and self.roots[0].row.kind is Kind.FOLDER and self.roots[0].children:
            root = self.roots[0]
            self.nodes.pop(root.row.key, None)
            self.roots = root.children
            for position, node in enumerate(self.roots):
                node.parent, node.position = None, position
        for node in self.nodes.values():
            if node.row.is_test:
                for case in node.row.cases:
                    if node.row.kind is Kind.CASE:
                        self.leaves[case] = node
                    else:
                        self.leaves.setdefault(case, node)
        self.labels = {}
        for siblings in [self.roots, *(node.children for node in self.nodes.values() if node.children)]:
            names = Counter(node.row.name for node in siblings)
            for node in siblings:
                if names[node.row.name] > 1 and node.row.kind is Kind.TEST:
                    parts = node.row.path.split(' / ')
                    self.labels[node.row.key] = '.'.join(parts[-2:])
        self.checked.clear()
        self.endResetModel()

    def set_analysis(self, analysis, *, clear_checks=False):
        self.analysis = analysis
        self._summaries.clear()
        if clear_checks:
            self.checked.clear()

    def case_status(self, nodeid):
        result = self.analysis.results.get(nodeid) if self.analysis else None
        return result.status if result else Status.NOT_RUN

    def filter_cases(self, status='all', text=''):
        text = text.strip().casefold()
        statuses = {'failed': {Status.FAILED}, 'error': {Status.ERROR}, 'not_run': {Status.NOT_RUN},
                    'passed': {Status.PASSED}, 'skipped': {Status.SKIPPED},
                    'problems': {Status.FAILED, Status.ERROR, Status.NOT_RUN}}
        accepted = statuses.get(status)
        self.matching = {case for case in self.leaves
                         if (accepted is None or self.case_status(case) in accepted)
                         and (not text or text in case.casefold())}
        self.visible = set()
        self._summaries.clear()
        for case in self.matching:
            node = self.leaves[case]
            while node is not None and node.row.key not in self.visible:
                self.visible.add(node.row.key)
                node = node.parent

    def summary(self, node):
        key = node.row.key
        if key not in self._summaries:
            cases = tuple(case for case in node.row.cases if case in self.matching)
            counts = Counter(self.case_status(case) for case in cases)
            status = worst(tuple(s for s in counts if s is not Status.NOT_RUN)) if any(
                s is not Status.NOT_RUN for s in counts) else Status.NOT_RUN
            missing = counts[Status.NOT_RUN]
            if missing and status in (Status.PASSED, Status.SKIPPED):
                label = f'Partial · {missing} not run'
                color = t.status_color(Status.NOT_RUN)
                status = Status.NOT_RUN
            else:
                label, color = status.label, t.status_color(status)
            entries = {(r.entry.id, r.entry.timestamp): r.entry for case in cases
                       if self.analysis and (r := self.analysis.results.get(case)) is not None}
            source = next(iter(entries.values())) if len(entries) == 1 else None
            self._summaries[key] = (status, label, color, len(cases) - missing, source, len(entries), len(cases))
        return self._summaries[key]

    def index(self, row, column, parent=QModelIndex()):
        if row < 0 or column < 0 or column >= 4 or parent.column() > 0:
            return QModelIndex()
        children = parent.internalPointer().children if parent.isValid() else self.roots
        return self.createIndex(row, column, children[row]) if row < len(children) else QModelIndex()

    def index_for(self, node):
        return self.createIndex(node.position, 0, node)

    def parent(self, index):
        node = index.internalPointer().parent if index.isValid() else None
        return self.index_for(node) if node else QModelIndex()

    def rowCount(self, parent=QModelIndex()):
        if parent.column() > 0:
            return 0
        return len(parent.internalPointer().children if parent.isValid() else self.roots)

    def columnCount(self, parent=QModelIndex()):
        return 4

    def headerData(self, section, orientation, role=Qt.DisplayRole):
        if orientation == Qt.Horizontal and role == Qt.DisplayRole:
            return ('Groups / tests', 'Result', 'Cases run', 'Source run')[section]

    def flags(self, index):
        if not index.isValid():
            return Qt.NoItemFlags
        flags = Qt.ItemIsEnabled | Qt.ItemIsSelectable
        if index.column() == 0:
            flags |= Qt.ItemIsUserCheckable
        return flags

    def data(self, index, role=Qt.DisplayRole):
        if not index.isValid():
            return None
        node, column = index.internalPointer(), index.column()
        if role == Qt.CheckStateRole and column == 0:
            cases = set(node.row.cases) & self.matching
            count = len(cases & self.checked)
            return Qt.Checked if cases and count == len(cases) else Qt.PartiallyChecked if count else Qt.Unchecked
        if role == Qt.DecorationRole and column == 0:
            return icons.kind_icon(node.row.kind)
        if role in (Qt.DisplayRole, Qt.DecorationRole, Qt.ForegroundRole, Qt.ToolTipRole):
            status, label, color, done, source, sources, total = self.summary(node)
            if role == Qt.DisplayRole:
                return (self.labels.get(node.row.key, node.row.name), label, f'{done}/{total}',
                        q.run_label(source) if source else f'{sources} runs' if sources else '—')[column]
            if role == Qt.DecorationRole and column == 1:
                return icons.status_icon(status, group=bool(node.children))
            if role == Qt.ForegroundRole and column == 1:
                return QBrush(QColor(color))
            if role == Qt.ToolTipRole:
                text = f'{node.row.path}\n{done}/{total} displayed cases executed'
                if source:
                    text += f'\n{q.run_label(source)} · {q.run_date(source)}'
                if total < len(node.row.cases):
                    text += f'\n{len(node.row.cases)} cases in this group before filtering.'
                if done < total:
                    text += '\nNot run = no executed verdict in the checked runs.'
                return text

    def setData(self, index, value, role=Qt.EditRole):
        if role != Qt.CheckStateRole or not index.isValid():
            return False
        cases = set(index.internalPointer().row.cases) & self.matching
        if value in (Qt.Checked, Qt.Checked.value):
            self.checked.update(cases)
        else:
            self.checked.difference_update(cases)
        self.dataChanged.emit(index, index, [Qt.CheckStateRole])
        self.checks_changed.emit()
        return True

    def check_displayed(self, checked=True):
        if checked:
            self.checked.update(self.matching)
        else:
            self.checked.clear()
        self.checks_changed.emit()


class QualificationResultsFilter(QSortFilterProxyModel):
    def filterAcceptsRow(self, row, parent):
        index = self.sourceModel().index(row, 0, parent)
        return index.internalPointer().row.key in self.sourceModel().visible

    def apply(self, status, text):
        self.sourceModel().filter_cases(status, text)
        self.invalidateFilter()
