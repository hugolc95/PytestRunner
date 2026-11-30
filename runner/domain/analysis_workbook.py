"""Rapport Excel centre sur l'arbre, sans lignes de cas parametres."""
from collections import Counter
from copy import copy
from dataclasses import dataclass
from html import escape
from importlib.resources import files
from io import BytesIO
import json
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

from runner.domain.disabled_tests import workspace_key, parameter_base
from runner.domain.models import Status
from runner.domain.report_timing import valid_duration
from runner.domain.tree_results_export import has_difference, _group_summaries
from runner.domain.xlsx_brand import BLUE, RED

META = '_PytestRunner'
HEADER, FIRST = 6, 7
SCHEMA = 'Pytest Runner groups 2'
CORE = ('Group / test', 'Cases', 'Reader differences', 'Jira ticket', 'Comment', 'Element ID')
REQUIRED = tuple(name for name in CORE if name != 'Reader differences')
COLORS = {'PASSED': ('DCFCE7', '166534'), 'FAILED': ('FEE2E2', 'B91C1C'),
          'ERROR': ('EDE9FE', '6D28D9'), 'SKIPPED': ('FEF3C7', '92400E'),
          'NOT RUN': ('DBEAFE', '1D4ED8'), 'No result': ('E2E8F0', '475569')}
FONT = Font(name='Aptos', size=11, color='182333')
WRAP = Alignment(vertical='center', wrap_text=True)

def _text(cell, value):
    # Les noms de tests et commentaires ne sont jamais des formules executees.
    value = str(value)
    if len(value) > 32767:
        raise ValueError('A cell exceeds the Excel text limit (32767 characters).')
    cell.value = value
    cell.data_type = 's'


def _base(ws, title, headers, subtitle):
    ws.sheet_view.showGridLines = False
    ws.sheet_view.zoomScale = 85
    ws.sheet_properties.tabColor = BLUE
    ws.freeze_panes = 'C7'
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
    widths = {'Group / test': 55, 'Cases': 10, 'Reader differences': 21,
              'Comment': 48, 'Jira ticket': 22, 'Element ID': 65}
    for i, header in enumerate(headers, 1):
        cell = ws.cell(HEADER, i)
        _text(cell, header)
        cell.font = Font(name='Aptos', size=11, bold=True, color='FFFFFF')
        cell.fill = PatternFill('solid', fgColor=BLUE)
        cell.alignment = WRAP
        ws.column_dimensions[letter(i)].width = widths.get(header, 24)
    ws.sheet_properties.pageSetUpPr.fitToPage = True
    ws.page_setup.orientation = 'landscape'
    ws.page_setup.paperSize = ws.PAPERSIZE_A3
    ws.page_setup.fitToWidth, ws.page_setup.fitToHeight = 1, 0
    ws.print_title_rows = '1:6'
    ws.oddFooter.center.text = 'IN Groupe · Pytest Runner'
    ws.oddFooter.right.text = '&P / &N'


def _row(ws, values):
    # max_row parcourt toutes les cellules ; le recalculer a chaque ajout
    # rendait un export de 30000 tests quadratique.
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


def _cache_formulas(path, caches):
    # Fournir aussi un affichage initial aux visionneuses sans moteur de calcul.
    # Les formules restent actives ; Excel recalcule apres les editions.
    temporary = path.with_suffix('.cached.xlsx')
    pattern = re.compile(rb'<c\b([^>]*\br="([^"]+)"[^>]*)>(.*?)</c>', re.S)
    try:
        with ZipFile(path) as src, ZipFile(temporary, 'w', ZIP_DEFLATED) as dst:
            for info in src.infolist():
                data = src.read(info.filename)
                values = caches.get(info.filename)
                if values:
                    def replace(match):
                        value = values.get(match[2].decode())
                        if value is None or b'<f' not in match[3]:
                            return match[0]
                        attrs = re.sub(rb'\s+t="[^"]*"', b'', match[1])
                        content = re.sub(rb'<v(?:\s[^>]*)?>.*?</v>|<v\s*/>', b'', match[3], flags=re.S)
                        numeric = type(value) in (int, float)
                        return b'<c' + attrs + (b'' if numeric else b' t="str"') + b'>' + content + \
                            ('<v>' + escape(str(value)) + '</v></c>').encode('utf-8')
                    data = pattern.sub(replace, data)
                dst.writestr(copy(info), data)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)



