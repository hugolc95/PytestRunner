"""Arbre sans cas parametres, couleurs et conservation des annotations."""
from copy import copy
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from openpyxl import load_workbook
from openpyxl.comments import Comment
from openpyxl.styles import PatternFill
import pytest

from runner.domain.analysis_workbook import export_analysis_xlsx, META, COLORS
from runner.domain.models import Reader, Status
from runner.domain.tree_results_export import TreeExportRow, TreeResult, TreeSnapshot


@pytest.fixture
def snapshot(tmp_path):
    return TreeSnapshot(str(tmp_path / 'project'), (Reader('A', 0), Reader('B', 1)), (
        TreeExportRow('crypto', 'folder', 0, 'crypto'),
        TreeExportRow('test_hmac', 'test', 1, 'crypto / test_hmac'),
        TreeExportRow('[256]', 'case', 2, 'crypto / test_hmac / [256]', 'test_crypto.py::test_hmac[256]',
                      (TreeResult(Status.PASSED, 'old', duration=0, previous=True), TreeResult(Status.PASSED))),
        TreeExportRow('[512]', 'case', 2, 'crypto / test_hmac / [512]', 'test_crypto.py::test_hmac[512]',
                      (TreeResult(Status.PASSED), TreeResult(Status.ERROR, reason='Native crash'))),
        TreeExportRow('test_pin', 'test', 1, 'crypto / test_pin', 'test_crypto.py::test_pin',
                      (TreeResult(Status.NOT_RUN, reason='Execution stopped'), TreeResult())),
    ), '2026-11-30T12:00:00Z')


def columns(ws):
    return {cell.value: cell.column for cell in ws[6]}


def edit(path, callback):
    book = load_workbook(path)
    ws = book['Groups']
    callback(book, ws, columns(ws))
    book.save(path)
    book.close()


def test_only_summary_and_groups_with_aggregated_parameter_cases(snapshot, tmp_path):
    path = tmp_path / 'groups.xlsx'
    assert export_analysis_xlsx(path, snapshot) == (2, 2)
    book = load_workbook(path, data_only=True)
    assert [sheet.title for sheet in book if sheet.sheet_state == 'visible'] == ['Summary', 'Groups']
    assert book.sheetnames == ['Summary', 'Groups', META]
    ws = book['Groups']; c = columns(ws)
    assert [ws.cell(r, 1).value for r in range(7, ws.max_row + 1)] == ['crypto', 'test_hmac', 'test_pin']
    assert ws['B8'].value == 2
    assert ws['D8'].value == '2 PASSED'
    assert ws['E8'].value == '1 ERROR · 1 PASSED'
    assert ws['D9'].value == 'NOT RUN' and ws['E9'].value == 'No result'
    assert ws['D8'].fill.fgColor.rgb.endswith(COLORS['PASSED'][0])
    assert ws['E8'].fill.fgColor.rgb.endswith(COLORS['ERROR'][0])
    assert ws['D9'].font.color.rgb.endswith(COLORS['NOT RUN'][1])
    assert len({pair for pair in COLORS.values()}) == 6
    assert ws.row_dimensions[7].outlineLevel == 0
    assert ws.row_dimensions[8].outlineLevel == 1
    assert 'Native crash' in ws['E8'].comment.text
    assert 'Previous' not in ws['E9'].value
    assert ws.column_dimensions[ws.cell(6, c['Element ID']).column_letter].hidden
    assert not ws.protection.sheet
    assert book['Summary']['B7'].value == 2
    assert book['Summary']['B8'].value == 3
    assert book['Summary']['B9'].value == 2
    assert all(len(book[name]._images) == 1 for name in ('Summary', 'Groups'))


def test_parameter_cases_without_explicit_parent_are_also_grouped(snapshot, tmp_path):
    snapshot = replace(snapshot, rows=tuple(row for row in snapshot.rows if row.nodeid))
    path = tmp_path / 'groups.xlsx'
    export_analysis_xlsx(path, snapshot)
    book = load_workbook(path, data_only=True)
    assert [row[0] for row in list(book['Groups'].values)[6:]] == ['test_hmac', 'test_pin']


