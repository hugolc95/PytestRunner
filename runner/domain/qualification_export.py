"""Export Excel d'une qualification : un document a partager, jamais relu.

La page Qualification est la source : verdicts, tickets Jira et commentaires
y vivent. Le classeur n'a donc ni colonne cachee, ni feuille de metadonnees,
ni fusion d'annotations : on peut l'exporter autant de fois qu'on veut.
Overview reprend la vue de la page ; Results l'arbre, au niveau de detail
choisi ; Runs la liste des runs pris en compte.
"""
from datetime import datetime
from importlib.resources import files
from io import BytesIO
import os
import re
from pathlib import Path
from tempfile import NamedTemporaryFile

from openpyxl import Workbook, load_workbook
from openpyxl.comments import Comment
from openpyxl.drawing.image import Image
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter as letter

from runner.domain.models import Kind
from runner.domain.qualification_store import (BAD, CHANGE_STATES, CHANGES, run_date, run_label, ticket_entries,
                                               ticket_urls)
from runner.domain.xlsx_brand import BLUE, RED

HEADER, FIRST = 6, 7
LEVELS = ('Groups', 'Sub-groups', 'Files', 'Tests', 'Parameters')
COLORS = {'PASSED': ('DCFCE7', '166534'), 'FAILED': ('FEE2E2', 'B91C1C'),
          'ERROR': ('EDE9FE', '6D28D9'), 'SKIPPED': ('FEF3C7', '92400E'),
          'NOT RUN': ('DBEAFE', '1D4ED8'), 'Not run yet': ('E2E8F0', '475569')}
FONT = Font(name='Aptos', size=11, color='182333')
WRAP = Alignment(vertical='center', wrap_text=True)
GROUP_FILL = 'EAF0FA'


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


def _header(ws, r, count):
    for c in range(1, count + 1):
        ws.cell(r, c).font = Font(name='Aptos', bold=True, color='FFFFFF')
        ws.cell(r, c).fill = PatternFill('solid', fgColor=BLUE)
        ws.cell(r, c).alignment = WRAP


# Couleurs Excel des etats de la page (done, failed, partial, skipped, missing).
STATES = {'done': COLORS['PASSED'], 'failed': COLORS['FAILED'], 'partial': COLORS['SKIPPED'],
          'skipped': COLORS['SKIPPED'], 'missing': COLORS['Not run yet'],
          'info': ('DBEAFE', '1D4ED8'), 'same': ('F1F5F9', '64748B')}


def _state(cell, state):
    fill, ink = STATES[state]
    cell.fill = PatternFill('solid', fgColor=fill)
    cell.font = Font(name='Aptos', size=11, bold=state != 'missing', color=ink)
    cell.alignment = Alignment(horizontal='center', vertical='center')


def _in_level(node, level, base):
    """Lignes d'une feuille de niveau.

    `base` est la profondeur des groupes principaux : avec un dossier racine
    unique, la feuille Groups ne contiendrait sinon que ce dossier.
    """
    if level == 'Groups':
        return not node.leaf and node.depth <= base
    if level == 'Sub-groups':
        return not node.leaf and node.depth <= base + 1
    if level == 'Files':
        return node.kind in (Kind.FOLDER, Kind.MODULE)
    if level == 'Tests':
        return node.kind is not Kind.CASE
    return True


def main_groups(board):
    """Groupes principaux : on saute un dossier racine unique (souvent tests/)."""
    level = list(board.roots)
    while len(level) == 1 and any(not child.leaf for child in level[0].children):
        level = [child for child in level[0].children if not child.leaf] + [
            child for child in level[0].children if child.leaf]
    return level


def _walk(nodes):
    for node in nodes:
        yield node
        yield from _walk(node.children)


def _jira(cell, value):
    _text(cell, value)
    _ticket(cell)


def _tickets(board, notes):
    """Tickets de chaque ligne et ceux de ses descendants, sans modifier le tableau.

    Le tableau est partage avec la page pendant l'ecriture : on calcule a part.
    """
    own, below = {}, {}

    def visit(node):
        # Toute saisie compte (« jira22 », « 1423 ») : seules les cles CARD-12 etaient
        # reprises, et la feuille Jira restait vide malgre des tests annotes.
        own[node.key] = ticket_entries(notes.get(node.key, {}).get('jira', ''))
        found = []
        for child in node.children:
            for key in visit(child):
                if key not in found:
                    found.append(key)
        below[node.key] = [key for key in found if key not in own[node.key]]
        return own[node.key] + below[node.key]

    for root in board.roots:
        visit(root)
    return own, below


def _inherited(cell, keys):
    """Tickets des tests d'un groupe, en gris : ce ne sont pas ceux du groupe."""
    _text(cell, '↳ ' + ', '.join(keys))
    cell.font = Font(name='Aptos', size=10, italic=True, color='64748B')


