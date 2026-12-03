"""Rapport de qualification : l'historique d'un environnement sur un lecteur.

Une qualification ne relance rien. Elle reunit les runs deja archives d'un
meme projet et d'un meme lecteur, groupe par groupe, et garde pour chaque test
le verdict du run le plus recent. Le classeur produit est un .xlsx sans
macros : Summary, Results en arbre (groupes, fichiers, tests, parametres), et
une feuille cachee qui retient le perimetre et les runs inclus pour la mise a
jour suivante.
"""
from collections import Counter
from copy import copy
from dataclasses import dataclass
from datetime import datetime
import gc
from hashlib import sha256
from html import escape
from importlib.resources import files
from io import BytesIO
import json
import os
from pathlib import Path
import re
from shutil import copyfileobj
from tempfile import NamedTemporaryFile
import warnings
from zipfile import ZipFile, ZIP_DEFLATED

from openpyxl import Workbook, load_workbook
from openpyxl.comments import Comment
from openpyxl.drawing.image import Image
from openpyxl.formula.translate import Translator
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter as letter

from runner.domain.disabled_tests import parameter_base, workspace_key
from runner.domain.models import Kind, Status, worst
from runner.domain.tree import build_tree
from runner.domain.xlsx_brand import BLUE, RED

SCHEMA = 'Pytest Runner qualification 3'
# Rapports d'un seul lecteur encore relus, pour ne pas perdre leurs annotations.
READABLE = ('Pytest Runner qualification 2',)
VERDICT_PREFIX = 'Verdict · '
META = '_Qualification'
HEADER, FIRST = 6, 7
NOT_RUN_YET = 'Not run yet'
VERDICTS = (Status.PASSED, Status.FAILED, Status.ERROR, Status.SKIPPED)
COLUMNS = ('Name', 'Verdict', 'Cases', 'Tries', 'Date', 'Run', 'Flag', 'Jira ticket', 'Comment', 'Row ID')
LEVELS = ('Groups', 'Sub-groups', 'Files', 'Tests', 'Parameters')
DEFAULT_LEVEL = 'Tests'
COLORS = {'PASSED': ('DCFCE7', '166534'), 'FAILED': ('FEE2E2', 'B91C1C'),
          'ERROR': ('EDE9FE', '6D28D9'), 'SKIPPED': ('FEF3C7', '92400E'),
          NOT_RUN_YET: ('E2E8F0', '475569'), 'Not collected': ('E2E8F0', '475569')}
FONT = Font(name='Aptos', size=11, color='182333')
WRAP = Alignment(vertical='center', wrap_text=True)
NOTES = 'F1F7FD'
GROUP_FILL = 'EAF0FA'
# Excel stores each cell note with a separate legacy drawing shape. Tens of
# thousands of identical provenance notes can consume >1 GB while saving.
PROVENANCE_NOTE_LIMIT = 20000


# ---------------------------------------------------------------------------
# Selection des runs et regles de verdict
# ---------------------------------------------------------------------------

def fingerprint(text):
    """Empreinte du contenu YAML, pas de son nom.

    Un onglet de run travaille sur une copie toujours nommee config.yaml : le
    nom ne distingue pas deux environnements, le contenu si.
    """
    return '' if text is None else sha256(text.replace('\r\n', '\n').encode('utf-8')).hexdigest()[:12]


def run_fingerprint(entry):
    return fingerprint(entry.configuration_text())


def eligible_runs(entries, workspace, reader):
    """Runs du meme projet et du meme lecteur, du plus recent au plus ancien.

    Les runs d'un autre YAML restent visibles : c'est le choix des runs qui
    les ecarte, en montrant pourquoi, plutot qu'un filtre silencieux.
    """
    key = workspace_key(workspace)
    runs = [entry for entry in entries
            if workspace_key(entry.workspace) == key and entry.reader == reader and has_verdicts(entry)]
    return tuple(sorted(runs, key=lambda entry: entry.timestamp, reverse=True))


def readers_with_runs(entries, workspace):
    """Lecteurs ayant au moins un run exploitable, le plus recent d'abord."""
    key, seen = workspace_key(workspace), {}
    for entry in sorted(entries, key=lambda entry: entry.timestamp, reverse=True):
        if (workspace_key(entry.workspace) == key
                and entry.reader not in seen and has_verdicts(entry)):
            seen[entry.reader] = entry.timestamp
    return tuple(seen)


def _executed(name):
    status = Status.__members__.get(str(name))
    # NOT RUN signale une execution manquante : il n'efface jamais un vrai verdict.
    return status if status in VERDICTS else None


def has_verdicts(entry):
    """Existence check for menus: don't allocate every run's full verdict map."""
    return (any(_executed(name) is not None for name in entry.test_statuses.values())
            or any(_executed(name) is not None for _, name in entry.executions))


def run_verdicts(entry):
    """Verdict de chaque test dans un run : le pire de ses executions.

    Un echec sur trois repetitions est un vrai signal pour une qualification ;
    la derniere execution reussie ne doit pas le masquer.
    """
    executions = {}
    for nodeid, name in entry.executions:
        status = _executed(name)
        if status is not None:
            executions.setdefault(nodeid, []).append(status)
    for nodeid, name in entry.test_statuses.items():
        status = _executed(name)
        if status is not None and nodeid not in executions:
            executions[nodeid] = [status]
    return {nodeid: (worst(values), tuple(values)) for nodeid, values in executions.items()}


@dataclass(frozen=True)
class Outcome:
    status: Status
    entry: object
    tries: int
    history: tuple = ()        # ((entry, status), ...) du plus ancien au plus recent
    executions: tuple = ()     # executions du run retenu
    was: Status | None = None  # verdict anterieur masque par un SKIPPED recent

    @property
    def unstable(self):
        return len(set(self.executions)) > 1


