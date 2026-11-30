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
from hashlib import sha256
from html import escape
from importlib.resources import files
from io import BytesIO
import os
from pathlib import Path
import re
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

SCHEMA = 'Pytest Runner qualification 2'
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
            if workspace_key(entry.workspace) == key and entry.reader == reader and run_verdicts(entry)]
    return tuple(sorted(runs, key=lambda entry: entry.timestamp, reverse=True))


def readers_with_runs(entries, workspace):
    """Lecteurs ayant au moins un run exploitable, le plus recent d'abord."""
    key, seen = workspace_key(workspace), {}
    for entry in sorted(entries, key=lambda entry: entry.timestamp, reverse=True):
        if (workspace_key(entry.workspace) == key
                and entry.reader not in seen and run_verdicts(entry)):
            seen[entry.reader] = entry.timestamp
    return tuple(seen)


def _executed(name):
    status = Status.__members__.get(str(name))
    # NOT RUN signale une execution manquante : il n'efface jamais un vrai verdict.
    return status if status in VERDICTS else None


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
    outcomes: dict        # nodeid -> Outcome, cas executes seulement

    @property
    def verdict(self):
        """Pire verdict execute ; None si aucun cas n'a encore tourne."""
        values = [outcome.status for outcome in self.outcomes.values()]
        return worst(values) if values else None

    @property
    def latest(self):
        return max(self.outcomes.values(), key=lambda outcome: outcome.entry.timestamp, default=None)

    @property
    def is_test(self):
        return self.kind in (Kind.TEST, Kind.CASE)

    @property
    def flags(self):
        if not self.is_test:
            return []
        flags = []
        if any(outcome.unstable for outcome in self.outcomes.values()):
            flags.append('Unstable')
        earlier = {outcome.was.label for outcome in self.outcomes.values() if outcome.was}
        flags.extend(f'Was {label}' for label in sorted(earlier))
        if self.outcomes and len(self.outcomes) < len(self.cases):
            flags.append(f'Partial {len(self.outcomes)}/{len(self.cases)}')
        return flags


def tree_rows(nodeids, outcomes):
    """Arbre de collecte, dans l'ordre de pytest ; cles stables d'une version a l'autre."""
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
        rows.append(Row(key, node.name, node.kind, len(names) - 1, ' / '.join(names), cases,
                        {nodeid: outcomes[nodeid] for nodeid in cases if nodeid in outcomes}))
        for child in node.children:
            visit(child, names)

    for root in build_tree(list(dict.fromkeys(nodeids))):
        visit(root, ())
    return rows


def lines(nodeids, outcomes):
    """Une ligne par test (fonction), cas parametres regroupes."""
    return [row for row in tree_rows(nodeids, outcomes) if row.kind is Kind.TEST]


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


def category(row):
    return row.verdict.label if row.verdict else NOT_RUN_YET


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
        return int(100 * self.cases_run / self.cases) if self.cases else 0


def coverage(nodeids, runs):
    return _cover(tree_rows(nodeids, merge(runs)))


def _cover(rows):
    tests = [row for row in rows if row.kind is Kind.TEST]
    return Coverage(len(tests),
                    sum(len(row.outcomes) == len(row.cases) for row in tests),
                    sum(0 < len(row.outcomes) < len(row.cases) for row in tests),
                    sum(not row.outcomes for row in tests),
                    sum(len(row.cases) for row in tests),
                    sum(len(row.outcomes) for row in tests),
                    tuple(row.path for row in rows if row.kind is Kind.MODULE and not row.outcomes))


# ---------------------------------------------------------------------------
# Lecture d'un rapport existant
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class ReportInfo:
    workspace: str
    yaml: str
    reader: str
    version: str
    included: tuple
    known: tuple
    level: str = DEFAULT_LEVEL


def _open(path):
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter('always')
        book = load_workbook(path)
    if caught:
        raise ValueError('This workbook uses Excel features that cannot be kept: '
                         + '; '.join(str(w.message) for w in caught)
                         + '. Save a simpler copy, then update it.')
    if META not in book or book[META]['A1'].value != SCHEMA:
        book.close()
        raise ValueError('Choose a qualification report created by this version of Pytest Runner.')
    return book


def _info(book):
    meta = book[META]
    included, known = [], []
    for run_id, state in meta.iter_rows(min_row=2, max_col=2, values_only=True):
        if not run_id:
            continue
        known.append(str(run_id))
        if state == 'included':
            included.append(str(run_id))
    value = lambda ref: str(meta[ref].value or '')
    level = value('F1') if value('F1') in LEVELS else DEFAULT_LEVEL
    return ReportInfo(value('B1'), value('C1'), value('D1'), value('E1'), tuple(included), tuple(known), level)


