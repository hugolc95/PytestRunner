"""Comparaison de runs immuables et conservation du classeur Excel 2016."""
from dataclasses import replace
from io import BytesIO
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

from openpyxl import load_workbook
from openpyxl.comments import Comment
import pytest

from runner.domain.comparison_sources import ComparisonSource, historical_source, tree_sources
from runner.domain.excel_comparison import export_comparison_xlsm, _load, DATA, KEYS
from runner.domain.history import RunEntry
from runner.domain.models import Status
from runner.tests.test_analysis_workbook import snapshot


@pytest.fixture
def entries(tmp_path):
    nodes = ('crypto/test_hmac.py::test_hmac[256]', 'crypto/test_hmac.py::test_hmac[512]',
             'crypto/test_pin.py::test_pin')
    first = RunEntry('run-1', 1700000000, str(tmp_path / 'project'), reader='Reader A', run_name='Version 1',
        nodeids=nodes, test_statuses=dict(zip(nodes, ('PASSED', 'FAILED', 'NOT_RUN'))))
    second = replace(first, id='run-2', timestamp=1700001000, run_name='Version 2',
        test_statuses=dict(zip(nodes, ('FAILED', 'PASSED', 'PASSED'))))
    return first, second


def element(book, key):
    ws = book['Groups']
    cols = {cell.value: cell.column for cell in ws[6]}
    row = next(r for r in range(7, ws.max_row + 1) if ws.cell(r, cols['Element ID']).value == key)
    return ws, row, cols


def test_one_source_then_add_another_version_of_same_reader(entries, tmp_path):
    path = tmp_path / 'comparison.xlsm'
    a, b = map(historical_source, entries)
    assert a.id != b.id and a.reader == b.reader
    export_comparison_xlsm(path, [a])
    book = load_workbook(path, keep_vba=True)
    assert [ws.title for ws in book if ws.sheet_state == 'visible'] == ['Summary', 'Groups']
    assert book['Groups'].column_dimensions['C'].hidden
    assert book['Summary']['E3'].value == 1
    ws, row, cols = element(book, 'test:crypto/test_hmac.py::test_hmac')
    ws.cell(row, cols['Comment'], 'Compare both versions')
    ws.cell(row, cols['Comment']).comment = Comment('Native cell note', 'Tester')
    ws.cell(row, cols['Jira ticket'], 'https://jira.example.test/browse/APP-12?view=full#comment-9')
    book.save(path); book.close()
    assert export_comparison_xlsm(path, [b]) == (2, 2)
    book = load_workbook(path, keep_vba=True)
    assert book['Summary']['E3'].value == 2
    assert book['Summary']['G3'].value == 2
    assert not book['Groups'].column_dimensions['C'].hidden
    ws, row, cols = element(book, 'test:crypto/test_hmac.py::test_hmac')
    assert ws.cell(row, 3).value == 'Different'  # Memes totaux, cas inverses.
    assert ws.cell(row, cols['Comment']).value == 'Compare both versions'
    assert ws.cell(row, cols['Comment']).comment.text == 'Native cell note'
    assert ws.cell(row, cols['Jira ticket']).value == 'APP-12'
    assert ws.cell(row, cols['Jira ticket']).hyperlink.target.endswith('APP-12?view=full#comment-9')
    pin_ws, pin_row, _ = element(book, 'test:crypto/test_pin.py::test_pin')
    assert pin_ws.cell(pin_row, 5).comment is None  # Cas simple PASSED : pas d'objet VML inutile.
    assert all('[' not in str(ws.cell(r, 1).value) for r in range(7, ws.max_row + 1))
    with ZipFile(path) as archive:
        assert archive.read('xl/vbaProject.bin')[:8] == bytes.fromhex('d0cf11e0a1b11ae1')
        assert b'macroEnabled' in archive.read('[Content_Types].xml')
        assert 'xl/vbaProject.bin' in archive.namelist()
    assert book['Summary'].sheet_properties.codeName == 'SummarySheet'
    assert book.code_name == 'ThisWorkbook'


def test_changed_parameters_and_absent_test_are_distinct_from_not_run(entries, tmp_path):
    path = tmp_path / 'comparison.xlsm'
    first, second = entries
    new = 'crypto/test_hmac.py::test_hmac[1024]'
    second = replace(second, nodeids=(first.nodeids[0], new),
        test_statuses={first.nodeids[0]: 'PASSED', new: 'NOT_RUN'})
    export_comparison_xlsm(path, [historical_source(first), historical_source(second)])
    book = load_workbook(path, keep_vba=True)
    ws, row, cols = element(book, 'test:crypto/test_hmac.py::test_hmac')
    assert ws.cell(row, 3).value == 'Cases changed'
    ws, row, cols = element(book, 'test:crypto/test_pin.py::test_pin')
    assert ws.cell(row, 3).value == 'Not in all runs'
    assert ws.cell(row, 4).value == 'NOT RUN'
    assert ws.cell(row, 5).value == 'Not in run'