def merge(runs):
    """Dernier verdict par test entre les runs ; le pire a l'interieur d'un run."""
    history = {}
    for entry in sorted(runs, key=lambda entry: entry.timestamp):
        for nodeid, (status, executions) in run_verdicts(entry).items():
            history.setdefault(nodeid, []).append((entry, status, executions))
    outcomes = {}
    for nodeid, steps in history.items():
        entry, status, executions = steps[-1]
        was = None
        if status is Status.SKIPPED:
            earlier = [value for _, value, _ in steps[:-1] if value is not Status.SKIPPED]
            was = earlier[-1] if earlier else None
        outcomes[nodeid] = Outcome(status, entry, len(steps),
                                   tuple((e, s) for e, s, _ in steps), executions, was)
    return outcomes


def contributions(runs, nodeids=None):
    """Nombre de tests (fonctions) dont chaque run fournit encore un verdict."""
    collected = None if nodeids is None else set(nodeids)
    given = {}
    for nodeid, outcome in merge(runs).items():
        if collected is None or nodeid in collected:
            given.setdefault(outcome.entry.id, set()).add(parameter_base(nodeid))
    return {entry.id: len(given.get(entry.id, ())) for entry in runs}


def run_label(entry):
    return (entry.run_name.strip() or entry.profile_name.strip()
            or (f'Run #{entry.build_number}' if entry.build_number is not None else entry.id))


def run_date(entry):
    return datetime.fromtimestamp(entry.timestamp).strftime('%Y-%m-%d %H:%M')


# ---------------------------------------------------------------------------
# Arbre du rapport
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Row:
    """Une ligne de Results : dossier, fichier, classe, test ou parametre."""
    key: str
    name: str
    kind: Kind
    depth: int
    path: str             # chemin lisible, pour Summary
    cases: tuple          # nodeids collectes sous cette ligne
    results: dict         # reader -> {nodeid: Outcome}, cas executes seulement

    def outcomes(self, reader):
        return self.results.get(reader, {})

    def verdict(self, reader):
        """Pire verdict execute ; None si aucun cas n'a encore tourne."""
        values = [outcome.status for outcome in self.outcomes(reader).values()]
        return worst(values) if values else None

    def latest(self, reader):
        return max(self.outcomes(reader).values(), key=lambda outcome: outcome.entry.timestamp, default=None)

    @property
    def is_test(self):
        return self.kind in (Kind.TEST, Kind.CASE)

    def flags(self, reader):
        if not self.is_test:
            return []
        outcomes = self.outcomes(reader)
        flags = []
        if any(outcome.unstable for outcome in outcomes.values()):
            flags.append('Unstable')
        earlier = {outcome.was.label for outcome in outcomes.values() if outcome.was}
        flags.extend(f'Was {label}' for label in sorted(earlier))
        if outcomes and len(outcomes) < len(self.cases):
            flags.append(f'Partial {len(outcomes)}/{len(self.cases)}')
        return flags

    def differs(self, readers):
        """Les lecteurs ne rendent pas le meme verdict, cas par cas."""
        if len(readers) < 2:
            return False
        for nodeid in self.cases:
            values = {(self.outcomes(reader).get(nodeid).status if nodeid in self.outcomes(reader) else None)
                      for reader in readers}
            if len(values) > 1:
                return True
        return False


def tree_rows(nodeids, results):
    """Arbre de collecte dans l'ordre de pytest ; cles stables d'une version a l'autre.

    `results` associe chaque lecteur a ses verdicts retenus (voir merge).
    """
    rows = []

    def leaves(node):
        found = [node.nodeid] if node.nodeid else []
        for child in node.children:
            found.extend(leaves(child))
        return found

    def visit(node, names):
        names = names + (node.name,)
        cases = tuple(leaves(node))
        if node.kind is Kind.TEST:
            key = 'test:' + parameter_base(cases[0])
        elif node.kind is Kind.CASE:
            key = 'case:' + node.nodeid
        else:
            key = 'group:' + ' / '.join(names)
        own = {reader: {nodeid: outcomes[nodeid] for nodeid in cases if nodeid in outcomes}
               for reader, outcomes in results.items()}
        rows.append(Row(key, node.name, node.kind, len(names) - 1, ' / '.join(names), cases, own))
        for child in node.children:
            visit(child, names)

    for root in build_tree(list(dict.fromkeys(nodeids))):
        visit(root, ())
    return rows


def visible(row, level):
    """Lignes montrees a l'ouverture pour un niveau de detail."""
    if level == 'Groups':
        return row.depth == 0
    if level == 'Sub-groups':
        return row.depth <= 1
    if level == 'Files':
        return row.kind in (Kind.FOLDER, Kind.MODULE)
    if level == 'Tests':
        return row.kind is not Kind.CASE
    return True


def category(row, reader):
    verdict = row.verdict(reader)
    return verdict.label if verdict else NOT_RUN_YET


@dataclass(frozen=True)
class Coverage:
    tests: int
    complete: int
    partial: int
    not_run: int
    cases: int
    cases_run: int
    missing: tuple = ()   # fichiers sans aucun verdict, pour savoir quoi lancer

    @property
    def percent(self):
        # Arrondi vers le bas : jamais 100 % tant qu'un cas manque.
        return int(100 * self.cases_run / self.cases) if self.cases else 0


def coverage(nodeids, runs):
    """Couverture d'un lecteur pour les runs donnes."""
    return _cover(tree_rows(nodeids, {None: merge(runs)}), None)