def test_annotations_on_parent_and_test_follow_their_identity_after_reordering(snapshot, tmp_path):
    path = tmp_path / 'groups.xlsx'
    export_analysis_xlsx(path, snapshot)
    url = 'https://jira.example.test/browse/CRYPTO-142?view=full#comment-12'
    def annotate(book, ws, c):
        ws.cell(7, c['Comment'], 'Parent note')
        ws.cell(8, c['Comment'], 'Reproduce with another card.\nSecond attempt.')
        ws.cell(8, c['Comment']).comment = Comment('Native cell note', 'Tester')
        ws.cell(8, c['Jira ticket'], url)
        ws.cell(6, ws.max_column + 1, 'Severity')
        ws.cell(8, ws.max_column, 'Critical').fill = PatternFill('solid', fgColor='FF00FF')
        book.create_sheet('Personal notes')['A1'] = 'Keep this'
        # Les colonnes et les lignes peuvent etre deplacees sans perdre la jointure.
        a, b = c['Jira ticket'], c['Comment']
        for r in range(6, ws.max_row + 1):
            left, right = ws.cell(r, a), ws.cell(r, b)
            saved = left.value, copy(left._style), copy(left.comment)
            left.value, left._style, left.comment = right.value, copy(right._style), copy(right.comment)
            right.value, right._style, right.comment = saved
    edit(path, annotate)
    changed = replace(snapshot, rows=(snapshot.rows[0], snapshot.rows[-1], *snapshot.rows[1:-1]))
    export_analysis_xlsx(path, changed)
    book = load_workbook(path); ws = book['Groups']; c = columns(ws)
    assert ws.cell(7, c['Comment']).value == 'Parent note'
    assert ws.cell(9, c['Comment']).value.startswith('Reproduce')
    assert ws.cell(9, c['Comment']).comment.text == 'Native cell note'
    assert ws.cell(9, c['Jira ticket']).value == 'CRYPTO-142'
    assert ws.cell(9, c['Jira ticket']).hyperlink.target == url
    assert ws.cell(9, c['Severity']).value == 'Critical'
    assert ws.cell(9, c['Severity']).fill.fgColor.rgb.endswith('FF00FF')
    assert book['Personal notes']['A1'].value == 'Keep this'
    cached = load_workbook(path, data_only=True)
    assert cached['Summary']['B10'].value == 1
    assert cached['Summary']['B11'].value == 2


def test_removed_annotated_elements_stay_and_return_to_the_tree(snapshot, tmp_path):
    path = tmp_path / 'groups.xlsx'
    export_analysis_xlsx(path, snapshot)
    edit(path, lambda book, ws, c: ws.cell(8, c['Comment'], 'Keep HMAC note'))
    fewer = replace(snapshot, rows=(snapshot.rows[0], snapshot.rows[-1]))
    export_analysis_xlsx(path, fewer)
    export_analysis_xlsx(path, fewer)
    book = load_workbook(path, data_only=True); ws = book['Groups']; c = columns(ws)
    assert ws['A9'].value == 'Not in current collection'
    assert ws.cell(10, c['Comment']).value == 'Keep HMAC note'
    assert ws['D10'].value == 'Not collected'
    assert book['Summary']['B13'].value == 1
    export_analysis_xlsx(path, snapshot)
    book = load_workbook(path, data_only=True); ws = book['Groups']; c = columns(ws)
    assert ws.max_row == 9
    assert ws.cell(8, c['Comment']).value == 'Keep HMAC note'


def test_non_parameterized_test_gaining_cases_keeps_its_notes(snapshot, tmp_path):
    path = tmp_path / 'groups.xlsx'
    plain = replace(snapshot.rows[2], name='test_hmac', depth=1, path='crypto / test_hmac', nodeid='test_crypto.py::test_hmac')
    before = replace(snapshot, rows=(snapshot.rows[0], plain, snapshot.rows[-1]))
    export_analysis_xlsx(path, before)
    edit(path, lambda book, ws, c: ws.cell(8, c['Comment'], 'Existing test note'))
    export_analysis_xlsx(path, snapshot)
    book = load_workbook(path); ws = book['Groups']; c = columns(ws)
    assert ws.cell(8, c['Comment']).value == 'Existing test note'
    assert ws['B8'].value == 2


def test_new_reader_and_status_change_refresh_colors_without_erasing_notes(snapshot, tmp_path):
    path = tmp_path / 'groups.xlsx'
    export_analysis_xlsx(path, snapshot)
    edit(path, lambda book, ws, c: ws.cell(8, c['Comment'], 'Keep note'))
    extra = replace(snapshot, readers=snapshot.readers + (Reader('C', 2),), rows=tuple(
        replace(row, results=row.results + (TreeResult(Status.FAILED),)) if row.nodeid else row for row in snapshot.rows))
    export_analysis_xlsx(path, extra)
    book = load_workbook(path); ws = book['Groups']; c = columns(ws)
    assert ws.cell(8, c['Result: C']).value == '2 FAILED'
    assert ws.cell(8, c['Result: C']).fill.fgColor.rgb.endswith(COLORS['FAILED'][0])
    assert ws.cell(8, c['Comment']).value == 'Keep note'


