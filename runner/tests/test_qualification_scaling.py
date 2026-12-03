"""Large qualifications must not recurse through itemChanged or block the UI."""
from threading import Event, get_ident

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import QDialog, QDialogButtonBox

from runner.domain import qualification_report as q
from runner.domain.history import RunEntry
from runner.domain.qualification_analysis import QualificationIndex
from openpyxl import load_workbook
from openpyxl.comments import Comment
from openpyxl.styles import PatternFill
from runner.ui.qualification_dialog import QualificationDialog
from runner.ui.qualification_sources import QualificationRunsDialog


def test_run_choices_do_not_recalculate_until_applied(qtbot, tmp_path, monkeypatch):
    nodeids = ['tests/test_crypto.py::test_hmac[a]', 'tests/test_crypto.py::test_hmac[b]']
    entries = [RunEntry(str(i), 1_763_000_000 + i, str(tmp_path), reader='A',
                        test_statuses={nodeids[i % 2]: 'PASSED'},
                        replay_profile={'configuration_name': 'config.yaml',
                                        'configuration_text': 'protocol: T0\n'}) for i in range(12)]
    view = QualificationDialog(None, entries=entries, workspace=str(tmp_path),
                          yaml=q.fingerprint('protocol: T0\n'), nodeids=nodeids,
                          readers=('A',), checked=('A',))
    qtbot.addWidget(view)
    calls = []
    original = view._index.analyze
    def observed(*args):
        calls.append(args)
        return original(*args)
    monkeypatch.setattr(view._index, 'analyze', observed)
    picker = QualificationRunsDialog(view)
    qtbot.addWidget(picker)
    picker.tree.topLevelItem(0).setCheckState(0, Qt.Unchecked)
    assert not calls
    view.set_runs(picker.selected())
    assert len(calls) == 1
    assert view.analysis_ready and view.stats['A'].cover.cases_run == 2


def test_preview_preserves_verdict_rules_and_does_not_reread_history(tmp_path, monkeypatch):
    nodes = ['tests/crypto/test_hmac.py::test_hmac[a]', 'tests/crypto/test_hmac.py::test_hmac[b]',
             'tests/access/test_pin.py::test_pin']
    old = RunEntry('old', 1_763_000_000, str(tmp_path), reader='A',
                   test_statuses=dict(zip(nodes, ['FAILED', 'PASSED', 'PASSED'])))
    new = RunEntry('new', 1_763_000_001, str(tmp_path), reader='A',
                   test_statuses=dict(zip(nodes, ['SKIPPED', 'NOT_RUN', 'PASSED'])),
                   executions=((nodes[2], 'FAILED'), (nodes[2], 'PASSED')))
    outside = RunEntry('outside', 1_763_000_002, str(tmp_path), reader='A',
                       test_statuses={'other/test_extra.py::test_extra': 'PASSED'})
    runs = [old, new, outside]
    index = QualificationIndex(nodes, runs, str(tmp_path), ['A'])
    expected = [(chosen, q.reader_stats(nodes, chosen), q.contributions(chosen, nodes))
                for chosen in [[], [old], [new], runs]]
    def forbidden(*_):
        raise AssertionError('The preview re-read or rebuilt archived verdicts')
    monkeypatch.setattr(q, 'run_verdicts', forbidden)
    monkeypatch.setattr(q, 'tree_rows', forbidden)
    for chosen, stats, contributions in expected:
        actual = index.analyze('A', {e.id for e in chosen})
        assert actual.stats == stats
        assert actual.contributions == contributions