def group_members(rows):
    """Tests de chaque groupe principal, dans l'ordre de l'arbre.

    Un dossier racine unique (souvent tests/) donnerait un tableau d'une seule
    ligne : on descend jusqu'au premier niveau qui contient plusieurs groupes.
    """
    depth = 0
    while True:
        level = [row for row in rows if row.depth == depth and not row.is_test]
        deeper = any(row.depth == depth + 1 and not row.is_test for row in rows)
        if len(level) == 1 and deeper:
            depth += 1
            continue
        break
    groups, current = {}, None
    for row in rows:
        if row.depth <= depth and not row.is_test:
            current = row.path if row.depth == depth else None
            if current is not None:
                groups.setdefault(current, [])
        elif row.kind is Kind.TEST and current is not None:
            groups[current].append(row)
    return groups


@dataclass(frozen=True)
class GroupState:
    name: str
    tests: int
    run: int
    failed: int
    partial: int = 0
    errors: int = 0

    @property
    def label(self):
        if not self.run:
            return 'not run'
        if self.failed or self.errors:
            parts = ([f'{self.failed} failed'] if self.failed else [])
            if self.errors:
                parts.append(f'{self.errors} error' + ('s' if self.errors != 1 else ''))
            return (' · '.join(parts) + ('' if self.run == self.tests else f' · {self.run}/{self.tests} run')
                    + (f' · {self.partial} partial' if self.partial else ''))
        if self.run == self.tests:
            return f'{self.partial} partial' if self.partial else 'done'
        return f'{self.run}/{self.tests} run' + (f' · {self.partial} partial' if self.partial else '')


@dataclass(frozen=True)
class ReaderStats:
    """Ce que la fenetre montre d'un lecteur : couverture, verdicts et groupes."""
    cover: Coverage
    counts: Counter
    groups: tuple


def reader_stats(nodeids, runs):
    rows = tree_rows(nodeids, {None: merge(runs)})
    tests = [row for row in rows if row.kind is Kind.TEST]
    groups = tuple(GroupState(name, len(members), sum(bool(row.outcomes(None)) for row in members),
                              sum(row.verdict(None) is Status.FAILED for row in members),
                              sum(0 < len(row.outcomes(None)) < len(row.cases) for row in members),
                              errors=sum(row.verdict(None) is Status.ERROR for row in members))
                   for name, members in group_members(rows).items())
    return ReaderStats(_cover(rows, None), Counter(category(row, None) for row in tests), groups)


def _cover(rows, reader):
    tests = [row for row in rows if row.kind is Kind.TEST]
    run = lambda row: len(row.outcomes(reader))
    return Coverage(len(tests),
                    sum(run(row) == len(row.cases) for row in tests),
                    sum(0 < run(row) < len(row.cases) for row in tests),
                    sum(not run(row) for row in tests),
                    sum(len(row.cases) for row in tests),
                    sum(run(row) for row in tests),
                    tuple(row.path for row in rows if row.kind is Kind.MODULE and not row.outcomes(reader)))


# ---------------------------------------------------------------------------
# Lecture d'un rapport existant
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class ReportInfo:
    workspace: str
    yaml: str
    readers: tuple
    version: str
    included: dict        # reader -> ids des runs inclus
    known: dict           # reader -> ids des runs deja proposes (inclus ou ecartes)
    level: str = DEFAULT_LEVEL


def _open(path, *, read_only=False):
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter('always')
        book = load_workbook(path, read_only=read_only)
    if caught:
        book.close()
        raise ValueError('This workbook uses Excel features that cannot be kept: '
                         + '; '.join(str(w.message) for w in caught)
                         + '. Save a simpler copy, then update it.')
    if META not in book or book[META]['A1'].value not in (SCHEMA, *READABLE):
        book.close()
        raise ValueError('Choose a qualification report created by this version of Pytest Runner.')
    return book


def _info(book):
    meta = book[META]
    value = lambda ref: str(meta[ref].value or '')
    level = value('F1') if value('F1') in LEVELS else DEFAULT_LEVEL
    included, known = {}, {}
    if value('A1') == SCHEMA:
        readers = tuple(json.loads(value('D1') or '[]'))
        for run_id, reader, state in meta.iter_rows(min_row=2, max_col=3, values_only=True):
            if run_id:
                known.setdefault(str(reader or ''), []).append(str(run_id))
                if state == 'included':
                    included.setdefault(str(reader or ''), []).append(str(run_id))
    else:
        # Format a un seul lecteur : D1 est son nom, les lignes (run, etat).
        readers = (value('D1'),)
        for run_id, state in meta.iter_rows(min_row=2, max_col=2, values_only=True):
            if run_id:
                known.setdefault(readers[0], []).append(str(run_id))
                if state == 'included':
                    included.setdefault(readers[0], []).append(str(run_id))
    freeze = lambda mapping: {reader: tuple(ids) for reader, ids in mapping.items()}
    return ReportInfo(value('B1'), value('C1'), readers, value('E1'), freeze(included), freeze(known), level)


def read_report(path):
    # Only metadata is needed by the dialog. Loading all Results cells here
    # froze the GUI and doubled memory before the update worker even started.
    book = _open(path, read_only=True)
    try:
        return _info(book)
    finally:
        book.close()


def check_scope(info, workspace):
    if info.workspace != workspace_key(workspace):
        raise ValueError('This report belongs to another project.')


# ---------------------------------------------------------------------------
# Ecriture du classeur
# ---------------------------------------------------------------------------

def _text(cell, value):
    # Un nom de test ou un commentaire n'est jamais une formule executee.
    value = str(value)
    if len(value) > 32767:
        value = value[:32760] + '…'
    cell.value = value
    cell.data_type = 's'