def read_report(path):
    book = _open(path)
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


def _verdict_text(row):
    if not row.outcomes:
        return NOT_RUN_YET
    if len(row.cases) == 1:
        return row.verdict.label
    counts = Counter(outcome.status for outcome in row.outcomes.values())
    parts = [f'{counts[status]} {status.label}' for status in
             (Status.ERROR, Status.FAILED, Status.SKIPPED, Status.PASSED) if counts[status]]
    missing = len(row.cases) - len(row.outcomes)
    if missing:
        parts.append(f'{missing} not run yet')
    return ' · '.join(parts)


def _note(row):
    """Historique d'un seul cas, seulement quand il apporte quelque chose.

    Les lignes parents n'en ont pas : leurs enfants donnent deja le detail.
    """
    if len(row.cases) != 1 or not row.outcomes:
        return ''
    outcome = next(iter(row.outcomes.values()))
    if outcome.tries < 2 and not outcome.unstable:
        return ''
    text = ' → '.join(f'{run_date(entry)} {status.label} ({run_label(entry)})' for entry, status in outcome.history)
    if outcome.unstable:
        counts = Counter(status.label for status in outcome.executions)
        text += '\nExecutions in the latest run: ' + ', '.join(f'{n} {label}' for label, n in sorted(counts.items()))
    return text[:32000]


def _results(ws, info, rows, saved, old_headers):
    custom = [name for name in old_headers if name not in COLUMNS]
    headers = list(COLUMNS[:-1]) + custom + ['Row ID']
    widths = {'Name': 60, 'Verdict': 28, 'Cases': 9, 'Tries': 8, 'Date': 17,
              'Run': 24, 'Flag': 18, 'Jira ticket': 16, 'Comment': 48}
    _base(ws, f'Qualification {info.version} · Results',
          f'Detail shown: {info.level} · Use + / − or the outline numbers on the left to change the detail · '
          'Add Jira tickets and comments on any row', headers, widths)
    cols = {name: i for i, name in enumerate(headers, 1)}
    ws.column_dimensions[letter(cols['Row ID'])].hidden = True
    ws.freeze_panes = 'B7'
    ws.sheet_properties.outlinePr.summaryBelow = False
    seen, previous, opened, anchors = set(), None, [], {}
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
        latest = row.latest
        values = {'Name': row.name, 'Verdict': _verdict_text(row),
                  'Cases': f'{len(row.outcomes)}/{len(row.cases)}',
                  'Date': run_date(latest.entry) if latest else '', 'Flag': ' · '.join(row.flags),
                  'Row ID': row.key}
        if row.is_test:
            values['Tries'] = max((outcome.tries for outcome in row.outcomes.values()), default=0)
            values['Run'] = run_label(latest.entry) if latest else ''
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
                if c != cols['Verdict']:
                    ws.cell(r, c).fill = PatternFill('solid', fgColor=GROUP_FILL)
        elif row.kind is Kind.CASE:
            name.font = Font(name='Aptos', size=10, color='475569')
        verdict = ws.cell(r, cols['Verdict'])
        _paint(verdict, category(row))
        note = _note(row)
        if note:
            verdict.comment = Comment(note, 'Pytest Runner')
        if row.flags:
            ws.cell(r, cols['Flag']).font = Font(name='Aptos', size=11, bold=True, color='9A3412')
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
        _text(ws.cell(r, cols['Verdict']), 'Not collected')
        _paint(ws.cell(r, cols['Verdict']), 'Not collected')
        _text(ws.cell(r, cols['Row ID']), key)
        _annotations(ws, r, cols, old, custom)
    ws.sheet_format.outlineLevelRow = min(max((row.depth for row in rows), default=0), 7)
    return cols, len(retained), anchors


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


