"""Classeur Excel 2016 : sources archivees, selection VBA et notes stables."""
from collections import Counter
from copy import copy
from dataclasses import replace
from hashlib import sha256
from importlib.resources import files
from io import BytesIO
import base64
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
import warnings
from zipfile import ZipFile, ZIP_DEFLATED
import zlib

from openpyxl import Workbook, load_workbook
from openpyxl.comments import Comment
from openpyxl.formatting.rule import CellIsRule, FormulaRule
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.worksheet.datavalidation import DataValidation
from openpyxl.worksheet.table import Table, TableStyleInfo

from runner.domain import analysis_workbook as excel
from runner.domain.comparison_sources import ComparisonSource, comparison, union_snapshot
from runner.domain.disabled_tests import workspace_key
from runner.domain.models import Status

SCHEMA = 'Pytest Runner comparison 1'
MAX_SOURCES = 32
DATA, KEYS = '_SourceData', '_ComparisonKeys'


def _signature(line):
    if line is None or not line.sources:
        return None
    cases = sorted((row.nodeid, row.results[0].status.name if row.results[0].status else 'No result')
                   for row in line.sources)
    digest = lambda value: sha256(json.dumps(value, ensure_ascii=False).encode()).hexdigest()
    return digest([nodeid for nodeid, _ in cases]), digest(cases)


def _source_views(sources, union):
    views = []
    for source in sources:
        own = {row.nodeid: row.results[0] for row in source.snapshot.rows if row.nodeid}
        rows = tuple(replace(row, results=(own[row.nodeid],)) if row.nodeid else replace(row, results=())
                     for row in union.rows if not row.nodeid or row.nodeid in own)
        snapshot = replace(union, readers=source.snapshot.readers, rows=rows)
        _, _, lines = excel._view(snapshot)
        views.append({line.key: line for line in lines if line.cases})
    return views


def _load(path):
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter('always')
        book = load_workbook(path, keep_vba=True)
    if caught:
        raise ValueError('This comparison contains unsupported Excel features: ' + '; '.join(str(w.message) for w in caught))
    if excel.META not in book or book[excel.META]['A1'].value != SCHEMA:
        raise ValueError('Choose an Excel 2016 comparison (.xlsm) created by Pytest Runner. '
                         'Export to a new file to keep your existing workbook.')
    count = book[excel.META]['C1'].value
    if not isinstance(count, int) or not 1 <= count <= MAX_SOURCES:
        raise ValueError('The comparison source list is invalid.')
    sources = []
    for row in book[DATA].iter_rows(min_row=1, max_row=count, values_only=True):
        packed = ''.join(value or '' for value in row[1:])
        value = json.loads(zlib.decompress(base64.b64decode(packed, validate=True)))
        source = ComparisonSource.from_dict(value)
        if source.id != row[0] or any(s.id == source.id for s in sources):
            raise ValueError('Duplicate or damaged comparison source.')
        sources.append(source)
    states = {}
    for row in book['Summary'].iter_rows(min_row=7, max_row=6 + count, values_only=True):
        key = row[7]
        if key in states or key not in {s.id for s in sources}:
            raise ValueError('The source selection table is invalid.')
        states[key] = (str(row[0] or '').lower() == 'yes', str(row[1] or ''))
    sources = [replace(s, version=states[s.id][1] or s.version) for s in sources]
    ws = book['Groups']; cols = excel._columns(ws)
    saved = {}
    for cells in ws.iter_rows(min_row=7):
        key = cells[cols['Element ID'] - 1].value
        if key == 'section:unavailable':
            continue
        if not key or not isinstance(key, str) or key in saved:
            raise ValueError('Duplicate or missing element identifier in Groups. The comparison was not updated.')
        saved[key] = {name: cells[c - 1] for name, c in cols.items()}
    return book, sources, {key: value[0] for key, value in states.items()}, cols, saved