def _row(ws, values):
    # max_row parcourt toutes les cellules : le recalculer a chaque ligne
    # rendait un rapport de 30000 tests quadratique.
    r = ws._current_row + 1
    ws.append([None] * len(values))
    for c, value in enumerate(values, 1):
        cell = ws.cell(r, c)
        if isinstance(value, str):
            _text(cell, value)
        else:
            cell.value = value
        cell.font, cell.alignment = FONT, WRAP
    return r


def _base(ws, title, subtitle, headers, widths):
    ws.sheet_view.showGridLines = False
    ws.sheet_view.zoomScale = 85
    ws.sheet_properties.tabColor = BLUE
    for r, height in ((1, 40), (2, 25), (3, 25), (4, 3), (5, 10), (6, 30)):
        ws.row_dimensions[r].height = height
    last = max(3, len(headers))
    for r in (1, 2, 3, 4):
        ws.merge_cells(start_row=r, start_column=2 if r == 1 else 1, end_row=r, end_column=last)
    _text(ws['B1'], title)
    ws['B1'].font = Font(name='Aptos', size=18, bold=True, color=BLUE)
    _text(ws['A2'], subtitle)
    ws['A2'].font = Font(name='Aptos', size=10, color='667387')
    for cell in ws[4][:last]:
        cell.fill = PatternFill('solid', fgColor=RED)
    logo = Image(BytesIO(files('runner.report_assets').joinpath('in-groupe.png').read_bytes()))
    logo.width, logo.height = 70, 42
    ws.add_image(logo, 'A1')
    for i, header in enumerate(headers, 1):
        cell = ws.cell(HEADER, i)
        _text(cell, header)
        cell.font = Font(name='Aptos', size=11, bold=True, color='FFFFFF')
        cell.fill = PatternFill('solid', fgColor=BLUE)
        cell.alignment = WRAP
        ws.column_dimensions[letter(i)].width = widths.get(header, 18)
    ws.sheet_properties.pageSetUpPr.fitToPage = True
    ws.page_setup.orientation = 'landscape'
    ws.page_setup.paperSize = ws.PAPERSIZE_A3
    ws.page_setup.fitToWidth, ws.page_setup.fitToHeight = 1, 0
    ws.print_title_rows = '1:6'
    ws.oddFooter.center.text = 'IN Groupe · Pytest Runner'
    ws.oddFooter.right.text = '&P / &N'


def _paint(cell, label):
    fill, ink = COLORS.get(label, COLORS[NOT_RUN_YET])
    cell.fill = PatternFill('solid', fgColor=fill)
    cell.font = Font(name='Aptos', size=11, bold=True, color=ink)
    cell.alignment = Alignment(horizontal='center', vertical='center', wrap_text=True)


def _restore(target, source):
    target.value = source.value
    target.data_type = source.data_type
    target._style = copy(source._style)
    target.comment = copy(source.comment)
    if source.hyperlink:
        target.hyperlink = copy(source.hyperlink)
    if source.data_type == 'f' and target.coordinate != source.coordinate:
        target.value = Translator(source.value, origin=source.coordinate).translate_formula(target.coordinate)


def _ticket(cell):
    """Une URL Jira collee garde son lien et affiche seulement la cle."""
    value = cell.value
    if isinstance(value, str) and value.startswith(('https://', 'http://')):
        cell.hyperlink = value
        match = re.search(r'/browse/([A-Za-z][A-Za-z0-9_]*-\d+)(?:[/?#]|$)', value)
        if match:
            _text(cell, match[1])
        cell.font = Font(name='Aptos', size=11, color=BLUE, underline='single')
    elif cell.hyperlink:
        match = re.search(r'/browse/([^/?#]+)', cell.hyperlink.target or '')
        if not match or match[1] != value:
            cell.hyperlink = None


def _verdict_text(row, reader):
    outcomes = row.outcomes(reader)
    if not outcomes:
        return NOT_RUN_YET
    if len(row.cases) == 1:
        return row.verdict(reader).label
    counts = Counter(outcome.status for outcome in outcomes.values())
    parts = [f'{counts[status]} {status.label}' for status in
             (Status.ERROR, Status.FAILED, Status.SKIPPED, Status.PASSED) if counts[status]]
    missing = len(row.cases) - len(outcomes)
    if missing:
        parts.append(f'{missing} not run yet')
    return ' · '.join(parts)


def _note(row, reader, detailed):
    """Detail d'une cellule de verdict, seulement quand il apporte quelque chose.

    Avec un seul lecteur, Run, Date et Tries ont leurs colonnes : la note ne
    garde que l'historique d'un cas. Avec plusieurs lecteurs, ces colonnes
    n'existent pas et la note les porte.
    """
    outcomes = row.outcomes(reader)
    lines = []
    if detailed and outcomes:
        latest = row.latest(reader)
        lines.append(f'Run: {run_label(latest.entry)} · {run_date(latest.entry)}')
        lines.append(f'Cases: {len(outcomes)}/{len(row.cases)}')
        if row.flags(reader):
            lines.append('Flag: ' + ' · '.join(row.flags(reader)))
    if len(row.cases) == 1 and outcomes:
        outcome = next(iter(outcomes.values()))
        if outcome.tries > 1 or outcome.unstable:
            lines.append(' → '.join(f'{run_date(entry)} {status.label} ({run_label(entry)})'
                                    for entry, status in outcome.history))
        if outcome.unstable:
            counts = Counter(status.label for status in outcome.executions)
            lines.append('Executions in the latest run: '
                         + ', '.join(f'{n} {label}' for label, n in sorted(counts.items())))
    if not detailed and not any('→' in line or 'Executions' in line for line in lines):
        return ''
    return '\n'.join(lines)[:32000]


def _custom(name):
    return name not in COLUMNS and not name.startswith(VERDICT_PREFIX) and name != 'Reader differences'