@dataclass
class TreeLine:
    key: str
    name: str
    depth: int
    cases: int
    differences: int
    statuses: tuple
    note: str = ''
    sources: tuple = ()


def _view(snapshot):
    tests = [row for row in snapshot.rows if row.nodeid]
    readers = [reader.name or 'No reader' for reader in snapshot.readers]
    if not tests or not readers:
        raise ValueError('Collect tests before exporting results.')
    if len(set(readers)) != len(readers) or len({row.nodeid for row in tests}) != len(tests):
        raise ValueError('Test identifiers and reader names must be unique.')
    if any(len(row.results) != len(readers) for row in tests):
        raise ValueError('Reader columns do not match the results.')
    if any(result.status is not None and not result.status.is_final for row in tests for result in row.results):
        raise ValueError('Wait for execution to finish before exporting results.')
    families, parents, stack = {}, {}, []
    for i, row in enumerate(snapshot.rows):
        while stack and snapshot.rows[stack[-1]].depth >= row.depth:
            stack.pop()
        parents[i] = tuple(stack)
        if row.nodeid:
            families.setdefault(parameter_base(row.nodeid), []).append(row)
        else:
            stack.append(i)
    # Reutiliser le parent fonction quand le tree en possede deja un. A
    # defaut, synthetiser cette ligne depuis le premier cas seulement.
    functions = {}
    for i, row in enumerate(snapshot.rows):
        if not row.nodeid or parameter_base(row.nodeid) == row.nodeid:
            continue
        base = parameter_base(row.nodeid)
        for ancestor in reversed(parents[i]):
            parent = snapshot.rows[ancestor]
            if parent.name == base.rsplit('::', 1)[-1] and parent.kind not in ('folder', 'module', 'class'):
                functions[ancestor] = base
                break
    summaries = _group_summaries(snapshot.rows, len(readers))
    emitted, view = set(), []
    for i, row in enumerate(snapshot.rows):
        base = functions.get(i) or (parameter_base(row.nodeid) if row.nodeid else '')
        if base:
            if base in emitted:
                continue
            emitted.add(base)
            cases = families[base]
            counts = tuple(Counter(case.results[c].status for case in cases) for c in range(len(readers)))
            view.append(TreeLine('test:' + base, base.rsplit('::', 1)[-1], row.depth, len(cases),
                sum(has_difference(case) for case in cases), counts, row.note, tuple(cases)))
        else:
            total, differences, counts, errors = summaries[i]
            note = row.note or (f'{errors} collection errors' if errors else '')
            key = 'group:' + json.dumps([row.kind, row.path], ensure_ascii=False)
            view.append(TreeLine(key, row.name, row.depth, total, differences, tuple(counts), note))
    if len({row.key for row in view}) != len(view):
        raise ValueError('Duplicate elements in the collected tree.')
    return tests, readers, view


def _columns(ws):
    labels = [cell.value for cell in ws[HEADER]]
    if any(not isinstance(v, str) or not v.strip() for v in labels) or len(set(labels)) != len(labels):
        raise ValueError('Groups needs unique, non-empty column headers on row 6.')
    cols = {value: i for i, value in enumerate(labels, 1)}
    if not set(REQUIRED).issubset(cols):
        raise ValueError('Keep the original Groups headers and hidden Element ID column to update the workbook.')
    return cols