def _attach_macros(book):
    archive = BytesIO()
    with ZipFile(archive, 'w', ZIP_DEFLATED) as output:
        output.writestr('xl/vbaProject.bin', files('runner.report_assets').joinpath('comparison_vba.bin').read_bytes())
        output.writestr('[Content_Types].xml',
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Override PartName="/xl/vbaProject.bin" ContentType="application/vnd.ms-office.vbaProject"/></Types>')
        output.writestr('_rels/.rels', '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"/>')
    book.vba_archive = ZipFile(archive)
    book.code_name = 'ThisWorkbook'


def _write_sources(book, sources):
    data = book.create_sheet(DATA)
    data.sheet_state = 'veryHidden'
    for source in sources:
        payload = json.dumps(source.to_dict(), ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode()
        packed = base64.b64encode(zlib.compress(payload)).decode()
        excel._row(data, [source.id] + [packed[i:i + 30000] for i in range(0, len(packed), 30000)])


def _differences(view, source_views, selected):
    output, pending, selected_tests, changed = {}, Counter(), 0, 0
    for line in reversed(view):
        if line.key.startswith('test:'):
            pairs = [_signature(source_views[i].get(line.key)) for i in selected]
            if any(pairs):
                selected_tests += 1
            value = comparison(pairs) if len(selected) > 1 else ''
            output[line.key] = value
            if value and value != 'Identical':
                changed += 1
                for depth in range(line.depth):
                    pending[depth] += 1
        else:
            output[line.key] = pending[line.depth] if len(selected) > 1 else ''
            pending[line.depth] = 0
    return output, selected_tests, changed


def _summary(book, sources, states, source_views, selected_tests, changed, groups, cols):
    ws = book.create_sheet('Summary', 0)
    headers = ['Show', 'Version', 'Reader', 'Date', 'Run', 'Tests', 'Executions', 'Source ID']
    excel._base(ws, 'Excel 2016 · Test comparison', headers, 'Set Show to Yes or No · Edit Version labels · Results stay stored in this file')
    ws.unmerge_cells('A3:H3')
    for cell, value in (('A3', 'Show'), ('B3', 'Custom'), ('C3', f'{selected_tests} tests · enable macros for controls'),
                        ('D3', 'Selected results'), ('E3', sum(states.values())),
                        ('F3', 'Different tests' if sum(states.values()) > 1 else ''),
                        ('G3', changed if sum(states.values()) > 1 else '')):
        ws[cell] = value
        ws[cell].font, ws[cell].alignment = excel.FONT, excel.WRAP
    for ref in ('E3', 'G3'):
        ws[ref].alignment = Alignment(horizontal='center', vertical='center')
    for col, width in (('A', 13), ('B', 26), ('C', 30), ('D', 25), ('E', 29), ('F', 20), ('G', 20)):
        ws.column_dimensions[col].width = width
    ws.column_dimensions['H'].hidden = True
    ws.row_dimensions[3].height = 34
    ws['B3'].fill = PatternFill('solid', fgColor='F1F7FD')
    ws.freeze_panes = 'D7'
    for i, source in enumerate(sources):
        own_tests = sum(key.startswith('test:') for key in source_views[i])
        own_cases = sum(value for _, value in source.execution_counts) or sum(bool(row.nodeid) for row in source.snapshot.rows)
        r = excel._row(ws, ['Yes' if states[source.id] else 'No', source.version, source.reader,
                           source.date.replace('T', ' ')[:19], source.run, own_tests, own_cases, source.id])
        ws.row_dimensions[r].height = 34
        for c in (1, 2):
            ws.cell(r, c).fill = PatternFill('solid', fgColor='F1F7FD')
    table = Table(displayName='ComparedRuns', ref=f'A6:H{6 + len(sources)}')
    table.tableStyleInfo = TableStyleInfo(name='TableStyleMedium2', showRowStripes=True)
    ws.add_table(table)
    ws['E6'].comment = Comment('A Tree snapshot can contain the latest results from different runs. '
        'Repeated executions of one case are compared by their worst recorded verdict; execution counters are preserved.', 'Pytest Runner')
    for formula, target in (('"Yes,No"', f'A7:A{6 + len(sources)}'), ('"Custom,All,None"', 'B3')):
        validation = DataValidation(type='list', formula1=formula, allow_blank=False)
        validation.showErrorMessage = True
        validation.error = 'Choose a value from the list.'
        ws.add_data_validation(validation); validation.add(target)
    status_row = len(sources) + 10
    statuses = (Status.PASSED, Status.FAILED, Status.ERROR, Status.SKIPPED, Status.NOT_RUN, None)
    ws.merge_cells(start_row=status_row, start_column=1, end_row=status_row, end_column=7)
    excel._text(ws.cell(status_row, 1), 'Status counts')
    ws.cell(status_row, 1).font = Font(name='Aptos', bold=True, color=excel.BLUE)
    ws.row_dimensions[status_row].hidden = not any(states.values())
    for i, source in enumerate(sources, 1):
        counts = Counter(row.results[0].status for row in source.snapshot.rows if row.nodeid)
        if source.execution_counts:
            counts = Counter({Status[name]: value for name, value in source.execution_counts})
        r = status_row + i * 2 - 1
        ws.merge_cells(start_row=r, start_column=1, end_row=r, end_column=7)
        excel._text(ws.cell(r, 1), f'#{i} · ' + source.version + ' | ' + source.reader)
        ws.cell(r, 1).font = Font(name='Aptos', bold=True, color=excel.BLUE)
        for c, status in enumerate(statuses, 1):
            label = status.label if status else 'No result'
            excel._text(ws.cell(r + 1, c), f'{label}: {counts[status]}')
            fill, ink = excel.COLORS[label]
            ws.cell(r + 1, c).fill = PatternFill('solid', fgColor=fill)
            ws.cell(r + 1, c).font = Font(name='Aptos', size=11, bold=True, color=ink)
            ws.cell(r + 1, c).alignment = excel.WRAP
        ws.cell(r + 1, 7, 'Total: ' + str(sum(counts.values())))
        for number in (r, r + 1):
            ws.row_dimensions[number].height = 30
            ws.row_dimensions[number].hidden = not states[source.id]
    info_row = status_row + len(sources) * 2 + 3
    instructions = [
        'Enable Content in Excel 2016 to apply selection changes automatically.',
        'Add later runs: Pytest Runner → Add runs to Excel comparison…',
        'Edit Jira tickets and comments in Groups. Hidden results stay stored.',
    ]
    for r, text in enumerate(instructions, info_row):
        ws.merge_cells(start_row=r, start_column=1, end_row=r, end_column=7)
        excel._text(ws.cell(r, 1), text); ws.cell(r, 1).alignment = excel.WRAP
        ws.row_dimensions[r].height = 25
    ws.cell(info_row + 7, 1, 'Open Groups').hyperlink = "#'Groups'!A6"
    ws.cell(info_row + 7, 1).style = 'Hyperlink'
    return status_row


def export_comparison_xlsm(destination, incoming):
    """Ajoute des sources sans remplacer les runs anterieurs ni les annotations."""
    destination = Path(destination)
    if destination.suffix.lower() != '.xlsm':
        raise ValueError('Excel 2016 comparisons must be saved as .xlsm files.')
    original = sha256(destination.read_bytes()).digest() if destination.exists() else None
    incoming = tuple(incoming)
    if not incoming:
        raise ValueError('Select at least one run or reader to export.')
    workspace = incoming[0].snapshot.workspace
    if destination.exists():
        book, sources, states, old_cols, saved = _load(destination)
        if book[excel.META]['B1'].value != workspace_key(workspace):
            raise ValueError('This comparison belongs to another project.')
    else:
        book = Workbook(); book.remove(book.active)
        _attach_macros(book)
        sources, states, old_cols, saved = [], {}, {}, {}
    known = {s.id for s in sources}
    for source in incoming:
        if source.id not in known:
            sources.append(source); states[source.id] = True; known.add(source.id)
    if len(sources) > MAX_SOURCES:
        raise ValueError(f'This comparison supports up to {MAX_SOURCES} stored results. Export another workbook to keep existing results.')
    union = union_snapshot(sources)
    _, readers, view = excel._view(union)
    if any(line.depth > 255 for line in view):
        raise ValueError('The test tree exceeds the comparison depth limit.')
    source_views = _source_views(sources, union)
    selected = [i for i, source in enumerate(sources) if states[source.id]]
    differences, selected_tests, changed = _differences(view, source_views, selected)
    for name in ('Summary', 'Groups', excel.META, DATA, KEYS):
        if name in book:
            book.remove(book[name])
    groups = book.create_sheet('Groups', 0)
    # Les notes detaillees sont ajoutees une seule fois depuis la vraie source,
    # sans creer une premiere copie pour tous les cas absents de l'union.
    cols, _ = excel._groups(groups, union, readers, [replace(line, sources=()) for line in view], saved, old_cols, compare=True)
    groups.column_dimensions['C'].hidden = len(selected) < 2
    keys = book.create_sheet(KEYS); keys.sheet_state = 'veryHidden'
    for i, source in enumerate(sources):
        c = cols['Result: ' + source.id]
        groups.column_dimensions[excel.letter(c)].hidden = not states[source.id]
        groups.column_dimensions[excel.letter(c)].width = 28
        excel._text(groups.cell(6, c), f'Result: #{i + 1} | ' + source.version + ' | ' + source.reader + '\n' + source.date.replace('T', ' ')[:19])
        groups.cell(6, c).comment = Comment('NOT RUN: requested but not executed.\n'
            'No result: no recorded verdict.\nNot in run: absent from this source.', 'Pytest Runner')
    groups.row_dimensions[6].height = 60
    excel._text(groups.cell(6, 3), 'Comparison')
    groups.cell(6, 3).comment = Comment('Different: same cases, different verdicts.\n'
        'Cases changed: parameter cases differ.\nNot in all runs: the test is absent from a source.', 'Pytest Runner')
    by_key = {line.key: line for line in view}
    for r in range(7, groups.max_row + 1):
        key = groups.cell(r, cols['Element ID']).value
        line = by_key.get(key)
        values = [key, line.depth if line else 0, 'T' if str(key).startswith('test:') else 'G']
        for i, source_view in enumerate(source_views):
            own = source_view.get(key)
            values.extend(_signature(own) or ('', ''))
            c = cols['Result: ' + sources[i].id]
            cell = groups.cell(r, c)
            cell.comment = None
            if own:
                excel._status(cell, own.statuses[0])
                # Eviter des dizaines de milliers d'objets VML pour repeter
                # "PASSED" sur les cas simples (Excel 2016 en souffre).
                interesting = len(own.sources) > 1 or any(case.results[0].status is not Status.PASSED for case in own.sources)
                if own.sources and interesting:
                    cell.comment = Comment((cell.comment.text + '\n\n' if cell.comment else '') +
                        '\n'.join(case.nodeid + ': ' + (case.results[0].status.label if case.results[0].status else 'No result') +
                                  ('\n' + case.results[0].reason if case.results[0].reason else '')
                                  for case in own.sources[:30]), 'Pytest Runner')
            else:
                excel._text(cell, 'Not in run')
                cell.fill = PatternFill('solid', fgColor='E2E8F0')
                cell.comment = None
        for c, value in enumerate(values, 1):
            cell = keys.cell(r, c)
            excel._text(cell, value) if isinstance(value, str) else setattr(cell, 'value', value)
        groups.cell(r, 3).value = differences.get(key, '')
        groups.cell(r, 3).fill = PatternFill(fill_type=None)
        groups.cell(r, 3).font = excel.FONT
        groups.cell(r, 3).alignment = Alignment(horizontal='center', vertical='center', wrap_text=True)
    for value in ('Different', 'Cases changed', 'Not in all runs'):
        groups.conditional_formatting.add(f'C7:C{groups.max_row}', CellIsRule(operator='equal', formula=['"' + value + '"'],
            fill=PatternFill('solid', fgColor='FFEDD5'), font=Font(color='9A3412', bold=True)))
    groups.conditional_formatting.add(f'C7:C{groups.max_row}', FormulaRule(formula=['AND(ISNUMBER(C7),C7>0)'],
        fill=PatternFill('solid', fgColor='FFEDD5')))
    status_row = _summary(book, sources, states, source_views, selected_tests, changed, groups, cols)
    _write_sources(book, sources)
    meta = book.create_sheet(excel.META); meta.sheet_state = 'veryHidden'
    meta.append([SCHEMA, workspace_key(workspace), len(sources), groups.max_row, 7, status_row])
    excel._text(groups['A3'], f'{len(sources)} stored results · Change the selection in Summary')
    for name, code in (('Summary', 'SummarySheet'), ('Groups', 'GroupsSheet'), (excel.META, 'MetaSheet'),
                       (DATA, 'SourceDataSheet'), (KEYS, 'KeysSheet')):
        book[name].sheet_properties.codeName = code
    book.active = 0
    temporary = None
    try:
        with NamedTemporaryFile(dir=destination.parent, suffix='.xlsm', delete=False) as stream:
            temporary = Path(stream.name)
        book.save(temporary)
        if original is None:
            if destination.exists():
                raise FileExistsError('A workbook was created at this path during export. Choose another file.')
        elif not destination.exists() or sha256(destination.read_bytes()).digest() != original:
            raise RuntimeError('The workbook changed during export. Save and close Excel, then add the run again.')
        os.replace(temporary, destination)
    finally:
        book.close()
        if temporary:
            temporary.unlink(missing_ok=True)
    return sum(line.key.startswith('test:') for line in view), changed