def _headers(readers, custom):
    if len(readers) == 1:
        return list(COLUMNS[:-1]) + custom + ['Row ID']
    return (['Name'] + [VERDICT_PREFIX + (reader or 'No reader') for reader in readers]
            + ['Reader differences', 'Flag', 'Jira ticket', 'Comment'] + custom + ['Row ID'])


def _results(ws, info, rows, saved, old_headers):
    readers = info.readers
    single = len(readers) == 1
    compact_sources = not single and len(rows) * len(readers) > PROVENANCE_NOTE_LIMIT
    source_cells = {}
    custom = [name for name in old_headers if _custom(name)]
    headers = _headers(readers, custom)
    widths = {'Name': 60, 'Verdict': 28, 'Cases': 9, 'Tries': 8, 'Date': 17, 'Run': 24, 'Flag': 18,
              'Jira ticket': 16, 'Comment': 48, 'Reader differences': 14}
    widths.update({VERDICT_PREFIX + (reader or 'No reader'): 26 for reader in readers})
    _base(ws, f'Qualification {info.version} · Results',
          f'Detail shown: {info.level} · Use + / − or the outline numbers on the left to change the detail · '
          + ('Click a verdict for its source run; notes show repeated executions'
             if compact_sources else 'Add Jira tickets and comments on any row'), headers, widths)
    cols = {name: i for i, name in enumerate(headers, 1)}
    verdict_cols = [cols['Verdict']] if single else [cols[VERDICT_PREFIX + (r or 'No reader')] for r in readers]
    ws.column_dimensions[letter(cols['Row ID'])].hidden = True
    ws.freeze_panes = 'B7'
    ws.sheet_properties.outlinePr.summaryBelow = False
    seen, previous, opened, anchors = set(), None, [], {}
    # Une seule passe : chaque test different compte pour tous ses parents.
    differing = Counter()
    if not single:
        for row in rows:
            if row.kind is Kind.TEST and row.differs(readers):
                parts = row.path.split(' / ')
                for i in range(1, len(parts)):
                    differing['group:' + ' / '.join(parts[:i])] += 1
    for row in rows:
        seen.add(row.key)
        r = _row(ws, [None] * len(headers))
        # Un lien vers une ligne repliee tomberait sur une ligne masquee : il
        # vise alors le parent ouvert le plus proche.
        while opened and opened[-1][0] >= row.depth:
            opened.pop()
        if visible(row, info.level):
            opened.append((row.depth, r))
        anchors[row.key] = opened[-1][1] if opened else r
        values = {'Name': row.name, 'Row ID': row.key}
        if single:
            reader = readers[0]
            latest = row.latest(reader)
            values.update({'Cases': f'{len(row.outcomes(reader))}/{len(row.cases)}',
                           'Date': run_date(latest.entry) if latest else '',
                           'Flag': ' · '.join(row.flags(reader))})
            if row.is_test:
                values['Tries'] = max((outcome.tries for outcome in row.outcomes(reader).values()), default=0)
                values['Run'] = run_label(latest.entry) if latest else ''
        else:
            flags = [f'{reader or "No reader"}: {flag}' for reader in readers for flag in row.flags(reader)]
            values['Flag'] = ' · '.join(flags)
            if row.kind is Kind.TEST or row.kind is Kind.CASE:
                values['Reader differences'] = 'Yes' if row.differs(readers) else ''
            else:
                values['Reader differences'] = differing[row.key] or ''
        for name, value in values.items():
            cell = ws.cell(r, cols[name])
            _text(cell, value) if isinstance(value, str) else setattr(cell, 'value', value)
        dimension = ws.row_dimensions[r]
        dimension.height = 24
        dimension.outlineLevel = min(row.depth, 7)
        dimension.hidden = not visible(row, info.level)
        if previous is not None and dimension.hidden and not ws.row_dimensions[previous].hidden:
            # Parent replie : Excel affiche un + a cote de lui.
            ws.row_dimensions[previous].collapsed = True
        previous = r
        name = ws.cell(r, cols['Name'])
        name.alignment = Alignment(horizontal='left', vertical='center', indent=min(row.depth * 2, 15))
        if not row.is_test:
            name.font = Font(name='Aptos', size=11, bold=True, color=BLUE)
            for c in range(1, cols['Jira ticket']):
                if c not in verdict_cols:
                    ws.cell(r, c).fill = PatternFill('solid', fgColor=GROUP_FILL)
        elif row.kind is Kind.CASE:
            name.font = Font(name='Aptos', size=10, color='475569')
        for reader, c in zip(readers, verdict_cols):
            verdict = ws.cell(r, c)
            _text(verdict, _verdict_text(row, reader))
            _paint(verdict, category(row, reader))
            if compact_sources:
                latest = row.latest(reader)
                if latest:
                    source_cells.setdefault((reader, latest.entry.id), []).append(verdict)
            note = _note(row, reader, detailed=not single and not compact_sources)
            if note:
                verdict.comment = Comment(note, 'Pytest Runner')
        if values.get('Flag'):
            ws.cell(r, cols['Flag']).font = Font(name='Aptos', size=11, bold=True, color='9A3412')
        if values.get('Reader differences'):
            ws.cell(r, cols['Reader differences']).font = Font(name='Aptos', size=11, bold=True, color='9A3412')
        _annotations(ws, r, cols, saved.get(row.key), custom)
    retained = [(key, old) for key, old in saved.items()
                if key not in seen and key != 'section:unavailable' and _annotated(old, custom)]
    if retained:
        r = _row(ws, [None] * len(headers))
        _text(ws.cell(r, cols['Name']), 'Not in current collection')
        ws.cell(r, cols['Name']).font = Font(name='Aptos', size=11, bold=True, color='475569')
        _text(ws.cell(r, cols['Row ID']), 'section:unavailable')
    for key, old in retained:
        # Une ligne annotee qui n'est plus collectee garde son ticket et son commentaire.
        r = _row(ws, [None] * len(headers))
        _text(ws.cell(r, cols['Name']), old['Name'].value if 'Name' in old and old['Name'].value else key)
        ws.cell(r, cols['Name']).alignment = Alignment(horizontal='left', vertical='center', indent=2)
        ws.row_dimensions[r].outlineLevel = 1
        for c in verdict_cols:
            _text(ws.cell(r, c), 'Not collected')
            _paint(ws.cell(r, c), 'Not collected')
        _text(ws.cell(r, cols['Row ID']), key)
        _annotations(ws, r, cols, old, custom)
    ws.sheet_format.outlineLevelRow = min(max((row.depth for row in rows), default=0), 7)
    return cols, len(retained), anchors, source_cells