def test_duplicate_import_keeps_renamed_version_and_selection(entries, tmp_path):
    path = tmp_path / 'comparison.xlsm'
    sources = [historical_source(e) for e in entries]
    export_comparison_xlsm(path, sources)
    book = load_workbook(path, keep_vba=True)
    book['Summary']['A7'] = 'No'
    book['Summary']['B8'] = 'Approved version'
    book.save(path); book.close()
    export_comparison_xlsm(path, sources)
    book, stored, states, _, _ = _load(path)
    assert len(stored) == 2 and not states[sources[0].id]
    assert stored[1].version == 'Approved version'
    assert book['Groups'].column_dimensions['C'].hidden
    assert book['Groups'].column_dimensions['D'].hidden
    assert not book['Groups'].column_dimensions['E'].hidden
    assert book['Summary']['E3'].value == 1
    assert book['Summary']['G3'].value is None
    assert DATA in book and KEYS in book
    assert book[DATA].sheet_state == book[KEYS].sheet_state == 'veryHidden'


def test_source_selection_table_can_be_sorted_without_mixing_versions(entries, tmp_path):
    path = tmp_path / 'comparison.xlsm'
    sources = [historical_source(e) for e in entries]
    export_comparison_xlsm(path, sources)
    book = load_workbook(path, keep_vba=True); ws = book['Summary']
    values = list(ws.iter_rows(min_row=7, max_row=8, values_only=True))
    for r, row in enumerate(reversed(values), 7):
        for c, value in enumerate(row, 1): ws.cell(r, c).value = value
    ws['A7'] = 'No'; ws['B7'] = 'Later version'
    book.save(path); book.close()
    export_comparison_xlsm(path, [sources[0]])
    book, stored, states, _, _ = _load(path)
    assert states[sources[0].id] and not states[sources[1].id]
    assert stored[1].version == 'Later version'


def test_same_label_reader_and_date_still_have_distinct_columns(entries, tmp_path):
    path = tmp_path / 'comparison.xlsm'
    first = entries[0]
    second = replace(first, id='run-same-time')
    export_comparison_xlsm(path, [historical_source(first), historical_source(second)])
    book, stored, _, _, _ = _load(path)
    headers = [cell.value for cell in book['Groups'][6]]
    assert len(headers) == len(set(headers))
    assert len(stored) == 2


def test_source_roundtrip_and_repeated_executions_use_worst_verdict(entries):
    first = entries[0]
    repeated = replace(first, test_statuses={}, executions=((first.nodeids[0], 'PASSED'),
                                                           (first.nodeids[0], 'ERROR')))
    source = historical_source(repeated)
    restored = ComparisonSource.from_dict(source.to_dict())
    result = next(row.results[0] for row in restored.snapshot.rows if row.nodeid == first.nodeids[0])
    assert result.status is Status.ERROR
    absent = next(row.results[0] for row in restored.snapshot.rows if row.nodeid == first.nodeids[1])
    assert absent.status is None  # Aucun verdict deduit des seuls compteurs.
    assert source.id == historical_source(repeated, 'A renamed version').id


def test_tree_snapshot_is_deduplicated_without_using_export_time(snapshot, tmp_path):
    path = tmp_path / 'comparison.xlsm'
    a = tree_sources(snapshot)
    b = tree_sources(replace(snapshot, at='later'))
    assert [s.id for s in a] == [s.id for s in b]
    export_comparison_xlsm(path, a)
    export_comparison_xlsm(path, b)
    book, stored, _, _, _ = _load(path)
    assert len(stored) == 2


def test_ambiguous_reader_names_are_not_silently_deduplicated(snapshot):
    ambiguous = replace(snapshot, readers=(snapshot.readers[0], snapshot.readers[0]))
    with pytest.raises(ValueError, match='unique'):
        tree_sources(ambiguous)


def test_full_tree_run_and_history_import_share_the_same_source_identity(entries):
    source = historical_source(entries[0])
    captured = tree_sources(source.snapshot, entries=entries)
    assert len(captured) == 1
    assert captured[0].id == source.id
    assert captured[0].version == entries[0].run_name


def test_mixed_projects_and_replace_failure_leave_original_intact(entries, tmp_path):
    path = tmp_path / 'comparison.xlsm'
    source = historical_source(entries[0])
    export_comparison_xlsm(path, [source])
    before = path.read_bytes()
    wrong = historical_source(replace(entries[1], workspace=str(tmp_path / 'other')))
    with pytest.raises(ValueError, match='another project'):
        export_comparison_xlsm(path, [wrong])
    assert path.read_bytes() == before
    from runner.domain import excel_comparison
    with patch.object(excel_comparison.os, 'replace', side_effect=PermissionError('Workbook is open')):
        with pytest.raises(PermissionError): export_comparison_xlsm(path, [historical_source(entries[1])])
    assert path.read_bytes() == before
    assert sorted(p.name for p in tmp_path.iterdir()) == ['comparison.xlsm']


def test_external_edits_during_export_are_not_overwritten(entries, tmp_path, monkeypatch):
    from openpyxl import Workbook
    path = tmp_path / 'comparison.xlsm'
    export_comparison_xlsm(path, [historical_source(entries[0])])
    updated_by_user = path.read_bytes() + b'external edit'
    save = Workbook.save
    def concurrent_edit(book, target):
        save(book, target)
        path.write_bytes(updated_by_user)
    monkeypatch.setattr(Workbook, 'save', concurrent_edit)
    with pytest.raises(RuntimeError, match='changed during export'):
        export_comparison_xlsm(path, [historical_source(entries[1])])
    assert path.read_bytes() == updated_by_user


def test_macro_workbook_requires_the_correct_extension(entries, tmp_path):
    path = tmp_path / 'comparison.xlsx'
    with pytest.raises(ValueError, match='xlsm'):
        export_comparison_xlsm(path, [historical_source(entries[0])])
    assert not path.exists()