def _load(destination, snapshot):
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter('always')
        book = load_workbook(destination)
    if caught:
        raise ValueError('Unsupported Excel features: save a simpler copy before updating. ' +
                         '; '.join(str(w.message) for w in caught))
    if META not in book or book[META]['A1'].value != SCHEMA:
        raise ValueError('Export to a new file for the simplified Summary / Groups format. '
                         'Your existing workbook and annotations have not been changed.')
    if book[META]['B1'].value != workspace_key(snapshot.workspace):
        raise ValueError('This workbook belongs to another project. Export a new workbook instead.')
    ws = book['Groups']; cols = _columns(ws)
    saved = {}
    for cells in ws.iter_rows(min_row=FIRST):
        key = cells[cols['Element ID'] - 1].value
        if not key:
            if any(cell.value is not None for cell in cells):
                raise ValueError(f'Groups row {cells[0].row} has no Element ID.')
            continue
        if key in saved or not isinstance(key, str):
            raise ValueError('Duplicate or invalid Element ID. The workbook has not been updated.')
        saved[key] = {name: cells[c - 1] for name, c in cols.items()}
    return book, ws, cols, saved


def _status(cell, counts):
    order = (Status.ERROR, Status.FAILED, Status.NOT_RUN, None, Status.SKIPPED, Status.PASSED)
    total = sum(counts.values())
    values = [status for status in order if counts.get(status)]
    labels = [f'{counts[status]} {status.label if status else "No result"}' for status in values]
    compact = f'{labels[0]} / {total} cases' if len(values) > 2 else ' · '.join(labels)
    _text(cell, compact if total > 1 else
          values[0].label if values and values[0] else 'No result' if values else '—')
    if total > 1:
        cell.comment = Comment('\n'.join(labels) + f'\nTotal: {total} cases', 'Pytest Runner')
    leading = values[0].label if values and values[0] else 'No result'
    fill, ink = COLORS[leading]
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


def _has_notes(saved, custom):
    return any(saved[name].value is not None or saved[name].comment is not None
               for name in ('Jira ticket', 'Comment', *custom))