def _annotated(row, custom):
    return any(row[name].value is not None or row[name].comment is not None
               for name in ('Jira ticket', 'Comment', *custom) if name in row)


def _annotations(ws, r, cols, old, custom):
    for name in ('Jira ticket', 'Comment', *custom):
        target = ws.cell(r, cols[name])
        target.fill = PatternFill('solid', fgColor=NOTES)
        target.font, target.alignment = FONT, WRAP
        if old is not None and name in old:
            _restore(target, old[name])
    comment = ws.cell(r, cols['Comment']).value
    if comment:
        height = sum(max(1, (len(part) + 44) // 45) for part in str(comment).split('\n'))
        ws.row_dimensions[r].height = max(24, min(409, height * 15 + 8))
    _ticket(ws.cell(r, cols['Jira ticket']))


def _header(ws, r, count):
    for c in range(1, count + 1):
        ws.cell(r, c).font = Font(name='Aptos', bold=True, color='FFFFFF')
        ws.cell(r, c).fill = PatternFill('solid', fgColor=BLUE)
        ws.cell(r, c).alignment = WRAP


def _summary(ws, info, rows, runs, nodeids, results, cols, positions, anchors, retained, source_cells):
    readers = info.readers
    covers = {reader: _cover(rows, reader) for reader in readers}
    entries = [entry for reader in readers for entry in runs[reader]]
    dates = sorted(entry.timestamp for entry in entries)
    period = (f'runs from {datetime.fromtimestamp(dates[0]):%Y-%m-%d} to {datetime.fromtimestamp(dates[-1]):%Y-%m-%d}'
              if dates else 'no run selected')
    names = ', '.join(reader or 'No reader' for reader in readers)
    _base(ws, f'Qualification {info.version} · {names}',
          f'{Path(info.workspace).name or info.workspace} · YAML {info.yaml or "none"} · '
          f'{period} · {len(entries)} runs', ['Overview', 'Count', ''], {'Overview': 48, 'Count': 18, '': 60})
    ws.freeze_panes = None
    _text(ws['A3'], f'Generated {datetime.now():%Y-%m-%d %H:%M} · Latest verdict per test · '
          'Worst verdict when a test repeats within a run')
    tests = [row for row in rows if row.kind is Kind.TEST]
    end = max(results._current_row, FIRST)
    span = lambda name: f"'Results'!${letter(cols[name])}${FIRST}:${letter(cols[name])}${end}"
    caches, source_caches = {}, {}
    metrics = [('Functions', len(tests), 'Parameterized cases are grouped under their function.'),
               ('Cases', next(iter(covers.values())).cases, 'Status totals below count individual cases.')]
    if len(readers) > 1:
        metrics.append(('Functions with reader differences', sum(row.differs(readers) for row in tests),
                        'Same test, different verdict between readers.'))
    metrics += [('Rows with a Jira ticket', None, ''), ('Rows with a comment', None, '')]
    if retained:
        metrics.append(('Annotated rows not collected', retained, 'Kept at the end of Results.'))
    for name, value, hint in metrics:
        r = _row(ws, [name, value, hint])
        ws.row_dimensions[r].height = 24
        if name in ('Rows with a Jira ticket', 'Rows with a comment'):
            column = 'Jira ticket' if 'Jira' in name else 'Comment'
            ws.cell(r, 2, f'=COUNTIF({span(column)},"?*")')
            caches[f'B{r}'] = sum(bool(results.cell(i, cols[column]).value) for i in range(FIRST, end + 1))
        ws.cell(r, 2).alignment = Alignment(horizontal='center', vertical='center')
    _row(ws, [])
    statuses = ('PASSED', 'FAILED', 'ERROR', 'SKIPPED', NOT_RUN_YET)
    r = _row(ws, ['Reader', 'Case coverage', 'Complete functions', 'Partial functions',
                  'PASSED cases', 'FAILED cases', 'ERROR cases', 'SKIPPED cases', 'Not run cases'])
    _header(ws, r, 9)
    ws.row_dimensions[r].height = 36
    for c, label in enumerate(statuses, 5):
        _paint(ws.cell(r, c), label)
    for col, width in (('D', 14), ('E', 12), ('F', 12), ('G', 12), ('H', 12), ('I', 14)):
        ws.column_dimensions[col].width = width
    for reader in readers:
        cover = covers[reader]
        counts = Counter(outcome.status.label for row in tests for outcome in row.outcomes(reader).values())
        counts[NOT_RUN_YET] = cover.cases - cover.cases_run
        r = _row(ws, [reader or 'No reader', f'{cover.percent} %', cover.complete, cover.partial,
                      *(counts[label] for label in statuses)])
        ws.cell(r, 2).font = Font(name='Aptos', size=12, bold=True, color=BLUE)
        for c in range(2, 10):
            ws.cell(r, c).alignment = Alignment(horizontal='center', vertical='center')
    _row(ws, [])
    per_reader = [(reader, label) for reader in readers for label in statuses]
    group_headers = ['Group', 'Functions'] + [label if len(readers) == 1 else f'{label} · {reader or "No reader"}'
                                          for reader, label in per_reader]
    r = _row(ws, group_headers)
    _header(ws, r, len(group_headers))
    ws.row_dimensions[r].height = 72 if len(readers) > 1 else 30
    for group, members in group_members(rows).items():
        values = [group, len(members)]
        for reader, label in per_reader:
            found = Counter(category(row, reader) for row in members)
            values.append(found[label])
        r = _row(ws, values)
        for c, (reader, label) in enumerate(per_reader, 3):
            if label in ('FAILED', 'ERROR') and values[c - 1]:
                ws.cell(r, c).font = Font(name='Aptos', bold=True, color=COLORS[label][1])
    failing = [row for row in tests if any(row.verdict(reader) in (Status.FAILED, Status.ERROR) for reader in readers)]
    if failing:
        _row(ws, [])
        headers = (['Failed / error functions'] + ([] if len(readers) == 1 else [reader or 'No reader' for reader in readers])
                   + (['Verdict'] if len(readers) == 1 else []) + ['Jira ticket', 'Comment'])
        _header(ws, _row(ws, headers), len(headers))
        jira, comment = letter(cols['Jira ticket']), letter(cols['Comment'])
        for row in failing:
            target = positions[row.key]
            r = _row(ws, [row.path] + [_verdict_text(row, reader) for reader in readers] + [None, None])
            ws.cell(r, 1).hyperlink = f"#'Results'!A{anchors[row.key]}"
            ws.cell(r, 1).font = Font(name='Aptos', size=11, color=BLUE, underline='single')
            for c, reader in enumerate(readers, 2):
                _paint(ws.cell(r, c), category(row, reader))
            # Formules : un ticket saisi ensuite dans Results apparait ici aussi.
            first = len(readers) + 2
            for c, column, source in ((first, jira, 'Jira ticket'), (first + 1, comment, 'Comment')):
                ref = f"'Results'!${column}${target}"
                ws.cell(r, c, f'=IF({ref}="","",{ref})')
                caches[f'{letter(c)}{r}'] = results.cell(target, cols[source]).value or ''
    _row(ws, [])
    _header(ws, _row(ws, ['Run', 'Date', 'Reader', 'Results', '', 'Gives', 'YAML']), 7)
    for reader in readers:
        given = contributions(runs[reader], nodeids)
        for entry in sorted(runs[reader], key=lambda entry: entry.timestamp, reverse=True):
            own = run_fingerprint(entry)
            r = _row(ws, [run_label(entry), run_date(entry), reader or 'No reader', entry.summary, '',
                          f'{given[entry.id]} tests', 'Same' if own == info.yaml else f'Other ({own or "none"})'])
            for cell in source_cells.pop((reader, entry.id), ()):
                # HYPERLINK formulas work in Excel 2016 and avoid its 65,530
                # native-hyperlink limit (30,000 cases x 3 readers exceeds it).
                value = str(cell.value)
                source_caches[cell.coordinate] = value
                label = value.replace('"', '""')
                cell.value = f"""=HYPERLINK("#'Summary'!A{r}","{label}")"""
            ws.merge_cells(start_row=r, start_column=4, end_row=r, end_column=5)
            if own != info.yaml:
                ws.cell(r, 7).font = Font(name='Aptos', bold=True, color='9A3412')
    _row(ws, [])
    for text in ('Save and close this file before using Update qualification report… in Pytest Runner.',
                 'Keep the Results headers and the hidden Row ID column; add your own columns on the right.'):
        r = _row(ws, [text])
        ws.merge_cells(start_row=r, start_column=1, end_row=r, end_column=7)
    return caches, covers, source_caches


def _cache_formulas(path, caches):
    # Affichage initial pour les visionneuses sans moteur de calcul ; Excel
    # recalcule quand meme les formules apres chaque saisie.
    temporary = path.with_suffix('.cached.xlsx')
    pattern = re.compile(rb'<c\b([^>]*\br="([^"]+)"[^>]*)>(.*?)</c>', re.S)
    try:
        with ZipFile(path) as src, ZipFile(temporary, 'w', ZIP_DEFLATED) as dst:
            for item in src.infolist():
                values = caches.get(item.filename)
                if not values:
                    # Results XML can be tens of MB. It is not modified here:
                    # stream it instead of holding a second full sheet in RAM.
                    with src.open(item) as source, dst.open(copy(item), 'w') as target:
                        copyfileobj(source, target, 1024 * 1024)
                    continue
                data = src.read(item.filename)
                if values:
                    def replace(match):
                        value = values.get(match[2].decode())
                        if value is None or b'<f' not in match[3]:
                            return match[0]
                        attrs = re.sub(rb'\s+t="[^"]*"', b'', match[1])
                        content = re.sub(rb'<v(?:\s[^>]*)?>.*?</v>|<v\s*/>', b'', match[3], flags=re.S)
                        kind = b'' if type(value) in (int, float) else b' t="str"'
                        return (b'<c' + attrs + kind + b'>' + content
                                + ('<v>' + escape(str(value)) + '</v></c>').encode())
                    data = pattern.sub(replace, data)
                dst.writestr(copy(item), data)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


@dataclass(frozen=True, slots=True)
class SavedCell:
    """Editable content without Cell -> Worksheet -> old workbook ownership."""
    value: object
    data_type: str
    _style: object
    comment: object
    hyperlink: object
    coordinate: str

    @classmethod
    def capture(cls, cell):
        return cls(cell.value, cell.data_type, copy(cell._style), copy(cell.comment),
                   copy(cell.hyperlink), cell.coordinate)


def _saved(book):
    ws = book['Results']
    headers = [cell.value for cell in ws[HEADER]]
    if any(not isinstance(v, str) or not v.strip() for v in headers) or len(set(headers)) != len(headers):
        raise ValueError('Results needs unique, non-empty column headers on row 6.')
    cols = {name: i for i, name in enumerate(headers, 1)}
    if not {'Row ID', 'Jira ticket', 'Comment'} <= set(cols):
        raise ValueError('Keep the Results headers and the hidden Row ID column to update this report.')
    saved, seen = {}, set()
    editable = ['Name', 'Jira ticket', 'Comment', *(name for name in headers if _custom(name))]
    editable = [name for name in editable if name in cols]
    for cells in ws.iter_rows(min_row=FIRST):
        key = cells[cols['Row ID'] - 1].value
        if not key:
            if any(cell.value is not None for cell in cells):
                raise ValueError(f'Results row {cells[0].row} has no Row ID. The report has not been updated.')
            continue
        if not isinstance(key, str) or key in seen:
            raise ValueError('Duplicate or invalid Row ID. The report has not been updated.')
        seen.add(key)
        # Generated verdict cells never need to be retained. Detached copies
        # preserve editable formulas, styles, comments and links, without keeping
        # every cell of the old Results/Summary alive during the new export.
        saved[key] = {name: SavedCell.capture(cells[cols[name] - 1]) for name in editable}
    return headers, saved


def write_report(destination, *, workspace, yaml, readers, version, nodeids, runs, known=None,
                 level=DEFAULT_LEVEL):
    """Cree ou met a jour un rapport ; Jira, commentaires et colonnes perso suivent le Row ID.

    `runs` et `known` associent chaque lecteur a ses runs ; un lecteur ajoute ou
    retire change les colonnes de verdict sans toucher aux annotations.
    """
    destination = Path(destination)
    if destination.suffix.lower() != '.xlsx':
        raise ValueError('Save the qualification report as an .xlsx file.')
    if level not in LEVELS:
        raise ValueError(f'Choose a detail level among: {", ".join(LEVELS)}.')
    readers = tuple(dict.fromkeys(readers))
    if not readers:
        raise ValueError('Choose at least one reader.')
    nodeids = list(dict.fromkeys(nodeids))
    if not nodeids:
        raise ValueError('Collect tests before creating a qualification report.')
    runs = {reader: tuple(runs.get(reader, ())) for reader in readers}
    if any(entry.reader != reader or workspace_key(entry.workspace) != workspace_key(workspace)
           for reader in readers for entry in runs[reader]):
        raise ValueError('Every run must come from this project and its reader.')
    known = known or {}
    version = version.strip() or 'Untitled version'
    original = sha256(destination.read_bytes()).digest() if destination.exists() else None
    if original is not None:
        book = _open(destination)
        check_scope(_info(book), workspace)
        old_headers, saved = _saved(book)
        for name in ('Summary', 'Results', META):
            book.remove(book[name])
        # Worksheets and cells form ownership cycles. Release the removed sheets
        # before allocating their replacements, rather than doubling peak RAM.
        gc.collect()
    else:
        book = Workbook(); book.remove(book.active)
        old_headers, saved = [], {}
    info = ReportInfo(workspace_key(workspace), yaml, readers, version,
                      {reader: tuple(entry.id for entry in runs[reader]) for reader in readers},
                      {reader: tuple(dict.fromkeys([*known.get(reader, ()), *(e.id for e in runs[reader])]))
                       for reader in readers}, level)
    rows = tree_rows(nodeids, {reader: merge(runs[reader]) for reader in readers})
    results = book.create_sheet('Results', 0)
    cols, retained, anchors, source_cells = _results(results, info, rows, saved, old_headers)
    if results.max_row > 1048576 or results.max_column > 16384:
        raise ValueError('This collection exceeds the Excel worksheet size limit.')
    positions = {row.key: FIRST + i for i, row in enumerate(rows)}
    summary = book.create_sheet('Summary', 0)
    caches, covers, source_caches = _summary(summary, info, rows, runs, nodeids, results, cols, positions,
                                            anchors, retained, source_cells)
    meta = book.create_sheet(META)
    meta.sheet_state = 'veryHidden'
    for ref, value in (('A1', SCHEMA), ('B1', info.workspace), ('C1', yaml),
                       ('D1', json.dumps(list(readers), ensure_ascii=False)), ('E1', version), ('F1', level)):
        _text(meta[ref], value)
    for reader in readers:
        included = set(info.included[reader])
        for run_id in info.known[reader]:
            meta.append([run_id, reader, 'included' if run_id in included else 'excluded'])
    book.calculation.fullCalcOnLoad = True
    book.active = 0
    temporary = None
    try:
        with NamedTemporaryFile(dir=destination.parent, suffix='.xlsx', delete=False) as stream:
            temporary = Path(stream.name)
        book.save(temporary)
        _cache_formulas(temporary, {'xl/worksheets/sheet1.xml': caches,
                                   'xl/worksheets/sheet2.xml': source_caches})
        if original is None and destination.exists():
            raise FileExistsError('A file was created at this path meanwhile. Choose another name.')
        if original is not None and (not destination.exists()
                                     or sha256(destination.read_bytes()).digest() != original):
            raise ValueError('The report changed during the update. Save and close it in Excel, then try again.')
        try:
            os.replace(temporary, destination)
        except PermissionError as exc:
            raise ValueError('Close the report in Excel, then try again.') from exc
    finally:
        book.close()
        if temporary:
            temporary.unlink(missing_ok=True)
    return covers