KINDS = {Kind.FOLDER: 'Group', Kind.MODULE: 'File', Kind.CLASS: 'Class', Kind.TEST: 'Test', Kind.CASE: 'Parameter'}


def _jira_sheet(ws, q, board, labels, own):
    """Une ligne par ticket, puis les lignes de l'arbre qui le portent."""
    readers = q.readers
    headers = ['Ticket / row', 'Kind'] + [labels[reader] for reader in readers] + ['Comment']
    widths = {'Ticket / row': 70, 'Kind': 11, 'Comment': 50}
    widths.update({labels[reader]: 16 for reader in readers})
    _base(ws, f'Qualification {q.name} · Jira', 'Each ticket and the groups, tests and parameters linked to it',
          headers, widths)
    ws.freeze_panes = 'A7'
    index = {}
    for node in _walk(board.roots):
        for key in own.get(node.key, []):
            index.setdefault(key, []).append(node)
    urls = ticket_urls([q.notes])
    if not index:
        _row(ws, ['No Jira ticket yet: type them on the Qualification page.'])
    for key in sorted(index):
        nodes = index[key]
        failing = sum(1 for node in nodes if any(node.cells[r].verdict in BAD or (not node.leaf and node.cells[r].failed)
                                                 for r in readers))
        r = _row(ws, [key, f'{len(nodes)} row' + ('s' if len(nodes) != 1 else '')]
                 + [None] * len(readers) + [f'{failing} failing' if failing else ''])
        for c in range(1, len(headers) + 1):
            ws.cell(r, c).fill = PatternFill('solid', fgColor=GROUP_FILL)
            ws.cell(r, c).font = Font(name='Aptos', size=11, bold=True, color='002F87')
        if key in urls:
            ws.cell(r, 1).hyperlink = urls[key]
            ws.cell(r, 1).font = Font(name='Aptos', size=11, bold=True, color=BLUE, underline='single')
        for node in nodes:
            r = _row(ws, [node.path, KINDS.get(node.kind, '')] + [None] * len(readers)
                     + [q.note(node.key).get('comment', '')])
            ws.cell(r, 1).alignment = Alignment(horizontal='left', vertical='center', indent=2)
            for c, reader in enumerate(readers, 3):
                cell = node.cells[reader]
                _text(ws.cell(r, c), cell.label(node.leaf))
                _state(ws.cell(r, c), cell.state)
            ws.row_dimensions[r].outlineLevel = 1


def _overview(ws, q, board, labels, runs):
    readers = q.readers
    total = sum(len(items) for items in runs.values())
    _base(ws, f'Qualification {q.name}', f'{q.workspace} · YAML {q.yaml or "none"} · from '
          f'{datetime.fromtimestamp(q.since):%Y-%m-%d %H:%M} · {total} runs · exported '
          f'{datetime.now():%Y-%m-%d %H:%M}', ['Reader', 'Coverage', 'Tests run', 'Failed', 'Skipped', 'Not run', 'Runs'],
          {'Reader': 44, 'Coverage': 12, 'Tests run': 12, 'Failed': 10, 'Skipped': 10, 'Not run': 10, 'Runs': 8})
    ws.freeze_panes = None
    _text(ws['A3'], 'In progress' if q.open else f'Closed {datetime.fromtimestamp(q.closed):%Y-%m-%d}')
    for reader in readers:
        cell = board.totals[reader]
        r = _row(ws, [reader or 'No reader', f'{cell.percent} %', f'{cell.run}/{cell.tests}', cell.failed,
                      cell.skipped, cell.tests - cell.run, len(runs[reader])])
        ws.cell(r, 2).font = Font(name='Aptos', size=12, bold=True, color='002F87')
        if cell.failed:
            ws.cell(r, 4).font = Font(name='Aptos', bold=True, color=COLORS['FAILED'][1])
        for c in range(2, 8):
            ws.cell(r, c).alignment = Alignment(horizontal='center', vertical='center')
    _row(ws, [])
    headers = ['Group', 'Tests'] + [labels[reader] for reader in readers]
    _header(ws, _row(ws, headers), len(headers))
    for node in main_groups(board):
        first = next(iter(node.cells.values()))
        r = _row(ws, [node.path, first.tests if not node.leaf else 1] + [None] * len(readers))
        for c, reader in enumerate(readers, 3):
            cell = node.cells[reader]
            _text(ws.cell(r, c), cell.label(node.leaf))
            _state(ws.cell(r, c), cell.state)
        ws.cell(r, 2).alignment = Alignment(horizontal='center', vertical='center')
    for c in range(3, 3 + len(readers)):
        ws.column_dimensions[letter(c)].width = max(ws.column_dimensions[letter(c)].width or 0, 16)
    failing = [node for node in _walk(board.roots) if node.kind is Kind.TEST
               and any(node.cells[reader].verdict in BAD for reader in readers)]
    if failing:
        _row(ws, [])
        headers = ['Failed tests'] + [labels[reader] for reader in readers] + ['Jira ticket', 'Comment']
        _header(ws, _row(ws, headers), len(headers))
        for node in failing:
            note = q.note(node.key)
            r = _row(ws, [node.path] + [None] * len(readers) + [None, note.get('comment', '')])
            for c, reader in enumerate(readers, 2):
                cell = node.cells[reader]
                _text(ws.cell(r, c), cell.label(True))
                _state(ws.cell(r, c), cell.state)
            if note.get('jira'):
                _jira(ws.cell(r, 2 + len(readers)), note['jira'])