def _groups(ws, snapshot, readers, view, saved, old_cols, compare=None):
    custom = [name for name in old_cols if name not in CORE and name != 'Comparison' and not name.startswith('Result: ')]
    compare = len(readers) > 1 if compare is None else compare
    headers = list(CORE[:2]) + (['Reader differences'] if compare else [])
    headers += ['Result: ' + name for name in readers] + ['Jira ticket', 'Comment'] + custom + ['Element ID']
    _base(ws, 'Test results · Groups', headers, 'Use + / − to expand groups · Add tickets and comments on the same row')
    cols = _columns(ws)
    ws.column_dimensions['A'].width = 55
    ws.column_dimensions['B'].width = 10
    ws.column_dimensions[letter(cols['Comment'])].width = 48
    ws.column_dimensions[letter(cols['Element ID'])].hidden = True
    ws.freeze_panes = 'B7'
    ws.sheet_properties.outlinePr.summaryBelow = False
    seen, retained = set(), 0
    for line in view:
        seen.add(line.key)
        r = _row(ws, [None] * len(headers))
        _text(ws.cell(r, 1), line.name)
        ws.cell(r, 2, line.cases)
        if 'Reader differences' in cols:
            ws.cell(r, cols['Reader differences'], line.differences)
        _text(ws.cell(r, cols['Element ID']), line.key)
        ws.row_dimensions[r].outlineLevel = min(line.depth, 7)
        ws.row_dimensions[r].height = 34
        ws.cell(r, 1).alignment = Alignment(horizontal='left', indent=min(line.depth, 15), vertical='center', wrap_text=True)
        if line.key.startswith('group:'):
            for name in ('Group / test', 'Cases', 'Reader differences'):
                if name not in cols:
                    continue
                c = cols[name]
                ws.cell(r, c).font = Font(name='Aptos', size=11, bold=True, color=BLUE)
                ws.cell(r, c).fill = PatternFill('solid', fgColor='EAF0FA')
        if line.differences and 'Reader differences' in cols:
            c = cols['Reader differences']
            ws.cell(r, c).fill = PatternFill('solid', fgColor='FFEDD5')
            ws.cell(r, c).font = Font(name='Aptos', size=11, bold=True, color='9A3412')
        if line.note:
            ws.cell(r, 1).comment = Comment(line.note, 'Pytest Runner')
        for index, counts in enumerate(line.statuses):
            c = cols['Result: ' + readers[index]]
            cell = ws.cell(r, c)
            _status(cell, counts)
            notes = []
            for case in line.sources[:50]:
                result = case.results[index]
                notes.append(f'{case.nodeid}\n{result.status.label if result.status else "No result"}' +
                    (f' · {result.duration:g}s' if valid_duration(result.duration) else '') +
                    (f'\nRun: {result.run_id} · {result.at}' if result.run_id else '') +
                    (f'\n{result.reason}' if result.reason else ''))
            if len(line.sources) > 50:
                notes.append('More cases are included in the counts.')
            if notes:
                counts_note = cell.comment.text + '\n\n' if cell.comment else ''
                cell.comment = Comment((counts_note + '\n\n'.join(notes))[:32000], 'Pytest Runner')
        for name in ('Jira ticket', 'Comment', *custom):
            target = ws.cell(r, cols[name])
            target.fill = PatternFill('solid', fgColor='F1F7FD')
            if line.key in saved:
                _restore(target, saved[line.key][name])
                ws.row_dimensions[r].height = max(ws.row_dimensions[r].height,
                    saved[line.key][name].parent.row_dimensions[saved[line.key][name].row].height or 34)
        comment = ws.cell(r, cols['Comment']).value
        if comment:
            lines = sum(max(1, (len(part) + 44) // 45) for part in str(comment).split('\n'))
            ws.row_dimensions[r].height = max(ws.row_dimensions[r].height, min(409, lines * 15 + 8))
        _ticket(ws.cell(r, cols['Jira ticket']))
    missing = [(key, row) for key, row in saved.items() if key not in seen and _has_notes(row, custom)]
    if missing:
        r = _row(ws, ['Not in current collection'] + [None] * (len(headers) - 1))
        ws.cell(r, 1).font = Font(name='Aptos', size=11, bold=True, color='475569')
        # Sans identite, cette ligne de section sera ignoree a la prochaine lecture.
        _text(ws.cell(r, cols['Element ID']), 'section:unavailable')
        for key, old in missing:
            retained += 1
            r = _row(ws, [None] * len(headers))
            _text(ws.cell(r, 1), old['Group / test'].value or key)
            _text(ws.cell(r, cols['Element ID']), key)
            ws.row_dimensions[r].outlineLevel = 1
            ws.row_dimensions[r].height = old['Comment'].parent.row_dimensions[old['Comment'].row].height or 34
            for reader in readers:
                c = cols['Result: ' + reader]
                _text(ws.cell(r, c), 'Not collected')
                ws.cell(r, c).fill = PatternFill('solid', fgColor='E2E8F0')
            for name in ('Jira ticket', 'Comment', *custom):
                _restore(ws.cell(r, cols[name]), old[name])
            _ticket(ws.cell(r, cols['Jira ticket']))
    ws.sheet_format.outlineLevelRow = min(max(line.depth for line in view), 7)
    reader_label = 'reader' if len(readers) == 1 else 'readers'
    _text(ws['A3'], f'{sum(line.key.startswith("test:") for line in view)} tests · {len(readers)} {reader_label} · {snapshot.at}')
    return cols, retained


def _summary(ws, snapshot, tests, readers, view, groups, cols, retained):
    _base(ws, 'Test results · Summary', ['Overview', 'Count'] + [''] * max(1, len(readers) - 1),
          f'IN Groupe · {snapshot.at}')
    ws.freeze_panes = None
    for col, width in (('A', 30), ('B', 25), ('C', 70)):
        ws.column_dimensions[col].width = width
    end = groups.max_row
    span = lambda name: f"'Groups'!{letter(cols[name])}7:{letter(cols[name])}{end}"
    tickets = sum(bool(groups.cell(r, cols['Jira ticket']).value) for r in range(7, end + 1))
    comments = sum(bool(groups.cell(r, cols['Comment']).value) for r in range(7, end + 1))
    metrics = [('Tests', sum(line.key.startswith('test:') for line in view), 'Parameterized cases are grouped on one test row.'),
               ('Collected cases', len(tests), 'Every case contributes to the reader results.')]
    if len(readers) > 1:
        metrics.append(('Tests with reader differences', sum(line.differences > 0 for line in view if line.key.startswith('test:')), ''))
    metrics += [('Rows with a Jira ticket', None, ''), ('Rows with a comment', None, ''),
                ('Collection errors', sum(bool(row.note) for row in snapshot.rows), ''),
                ('Unavailable notes', retained, '')]
    caches = {}
    for values in metrics:
        r = _row(ws, values)
        ws.row_dimensions[r].height = 28
        if values[0] in ('Rows with a Jira ticket', 'Rows with a comment'):
            name, count = ('Jira ticket', tickets) if values[0] == 'Rows with a Jira ticket' else ('Comment', comments)
            ws.cell(r, 2, f'=COUNTIF({span(name)},"?*")')
            caches[f'B{r}'] = count
    ws['A15'] = 'Open Groups'; ws['A15'].hyperlink = "#'Groups'!A6"; ws['A15'].style = 'Hyperlink'
    r = 17
    for c, value in enumerate(['Status'] + readers, 1):
        _text(ws.cell(r, c), value)
        ws.cell(r, c).font = Font(name='Aptos', bold=True, color=BLUE)
        ws.column_dimensions[letter(c)].width = max(ws.column_dimensions[letter(c)].width or 0, 24)
    for status in (Status.PASSED, Status.FAILED, Status.ERROR, Status.SKIPPED, Status.NOT_RUN, None):
        r += 1
        _status(ws.cell(r, 1), Counter({status: 1}))
        for c in range(len(readers)):
            ws.cell(r, c + 2, sum(case.results[c].status == status for case in tests))
    for r, text in enumerate(('Ctrl+F: find a test. Use + / − to expand or collapse groups.',
        'Blue columns: Jira ticket and comment, on a test or a group.',
        'Save and close this file before using Update Excel analysis… in Pytest Runner.'), 25):
        ws.merge_cells(start_row=r, start_column=1, end_row=r, end_column=max(3, len(readers) + 1))
        _text(ws.cell(r, 1), text); ws.cell(r, 1).alignment = WRAP
    return caches


def export_analysis_xlsx(destination, snapshot, entries=()):
    """Exporte deux feuilles utiles ; conserve les notes par identite de l'element."""
    destination = Path(destination)
    tests, readers, view = _view(snapshot)
    if destination.exists():
        book, old_ws, old_cols, saved = _load(destination, snapshot)
        saved.pop('section:unavailable', None)
        index = book.index(old_ws)
        book.remove(old_ws)
        ws = book.create_sheet('Groups', index)
        book.remove(book['Summary'])
        summary = book.create_sheet('Summary', 0)
    else:
        book = Workbook(); summary = book.active; summary.title = 'Summary'
        ws = book.create_sheet('Groups'); old_cols, saved = {}, {}
    cols, retained = _groups(ws, snapshot, readers, view, saved, old_cols)
    if ws.max_row > 1048576 or ws.max_column > 16384:
        raise ValueError('This tree exceeds the Excel worksheet size limit.')
    caches = _summary(summary, snapshot, tests, readers, view, ws, cols, retained)
    if META in book:
        book.remove(book[META])
    meta = book.create_sheet(META); meta.sheet_state = 'veryHidden'
    _text(meta['A1'], SCHEMA); _text(meta['B1'], workspace_key(snapshot.workspace))
    book.calculation.fullCalcOnLoad = True
    book.active = 0
    temporary = None
    try:
        with NamedTemporaryFile(dir=destination.parent, suffix='.xlsx', delete=False) as stream:
            temporary = Path(stream.name)
        book.save(temporary)
        _cache_formulas(temporary, {f'xl/worksheets/sheet{book.index(summary) + 1}.xml': caches})
        os.replace(temporary, destination)
    finally:
        book.close()
        if temporary:
            temporary.unlink(missing_ok=True)
    return (sum(line.key.startswith('test:') for line in view),
            sum(line.differences > 0 for line in view if line.key.startswith('test:')))