def _summary(ws, info, rows, runs, nodeids, results, cols, positions, anchors, retained):
    cover = _cover(rows)
    dates = sorted(entry.timestamp for entry in runs)
    period = (f'runs from {datetime.fromtimestamp(dates[0]):%Y-%m-%d} to {datetime.fromtimestamp(dates[-1]):%Y-%m-%d}'
              if dates else 'no run selected')
    _base(ws, f'Qualification {info.version} · {info.reader or "No reader"}',
          f'{Path(info.workspace).name or info.workspace} · YAML {info.yaml or "none"} · '
          f'{period} · {len(runs)} runs', ['Overview', 'Count', ''], {'Overview': 48, 'Count': 18, '': 60})
    ws.freeze_panes = None
    _text(ws['A3'], f'Generated {datetime.now():%Y-%m-%d %H:%M} · Latest verdict per test · '
          'Worst verdict when a test repeats within a run')
    tests = [row for row in rows if row.kind is Kind.TEST]
    by_category = Counter(category(row) for row in tests)
    end = max(results._current_row, FIRST)
    span = lambda name: f"'Results'!${letter(cols[name])}${FIRST}:${letter(cols[name])}${end}"
    caches = {}
    metrics = [('Coverage', f'{cover.percent} %', f'{cover.cases_run} of {cover.cases} collected cases have a verdict.'),
               ('Tests', cover.tests, 'Parameterized cases are grouped under their test.'),
               ('Complete tests', cover.complete, ''), ('Partial tests', cover.partial, 'Some cases are not run yet.'),
               ('PASSED', by_category['PASSED'], 'Worst verdict of each test.'),
               ('FAILED', by_category['FAILED'], ''), ('ERROR', by_category['ERROR'], ''),
               ('SKIPPED', by_category['SKIPPED'], ''), (NOT_RUN_YET, by_category[NOT_RUN_YET], ''),
               ('Rows with a Jira ticket', None, ''), ('Rows with a comment', None, '')]
    if retained:
        metrics.append(('Annotated rows not collected', retained, 'Kept at the end of Results.'))
    for name, value, hint in metrics:
        r = _row(ws, [name, value, hint])
        ws.row_dimensions[r].height = 24
        if name in COLORS:
            _paint(ws.cell(r, 1), name)
            ws.cell(r, 1).alignment = WRAP
        if name in ('Rows with a Jira ticket', 'Rows with a comment'):
            column = 'Jira ticket' if 'Jira' in name else 'Comment'
            ws.cell(r, 2, f'=COUNTIF({span(column)},"?*")')
            caches[f'B{r}'] = sum(bool(results.cell(i, cols[column]).value) for i in range(FIRST, end + 1))
        ws.cell(r, 2).alignment = Alignment(horizontal='center', vertical='center')
    _row(ws, [])
    _header(ws, _row(ws, ['Group', 'Tests', 'PASSED', 'FAILED / ERROR', 'SKIPPED', NOT_RUN_YET]), 6)
    for col, width in (('D', 16), ('E', 12), ('F', 14)):
        ws.column_dimensions[col].width = width
    groups, current = {}, None
    for row in rows:
        if row.depth == 0:
            current = row.name
            groups.setdefault(current, Counter())
        if row.kind is Kind.TEST:
            groups[current][category(row)] += 1
    for group, counts in groups.items():
        r = _row(ws, [group, sum(counts.values()), counts['PASSED'], counts['FAILED'] + counts['ERROR'],
                      counts['SKIPPED'], counts[NOT_RUN_YET]])
        if counts['FAILED'] + counts['ERROR']:
            ws.cell(r, 4).font = Font(name='Aptos', bold=True, color=COLORS['FAILED'][1])
    failing = [row for row in tests if row.verdict in (Status.FAILED, Status.ERROR)]
    if failing:
        _row(ws, [])
        _header(ws, _row(ws, ['Failed tests', 'Verdict', 'Jira ticket', 'Comment']), 4)
        jira, comment = letter(cols['Jira ticket']), letter(cols['Comment'])
        for row in failing:
            target = positions[row.key]
            r = _row(ws, [row.path, _verdict_text(row), None, None])
            ws.cell(r, 1).hyperlink = f"#'Results'!A{anchors[row.key]}"
            ws.cell(r, 1).font = Font(name='Aptos', size=11, color=BLUE, underline='single')
            _paint(ws.cell(r, 2), category(row))
            # Formules : un ticket saisi ensuite dans Results apparait ici aussi.
            for c, column, source in ((3, jira, 'Jira ticket'), (4, comment, 'Comment')):
                ref = f"'Results'!${column}${target}"
                ws.cell(r, c, f'=IF({ref}="","",{ref})')
                caches[f'{letter(c)}{r}'] = results.cell(target, cols[source]).value or ''
    _row(ws, [])
    _header(ws, _row(ws, ['Run', 'Date', 'Results', '', '', 'Gives', 'YAML']), 7)
    given = contributions(runs, nodeids)
    for entry in sorted(runs, key=lambda entry: entry.timestamp, reverse=True):
        own = run_fingerprint(entry)
        r = _row(ws, [run_label(entry), run_date(entry), entry.summary, '', '', f'{given[entry.id]} tests',
                      'Same' if own == info.yaml else f'Other ({own or "none"})'])
        ws.merge_cells(start_row=r, start_column=3, end_row=r, end_column=5)
        if own != info.yaml:
            ws.cell(r, 7).font = Font(name='Aptos', bold=True, color='9A3412')
    _row(ws, [])
    for text in ('Save and close this file before using Update qualification report… in Pytest Runner.',
                 'Keep the Results headers and the hidden Row ID column; add your own columns on the right.'):
        r = _row(ws, [text])
        ws.merge_cells(start_row=r, start_column=1, end_row=r, end_column=7)
    return caches, cover