LEVEL_HINTS = {'Groups': 'Main groups', 'Sub-groups': 'Main groups and their sub-groups',
               'Files': 'Folders and test files', 'Tests': 'Every test, parameters grouped on their test',
               'Parameters': 'Every test and every parameter'}


def _level(ws, q, board, labels, level, base, tickets):
    """Une feuille par niveau, sans ligne masquee : on supprime ensuite celles qui ne servent pas."""
    readers = q.readers
    headers = ['Name', 'Tests'] + [labels[reader] for reader in readers] + ['Jira ticket', 'Comment']
    widths = {'Name': 60, 'Tests': 8, 'Jira ticket': 16, 'Comment': 50}
    widths.update({labels[reader]: 16 for reader in readers})
    _base(ws, f'Qualification {q.name} · {level}', f'{LEVEL_HINTS[level]} · Delete the sheets you do not need',
          headers, widths)
    ws.freeze_panes = 'B7'
    ws.sheet_properties.outlinePr.summaryBelow = False
    for node in _walk(board.roots):
        if not _in_level(node, level, base):
            continue
        first = next(iter(node.cells.values()))
        count = '' if node.kind is Kind.CASE else (first.tests if not node.leaf else len(node.cases))
        note = q.note(node.key)
        r = _row(ws, [node.name, count] + [None] * len(readers) + [None, note.get('comment', '')])
        name = ws.cell(r, 1)
        name.alignment = Alignment(horizontal='left', vertical='center', indent=min(node.depth * 2, 15))
        if not node.leaf:
            name.font = Font(name='Aptos', size=11, bold=True, color='002F87')
            for c in (1, 2):
                ws.cell(r, c).fill = PatternFill('solid', fgColor=GROUP_FILL)
        ws.cell(r, 2).alignment = Alignment(horizontal='center', vertical='center')
        for c, reader in enumerate(readers, 3):
            cell = node.cells[reader]
            target = ws.cell(r, c)
            _text(target, cell.label(node.leaf))
            _state(target, cell.state)
            own = node.history.get(reader, {})
            if node.leaf and len(node.cases) == 1 and own:
                outcome = next(iter(own.values()))
                if outcome.tries > 1 or outcome.unstable:
                    # Une note seulement quand elle apprend quelque chose : des
                    # dizaines de milliers de notes alourdissent Excel.
                    steps = ' → '.join(f'{run_date(e)} {s.label} ({run_label(e)})' for e, s in outcome.history)
                    target.comment = Comment(steps[:32000], 'Pytest Runner')
        if note.get('jira'):
            _jira(ws.cell(r, 3 + len(readers)), note['jira'])
        elif tickets[1].get(node.key):
            _inherited(ws.cell(r, 3 + len(readers)), tickets[1][node.key])
        # Plan Excel conserve : + / − replient encore un groupe dans la feuille.
        ws.row_dimensions[r].outlineLevel = min(node.depth, 7)
    ws.sheet_format.outlineLevelRow = min(max((node.depth for node in _walk(board.roots)), default=0), 7)


def _runs(ws, q, runs, labels):
    _base(ws, f'Qualification {q.name} · Runs', 'Runs counted for each reader, newest first',
          ['Reader', 'Run', 'Date', 'Results'], {'Reader': 30, 'Run': 30, 'Date': 18, 'Results': 60})
    ws.freeze_panes = 'A7'
    for reader in q.readers:
        for entry in sorted(runs[reader], key=lambda entry: entry.timestamp, reverse=True):
            _row(ws, [labels[reader], run_label(entry), run_date(entry), entry.summary])