def test_close_during_large_history_loading_is_safe_and_responsive(qtbot, tmp_path, monkeypatch):
    entered, release = Event(), Event()
    original = q.run_verdicts
    caller_thread = get_ident()
    def slow(entry):
        assert get_ident() != caller_thread
        entered.set()
        assert release.wait(5)
        return original(entry)
    monkeypatch.setattr(q, 'run_verdicts', slow)
    nodes = [f'tests/test_big.py::test_case[{i}]' for i in range(3000)]
    entry = RunEntry('one', 1_763_000_000, str(tmp_path), reader='A',
                     test_statuses={n: 'PASSED' for n in nodes})
    view = QualificationDialog(None, entries=[entry], workspace=str(tmp_path), yaml='',
                               nodeids=nodes, readers=['A'], checked=['A'])
    qtbot.addWidget(view)
    view.show()
    timer = QTimer(view)
    beats = []
    timer.timeout.connect(lambda: beats.append(True))
    timer.start(5)
    try:
        qtbot.waitUntil(entered.is_set, timeout=10000)
        qtbot.waitUntil(lambda: len(beats) >= 3, timeout=1000)
        assert not view.buttons.button(QDialogButtonBox.Ok).isEnabled()
        view.reject()
        assert view._pending_done == QDialog.Rejected
    finally:
        release.set()
    qtbot.waitUntil(lambda: view._analysis_worker is None, timeout=10000)
    assert not view.isVisible() and view.result() == QDialog.Rejected


def test_30000_cases_multiple_readers_and_rapid_selection_changes(qtbot, tmp_path):
    nodes = [f'tests/group_{i // 500}/test_crypto.py::test_crypto_{i // 5}[case-{i % 5}]'
             for i in range(30000)]
    entries = [RunEntry(f'run-{part}', 1_763_000_000 + part, str(tmp_path), reader=reader,
                        test_statuses={n: 'PASSED' for n in nodes[part * 7500:(part + 1) * 7500]})
               for reader in ['A', 'B', 'C'] for part in range(4)]
    view = QualificationDialog(None, entries=entries, workspace=str(tmp_path), yaml='',
                               nodeids=nodes, readers=['A', 'B', 'C'], checked=['A', 'B', 'C'])
    qtbot.addWidget(view)
    assert not view.analysis_ready
    qtbot.waitUntil(lambda: view.analysis_ready, timeout=30000)
    assert [view.stats[r].cover.percent for r in ['A', 'B', 'C']] == [100, 100, 100]
    all_ids = {f'run-{i}' for i in range(4)}
    for i in range(4):
        view.set_runs({'A': all_ids - {f'run-{i}'}, 'B': all_ids, 'C': all_ids})
        view.set_runs({'A': all_ids, 'B': all_ids, 'C': all_ids})
    # Un ancien calcul ne doit pas ecraser le dernier choix global sur A.
    view.set_runs({'A': all_ids - {'run-3'}, 'B': all_ids, 'C': all_ids})
    view.show_reader('B')
    view.check_all(False)
    view.check_all(True)
    view.show_reader('A')
    qtbot.waitUntil(lambda: view.analysis_ready, timeout=30000)
    assert [view.stats[r].cover.percent for r in ['A', 'B', 'C']] == [75, 100, 100]
    assert len(view.selected_runs('A')) == 3
    assert view.stats['A'].cover.cases_run == 22500
    assert view.buttons.button(QDialogButtonBox.Ok).isEnabled()


def test_large_preview_error_is_visible_and_cannot_export_partial_data(qtbot, tmp_path, monkeypatch):
    def broken(*_):
        raise OSError('history file unavailable')
    monkeypatch.setattr(q, 'run_verdicts', broken)
    nodes = [f'tests/test_big.py::test_case[{i}]' for i in range(2500)]
    entry = RunEntry('one', 1_763_000_000, str(tmp_path), reader='A',
                     test_statuses={nodes[0]: 'PASSED'})
    view = QualificationDialog(None, entries=[entry], workspace=str(tmp_path), yaml='',
                               nodeids=nodes, readers=['A'], checked=['A'])
    qtbot.addWidget(view)
    qtbot.waitUntil(lambda: view._analysis_worker is None, timeout=10000)
    assert 'history file unavailable' in view.summary.text()
    assert not view.buttons.button(QDialogButtonBox.Ok).isEnabled()
    view.reject()


