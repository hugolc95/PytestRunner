"""Export Excel d'une qualification : un document a partager, jamais relu.

La page Qualification est la source : verdicts, tickets Jira et commentaires
y vivent. Le classeur n'a donc ni colonne cachee, ni feuille de metadonnees,
ni fusion d'annotations : on peut l'exporter autant de fois qu'on veut.
Overview reprend la vue de la page ; Results l'arbre, au niveau de detail
choisi ; Runs la liste des runs pris en compte.
"""
from datetime import datetime
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

from openpyxl import Workbook, load_workbook
from openpyxl.comments import Comment
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter as letter

from runner.domain.models import Kind
from runner.domain.qualification_report import (COLORS, FIRST, GROUP_FILL, LEVELS, _base, _header, _row,
                                                _text, _ticket, run_date, run_label)
from runner.domain.qualification_store import BAD, CHANGE_STATES, CHANGES

# Couleurs Excel des etats de la page (done, failed, partial, skipped, missing).
STATES = {'done': COLORS['PASSED'], 'failed': COLORS['FAILED'], 'partial': COLORS['SKIPPED'],
          'skipped': COLORS['SKIPPED'], 'missing': COLORS['Not run yet'],
          'info': ('DBEAFE', '1D4ED8'), 'same': ('F1F5F9', '64748B')}
DEFAULT_LEVEL = 'Tests'


def _state(cell, state):
    fill, ink = STATES[state]
    cell.fill = PatternFill('solid', fgColor=fill)
    cell.font = Font(name='Aptos', size=11, bold=state != 'missing', color=ink)
    cell.alignment = Alignment(horizontal='center', vertical='center')


def _visible(node, level):
    if level == 'Groups':
        return node.depth == 0
    if level == 'Sub-groups':
        return node.depth <= 1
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


def _results(ws, q, board, labels, level):
    readers = q.readers
    headers = ['Name', 'Tests'] + [labels[reader] for reader in readers] + ['Jira ticket', 'Comment']
    widths = {'Name': 60, 'Tests': 8, 'Jira ticket': 16, 'Comment': 50}
    widths.update({labels[reader]: 16 for reader in readers})
    _base(ws, f'Qualification {q.name} · Results', f'Detail shown: {level} · Use + / − or the outline numbers '
          'on the left to show more or less', headers, widths)
    ws.freeze_panes = 'B7'
    ws.sheet_properties.outlinePr.summaryBelow = False
    previous = None
    for node in _walk(board.roots):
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
        dimension = ws.row_dimensions[r]
        dimension.outlineLevel = min(node.depth, 7)
        dimension.hidden = not _visible(node, level)
        if previous is not None and dimension.hidden and not ws.row_dimensions[previous].hidden:
            ws.row_dimensions[previous].collapsed = True
        previous = r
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


def export_xlsx(destination, qualification, board, runs, labels=None, level=DEFAULT_LEVEL, comparison=None):
    """Ecrit le classeur puis le remplace d'un coup : un fichier ouvert reste intact."""
    destination = Path(destination)
    if destination.suffix.lower() != '.xlsx':
        raise ValueError('Save the export as an .xlsx file.')
    if level not in LEVELS:
        raise ValueError(f'Choose a detail level among: {", ".join(LEVELS)}.')
    labels = labels or {reader: reader or 'No reader' for reader in qualification.readers}
    book = Workbook()
    overview = book.active
    overview.title = 'Overview'
    _overview(overview, qualification, board, labels, runs)
    _results(book.create_sheet('Results'), qualification, board, labels, level)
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