def select_readers(snapshot, positions):
    return replace(snapshot, readers=tuple(snapshot.readers[i] for i in positions), rows=tuple(
        replace(row, results=tuple(row.results[i] for i in positions)) if row.nodeid else row for row in snapshot.rows))


@pytest.mark.parametrize('positions', [(0,), (1,), (1, 0)])
def test_columns_summary_and_result_notes_match_the_chosen_readers(snapshot, tmp_path, positions):
    path = tmp_path / 'groups.xlsx'
    selected = select_readers(snapshot, positions)
    export_analysis_xlsx(path, selected)
    book = load_workbook(path, data_only=True)
    ws = book['Groups']; c = columns(ws)
    assert [h for h in c if h.startswith('Result: ')] == ['Result: ' + r.name for r in selected.readers]
    assert ('Reader differences' in c) == (len(positions) > 1)
    labels = [book['Summary'].cell(r, 1).value for r in range(7, 14)]
    assert ('Tests with reader differences' in labels) == (len(positions) > 1)
    assert [book['Summary'].cell(17, i + 2).value for i in range(len(positions))] == [r.name for r in selected.readers]
    if positions == (1,):
        assert ws['C8'].value == '1 ERROR · 1 PASSED'
        assert 'Native crash' in ws['C8'].comment.text
        assert book['Summary']['B9'].value == 0  # Tickets, pas une comparaison sans objet.
    assert ws.max_column == len(positions) + (6 if len(positions) > 1 else 5)


def test_changing_reader_selection_adds_and_removes_columns_without_losing_annotations(snapshot, tmp_path):
    path = tmp_path / 'groups.xlsx'
    export_analysis_xlsx(path, snapshot)
    def annotate(book, ws, c):
        ws.cell(8, c['Comment'], 'Keep HMAC note')
        ws.cell(8, c['Jira ticket'], 'https://jira.example.test/browse/APP-12')
        ws.cell(6, ws.max_column + 1, 'Owner')
        ws.cell(8, ws.max_column, 'Alice')
    edit(path, annotate)
    for positions in ((1,), (0,), (1, 0)):
        export_analysis_xlsx(path, select_readers(snapshot, positions))
        book = load_workbook(path, data_only=True); ws = book['Groups']; c = columns(ws)
        assert ws.cell(8, c['Comment']).value == 'Keep HMAC note'
        assert ws.cell(8, c['Jira ticket']).value == 'APP-12'
        assert ws.cell(8, c['Owner']).value == 'Alice'
        assert ('Reader differences' in c) == (len(positions) > 1)
        summary = {row[0]: row[1] for row in list(book['Summary'].values)[6:13]}
        assert summary['Rows with a Jira ticket'] == 1
        assert summary['Rows with a comment'] == 1


@pytest.mark.parametrize('bad', ['duplicate', 'project', 'old_format', 'missing_id'])
def test_invalid_update_does_not_overwrite_original(snapshot, tmp_path, bad):
    path = tmp_path / 'groups.xlsx'
    export_analysis_xlsx(path, snapshot)
    if bad == 'duplicate':
        edit(path, lambda book, ws, c: ws.append([cell.value for cell in ws[8]]))
    elif bad == 'missing_id':
        edit(path, lambda book, ws, c: setattr(ws.cell(8, c['Element ID']), 'value', None))
    elif bad == 'old_format':
        edit(path, lambda book, ws, c: setattr(book[META]['A1'], 'value', 'Pytest Runner analysis 1'))
    else:
        snapshot = replace(snapshot, workspace=str(tmp_path / 'other'))
    before = path.read_bytes()
    with pytest.raises(ValueError):
        export_analysis_xlsx(path, snapshot)
    assert path.read_bytes() == before


def test_atomic_replace_failure_and_source_formula_injection(snapshot, tmp_path):
    path = tmp_path / 'groups.xlsx'
    snapshot = replace(snapshot, rows=(replace(snapshot.rows[2], nodeid='=HYPERLINK("bad")', name='=HYPERLINK("bad")'),))
    export_analysis_xlsx(path, snapshot)
    book = load_workbook(path)
    assert book['Groups']['A7'].data_type == 's'
    before = path.read_bytes()
    from runner.domain import analysis_workbook
    real_replace = analysis_workbook.os.replace
    def fail(source, dest):
        if Path(dest) == path:
            raise PermissionError('File is open')
        return real_replace(source, dest)
    with patch.object(analysis_workbook.os, 'replace', fail), pytest.raises(PermissionError):
        export_analysis_xlsx(path, snapshot)
    assert path.read_bytes() == before
    assert sorted(p.name for p in tmp_path.iterdir()) == ['groups.xlsx']