def test_update_reads_only_report_metadata_before_opening_dialog(tmp_path, monkeypatch):
    destination = tmp_path / 'report.xlsx'
    node = 'tests/test_crypto.py::test_hmac'
    entry = RunEntry('one', 1_763_000_000, str(tmp_path), reader='A', test_statuses={node: 'PASSED'})
    q.write_report(destination, workspace=str(tmp_path), yaml='', readers=['A'], version='1',
                   nodeids=[node], runs={'A': [entry]})
    load = q.load_workbook
    modes = []
    def observe(*args, **kwargs):
        modes.append(kwargs.get('read_only', False))
        return load(*args, **kwargs)
    monkeypatch.setattr(q, 'load_workbook', observe)
    assert q.read_report(destination).included == {'A': ('one',)}
    assert modes == [True]


def test_large_report_links_provenance_without_losing_attempt_history_or_annotations(tmp_path, monkeypatch):
    monkeypatch.setattr(q, 'PROVENANCE_NOTE_LIMIT', 1)
    nodes = ['tests/test_crypto.py::test_hmac[a]', 'tests/test_crypto.py::test_hmac[b]']
    a = RunEntry('a', 1_763_000_000, str(tmp_path), reader='A', run_name='First A',
                 test_statuses=dict.fromkeys(nodes, 'PASSED'))
    retry = RunEntry('retry', 1_763_000_001, str(tmp_path), reader='A', run_name='Retry A',
                     test_statuses={nodes[0]: 'FAILED'})
    b = RunEntry('b', 1_763_000_002, str(tmp_path), reader='B', run_name='First B',
                 test_statuses=dict.fromkeys(nodes, 'PASSED'))
    destination = tmp_path / 'large.xlsx'
    options = dict(workspace=str(tmp_path), yaml='', readers=['A', 'B'], version='1',
                   nodeids=nodes, runs={'A': [a, retry], 'B': [b]})
    q.write_report(destination, **options)
    book = load_workbook(destination)
    ws = book['Results']
    headers = [c.value for c in ws[q.HEADER]]
    ids = {ws.cell(r, len(headers)).value: r for r in range(q.FIRST, ws.max_row + 1)}
    first, second = ids['case:' + nodes[0]], ids['case:' + nodes[1]]
    link = ws.cell(first, 2).value
    target = int(link.split('!A')[1].split('"')[0])
    assert link.startswith('=HYPERLINK(')
    assert book['Summary'].cell(target, 1).value == 'Retry A'
    assert 'First A' in ws.cell(first, 2).comment.text  # Attempt history still present.
    assert ws.cell(second, 2).comment is None  # No redundant provenance drawing.
    assert ws.cell(second, 2).value.startswith('=HYPERLINK(')
    assert load_workbook(destination, data_only=True)['Results'].cell(first, 2).value == 'FAILED'
    comment_col = headers.index('Comment') + 1
    ws.cell(first, comment_col, 'Keep this analysis')
    ws.cell(first, comment_col).comment = Comment('Reviewer note', 'Tester')
    ws.cell(first, comment_col).fill = PatternFill('solid', fgColor='123456')
    ws.cell(q.HEADER, len(headers) + 1, 'Owner formula')
    ws.cell(first, len(headers) + 1, f'=B{first}')
    book.save(destination)
    book.close()
    options['nodeids'] = list(reversed(nodes))
    q.write_report(destination, **options)
    book = load_workbook(destination)
    ws = book['Results']
    headers = [c.value for c in ws[q.HEADER]]
    id_col = headers.index('Row ID') + 1
    moved = next(r for r in range(q.FIRST, ws.max_row + 1) if ws.cell(r, id_col).value == 'case:' + nodes[0])
    note = ws.cell(moved, headers.index('Comment') + 1)
    assert note.value == 'Keep this analysis' and note.comment.text == 'Reviewer note'
    assert note.fill.fgColor.rgb == '00123456'
    assert ws.cell(moved, headers.index('Owner formula') + 1).value == f'=A{moved}'
    # Custom columns move left when Row ID is relocated to the end; relative
    # references follow Excel's normal translation in both axes.
    book.close()