def _comparison(ws, q, board, labels, comparison):
    """Une ligne par test qui a change, pour chaque lecteur commun."""
    readers = comparison.readers
    base = comparison.base.name
    headers = ['Test'] + [labels[reader] for reader in readers] + ['Jira ticket', 'Comment']
    widths = {'Test': 70, 'Jira ticket': 16, 'Comment': 50}
    widths.update({labels[reader]: 30 for reader in readers})
    _base(ws, f'{q.name} compared with {base}', f'Each cell: {base} → {q.name} · Regressions first · '
          'Tests unchanged on every reader are left out', headers, widths)
    ws.freeze_panes = 'B7'
    rank = {name: i for i, name in enumerate(CHANGES)}
    rows = []
    for node in _walk(board.roots):
        if node.kind is not Kind.TEST:
            continue
        changes = [node.changes.get(reader, '') for reader in readers]
        if all(change in ('Same', '') for change in changes):
            continue
        rows.append((min(rank.get(change, len(rank)) for change in changes), node))
    for _, node in sorted(rows, key=lambda item: item[0]):
        note = q.note(node.key)
        r = _row(ws, [node.path] + [None] * len(readers) + [None, note.get('comment', '')])
        for c, reader in enumerate(readers, 2):
            before, after = node.base.get(reader), node.cells[reader].verdict
            change = node.changes.get(reader, '')
            text = (f'{before.label if before else "not run"} → {after.label if after else "not run"}'
                    + (f' · {change}' if change not in ('Same', '') else ''))
            _text(ws.cell(r, c), text)
            _state(ws.cell(r, c), CHANGE_STATES.get(change, 'missing'))
        if note.get('jira'):
            _jira(ws.cell(r, 2 + len(readers)), note['jira'])
    for reader in readers:
        removed = comparison.removed.get(reader, 0)
        if removed:
            _row(ws, [f'{removed} tests verified in {base} on {labels[reader]} are no longer collected'])


def export_xlsx(destination, qualification, board, runs, labels=None, comparison=None):
    """Ecrit le classeur complet puis le remplace d'un coup : un fichier ouvert reste intact.

    Toutes les feuilles de niveau sont ecrites : plutot qu'un choix avant
    l'export, on supprime dans Excel celles qui ne servent pas.
    """
    destination = Path(destination)
    if destination.suffix.lower() != '.xlsx':
        raise ValueError('Save the export as an .xlsx file.')
    labels = labels or {reader: reader or 'No reader' for reader in qualification.readers}
    book = Workbook()
    overview = book.active
    overview.title = 'Overview'
    _overview(overview, qualification, board, labels, runs)
    tickets = _tickets(board, qualification.notes)
    _jira_sheet(book.create_sheet('Jira'), qualification, board, labels, tickets[0])
    groups = main_groups(board)
    base = groups[0].depth if groups else 0
    for level in LEVELS:
        _level(book.create_sheet(level), qualification, board, labels, level, base, tickets)
    if comparison is not None:
        _comparison(book.create_sheet('Comparison', 1), qualification, board, labels, comparison)
    _runs(book.create_sheet('Runs'), qualification, runs, labels)
    temporary = None
    try:
        with NamedTemporaryFile(dir=destination.parent, suffix='.xlsx', delete=False) as stream:
            temporary = Path(stream.name)
        book.save(temporary)
        try:
            os.replace(temporary, destination)
        except PermissionError as exc:
            raise ValueError('Close the workbook in Excel, then export again.') from exc
    finally:
        book.close()
        if temporary:
            temporary.unlink(missing_ok=True)
    return destination


def import_notes(path, qualification):
    """Reprend une fois les tickets et commentaires d'un rapport 1.10.0.

    Les cles de lignes y sont les memes (group:, test:, case:). Une note deja
    saisie dans la page n'est jamais remplacee. Retourne (repris, ignores).
    """
    book = load_workbook(path)
    try:
        if 'Results' not in book.sheetnames:
            raise ValueError('Choose a qualification report from Pytest Runner 1.10.0.')
        ws = book['Results']
        headers = [cell.value for cell in ws[FIRST - 1]]
        if 'Row ID' not in headers or 'Jira ticket' not in headers or 'Comment' not in headers:
            raise ValueError('This workbook has no Row ID column: choose a 1.10.0 qualification report.')
        key_col, jira_col, comment_col = (headers.index(name) for name in ('Row ID', 'Jira ticket', 'Comment'))
        imported = skipped = 0
        for cells in ws.iter_rows(min_row=FIRST):
            key = cells[key_col].value
            jira_cell, comment = cells[jira_col], cells[comment_col].value
            jira = (jira_cell.hyperlink.target if jira_cell.hyperlink and jira_cell.hyperlink.target
                    else jira_cell.value)
            if not isinstance(key, str) or not (jira or comment) or key == 'section:unavailable':
                continue
            if key in qualification.notes:
                skipped += 1
                continue
            qualification.notes[key] = {'jira': str(jira or '').strip(), 'comment': str(comment or '').strip()}
            imported += 1
        return imported, skipped
    finally:
        book.close()