def _cache_formulas(path, caches):
    # Affichage initial pour les visionneuses sans moteur de calcul ; Excel
    # recalcule quand meme les formules apres chaque saisie.
    temporary = path.with_suffix('.cached.xlsx')
    pattern = re.compile(rb'<c\b([^>]*\br="([^"]+)"[^>]*)>(.*?)</c>', re.S)
    try:
        with ZipFile(path) as src, ZipFile(temporary, 'w', ZIP_DEFLATED) as dst:
            for item in src.infolist():
                data = src.read(item.filename)
                values = caches.get(item.filename)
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


def _saved(book):
    ws = book['Results']
    headers = [cell.value for cell in ws[HEADER]]
    if any(not isinstance(v, str) or not v.strip() for v in headers) or len(set(headers)) != len(headers):
        raise ValueError('Results needs unique, non-empty column headers on row 6.')
    cols = {name: i for i, name in enumerate(headers, 1)}
    if not {'Row ID', 'Jira ticket', 'Comment'} <= set(cols):
        raise ValueError('Keep the Results headers and the hidden Row ID column to update this report.')
    saved = {}
    for cells in ws.iter_rows(min_row=FIRST):
        key = cells[cols['Row ID'] - 1].value
        if not key:
            if any(cell.value is not None for cell in cells):
                raise ValueError(f'Results row {cells[0].row} has no Row ID. The report has not been updated.')
            continue
        if not isinstance(key, str) or key in saved:
            raise ValueError('Duplicate or invalid Row ID. The report has not been updated.')
        saved[key] = {name: cells[c - 1] for name, c in cols.items()}
    return headers, saved


def write_report(destination, *, workspace, yaml, reader, version, nodeids, runs, known=(), level=DEFAULT_LEVEL):
    """Cree ou met a jour un rapport ; Jira, commentaires et colonnes perso suivent le Row ID."""
    destination = Path(destination)
    if destination.suffix.lower() != '.xlsx':
        raise ValueError('Save the qualification report as an .xlsx file.')
    if level not in LEVELS:
        raise ValueError(f'Choose a detail level among: {", ".join(LEVELS)}.')
    nodeids = list(dict.fromkeys(nodeids))
    if not nodeids:
        raise ValueError('Collect tests before creating a qualification report.')
    if any(entry.reader != reader or workspace_key(entry.workspace) != workspace_key(workspace) for entry in runs):
        raise ValueError('Every run must come from this project and reader.')
    version = version.strip() or 'Untitled version'
    original = sha256(destination.read_bytes()).digest() if destination.exists() else None
    if original is not None:
        book = _open(destination)
        previous = _info(book)
        check_scope(previous, workspace)
        if previous.reader != reader:
            raise ValueError(f'This report is for reader {previous.reader or "No reader"}.')
        old_headers, saved = _saved(book)
        for name in ('Summary', 'Results', META):
            book.remove(book[name])
    else:
        book = Workbook(); book.remove(book.active)
        old_headers, saved = [], {}
    info = ReportInfo(workspace_key(workspace), yaml, reader, version, tuple(entry.id for entry in runs),
                      tuple(dict.fromkeys([*known, *(e.id for e in runs)])), level)
    rows = tree_rows(nodeids, merge(runs))
    results = book.create_sheet('Results', 0)
    cols, retained, anchors = _results(results, info, rows, saved, old_headers)
    if results.max_row > 1048576:
        raise ValueError('This collection exceeds the Excel worksheet size limit.')
    positions = {row.key: FIRST + i for i, row in enumerate(rows)}
    summary = book.create_sheet('Summary', 0)
    caches, cover = _summary(summary, info, rows, runs, nodeids, results, cols, positions, anchors, retained)
    meta = book.create_sheet(META)
    meta.sheet_state = 'veryHidden'
    for ref, value in (('A1', SCHEMA), ('B1', info.workspace), ('C1', yaml), ('D1', reader),
                       ('E1', version), ('F1', level)):
        _text(meta[ref], value)
    included = set(info.included)
    for run_id in info.known:
        meta.append([run_id, 'included' if run_id in included else 'excluded'])
    book.calculation.fullCalcOnLoad = True
    book.active = 0
    temporary = None
    try:
        with NamedTemporaryFile(dir=destination.parent, suffix='.xlsx', delete=False) as stream:
            temporary = Path(stream.name)
        book.save(temporary)
        _cache_formulas(temporary, {'xl/worksheets/sheet1.xml': caches})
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
    return cover
