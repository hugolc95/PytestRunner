"""Rapport de qualification : selection des runs, regles de verdict et annotations."""
from dataclasses import replace

import pytest
from openpyxl import load_workbook

from runner.domain.history import RunEntry
from runner.domain.models import Status
from runner.domain import qualification_report as q

NODES = ['tests/test_atr.py::test_cold', 'tests/test_atr.py::test_warm',
         'tests/test_apdu.py::TestSelect::test_aid[1]', 'tests/test_apdu.py::TestSelect::test_aid[2]',
         'tests/test_cl.py::test_anticollision']
T0 = 1_763_000_000  # Vrais horodatages : Windows refuse les dates proches de 1970.


LAB = 'readers: [Reader A]\nlog: lab\n'


def run(tmp_path, run_id, offset, statuses, *, reader='Reader A', config=LAB, executions=(), **extra):
    return RunEntry(run_id, T0 + offset, str(tmp_path / 'project'), reader=reader, run_name=run_id,
                    test_statuses={n: s for n, s in statuses.items()}, executions=tuple(executions),
                    replay_profile={'configuration_name': 'config.yaml', 'configuration_text': config}, **extra)


def scope(tmp_path):
    return dict(workspace=str(tmp_path / 'project'), yaml=q.fingerprint(LAB), reader='Reader A')


def test_runs_of_the_project_and_reader_are_listed_with_their_yaml(tmp_path):
    good = run(tmp_path, 'good', 10, {NODES[0]: 'PASSED'})
    other_reader = run(tmp_path, 'reader', 20, {NODES[0]: 'PASSED'}, reader='Reader B')
    other_yaml = run(tmp_path, 'yaml', 30, {NODES[0]: 'PASSED'}, config='log: prod\n')
    other_project = replace(good, id='project', workspace=str(tmp_path / 'other'))
    not_run_only = run(tmp_path, 'stopped', 40, {NODES[0]: 'NOT_RUN'})
    runs = q.eligible_runs([good, other_reader, other_yaml, other_project, not_run_only],
                           str(tmp_path / 'project'), 'Reader A')
    assert [entry.id for entry in runs] == ['yaml', 'good']
    # Meme nom de copie, contenu different : l'empreinte les distingue.
    assert q.run_fingerprint(good) == q.fingerprint(LAB.replace('\n', '\r\n')) != q.run_fingerprint(other_yaml)
    assert q.readers_with_runs([good, other_reader, other_yaml], str(tmp_path / 'project')) == ('Reader A', 'Reader B')


def test_latest_run_wins_worst_inside_a_run_and_not_run_never_erases(tmp_path):
    first = run(tmp_path, 'first', 10, {NODES[0]: 'FAILED', NODES[1]: 'PASSED', NODES[4]: 'PASSED'})
    repeated = run(tmp_path, 'repeat', 20, {NODES[1]: 'PASSED'},
                   executions=[(NODES[1], 'PASSED'), (NODES[1], 'FAILED'), (NODES[1], 'PASSED')])
    fixed = run(tmp_path, 'fixed', 30, {NODES[0]: 'PASSED', NODES[4]: 'NOT_RUN'})
    outcomes = q.merge([fixed, first, repeated])
    assert outcomes[NODES[0]].status is Status.PASSED and outcomes[NODES[0]].tries == 2
    assert [s for _, s in outcomes[NODES[0]].history] == [Status.FAILED, Status.PASSED]
    assert outcomes[NODES[1]].status is Status.FAILED and outcomes[NODES[1]].unstable
    assert outcomes[NODES[4]].status is Status.PASSED and outcomes[NODES[4]].entry.id == 'first'


def test_recent_skip_is_kept_but_flags_the_earlier_verdict(tmp_path):
    first = run(tmp_path, 'first', 10, {NODES[0]: 'PASSED'})
    later = run(tmp_path, 'later', 20, {NODES[0]: 'SKIPPED'})
    line, = q.lines([NODES[0]], q.merge([first, later]))
    assert line.verdict is Status.SKIPPED and line.flags == ['Was PASSED']


def test_contributions_and_coverage_follow_the_selected_runs(tmp_path):
    old = run(tmp_path, 'old', 10, {n: 'PASSED' for n in NODES[:4]})
    new = run(tmp_path, 'new', 20, {NODES[0]: 'FAILED', NODES[1]: 'PASSED', NODES[2]: 'PASSED'})
    assert q.contributions([old, new], NODES) == {'old': 1, 'new': 3}
    cover = q.coverage(NODES, [new])
    assert (cover.tests, cover.complete, cover.partial, cover.not_run) == (4, 2, 1, 1)
    assert (cover.cases_run, cover.cases, cover.percent) == (3, 5, 60)


def test_report_groups_cases_and_keeps_annotations_on_update(tmp_path):
    destination = tmp_path / 'qualification.xlsx'
    first = run(tmp_path, 'ATR', 10, {NODES[0]: 'PASSED', NODES[1]: 'FAILED'})
    cover = q.write_report(destination, version='FW 2.1', nodeids=NODES, runs=[first], **scope(tmp_path))
    assert cover.not_run == 2
    book = load_workbook(destination)
    assert book.sheetnames == ['Summary', 'Results', q.META]
    ws = book['Results']
    headers = [cell.value for cell in ws[q.HEADER]]
    assert headers == list(q.COLUMNS)
    rows = {row[headers.index('Test ID')]: row for row in ws.iter_rows(min_row=q.FIRST, values_only=True)}
    aid = rows['test:tests/test_apdu.py::TestSelect::test_aid']
    assert aid[:4] == ('tests/test_apdu.py / TestSelect', 'test_aid', q.NOT_RUN_YET, '0/2')
    warm = ws.cell(q.FIRST + 1, headers.index('Jira ticket') + 1)
    assert ws.cell(warm.row, headers.index('Test ID') + 1).value == 'test:tests/test_atr.py::test_warm'
    warm.value = 'https://jira.example/browse/CARD-12'
    ws.cell(warm.row, headers.index('Comment') + 1).value = 'Known issue'
    ws.cell(q.HEADER, len(headers) + 1).value = 'Owner'
    ws.cell(warm.row, len(headers) + 1).value = 'Hugo'
    book.save(destination)

    second = run(tmp_path, 'APDU', 20, {NODES[1]: 'PASSED', NODES[2]: 'PASSED', NODES[3]: 'FAILED'})
    q.write_report(destination, version='FW 2.1', nodeids=list(reversed(NODES)),
                   runs=[first, second], known=['ATR', 'APDU', 'skipped-run'], **scope(tmp_path))
    book = load_workbook(destination)
    ws = book['Results']
    headers = [cell.value for cell in ws[q.HEADER]]
    assert headers[-2:] == ['Owner', 'Test ID']
    rows = {row[headers.index('Test ID')]: row for row in ws.iter_rows(min_row=q.FIRST, values_only=True)}
    warm = rows['test:tests/test_atr.py::test_warm']
    assert warm[headers.index('Verdict')] == 'PASSED' and warm[headers.index('Tries')] == 2
    assert warm[headers.index('Jira ticket')] == 'CARD-12' and warm[headers.index('Comment')] == 'Known issue'
    assert warm[headers.index('Owner')] == 'Hugo'
    aid = rows['test:tests/test_apdu.py::TestSelect::test_aid']
    assert aid[headers.index('Verdict')] == '1 FAILED · 1 PASSED' and aid[headers.index('Cases')] == '2/2'
    info = q.read_report(destination)
    assert info.included == ('ATR', 'APDU') and info.known == ('ATR', 'APDU', 'skipped-run')
    assert (info.reader, info.version, info.yaml) == ('Reader A', 'FW 2.1', q.fingerprint(LAB))
    summary = {row[0]: row[1] for row in book['Summary'].iter_rows(min_row=q.FIRST, max_col=2, values_only=True) if row[0]}
    assert summary['Coverage'] == '80 %' and summary['FAILED'] == 1 and summary[q.NOT_RUN_YET] == 1


def test_annotated_tests_that_disappear_stay_at_the_end(tmp_path):
    destination = tmp_path / 'qualification.xlsx'
    entry = run(tmp_path, 'ATR', 10, {NODES[0]: 'FAILED'})
    q.write_report(destination, version='1', nodeids=NODES[:2], runs=[entry], **scope(tmp_path))
    book = load_workbook(destination)
    ws = book['Results']
    ws.cell(q.FIRST, q.COLUMNS.index('Comment') + 1).value = 'Investigate'
    book.save(destination)
    q.write_report(destination, version='1', nodeids=NODES[1:2], runs=[entry], **scope(tmp_path))
    rows = list(load_workbook(destination)['Results'].iter_rows(min_row=q.FIRST, values_only=True))
    assert rows[-1][2] == 'Not collected' and rows[-1][q.COLUMNS.index('Comment')] == 'Investigate'


def test_update_refuses_another_project_reader_or_damaged_ids(tmp_path):
    destination = tmp_path / 'qualification.xlsx'
    entry = run(tmp_path, 'ATR', 10, {NODES[0]: 'PASSED'})
    q.write_report(destination, version='1', nodeids=NODES, runs=[entry], **scope(tmp_path))
    with pytest.raises(ValueError, match='another project'):
        q.write_report(destination, version='1', nodeids=NODES, runs=[],
                       **dict(scope(tmp_path), workspace=str(tmp_path / 'other')))
    with pytest.raises(ValueError, match='reader Reader A'):
        q.write_report(destination, version='1', nodeids=NODES, runs=[],
                       **dict(scope(tmp_path), reader='Reader B'))
    book = load_workbook(destination)
    book['Results'].cell(q.FIRST + 1, len(q.COLUMNS)).value = None
    book.save(destination)
    before = destination.read_bytes()
    with pytest.raises(ValueError, match='no Test ID'):
        q.write_report(destination, version='1', nodeids=NODES, runs=[entry], **scope(tmp_path))
    assert destination.read_bytes() == before


def test_open_workbook_gives_a_readable_message(tmp_path, monkeypatch):
    destination = tmp_path / 'qualification.xlsx'
    entry = run(tmp_path, 'ATR', 10, {NODES[0]: 'PASSED'})
    q.write_report(destination, version='1', nodeids=NODES, runs=[entry], **scope(tmp_path))
    real_replace = q.os.replace
    def locked(source, target):
        if q.Path(target) == destination:
            raise PermissionError('locked')
        real_replace(source, target)
    monkeypatch.setattr(q.os, 'replace', locked)
    with pytest.raises(ValueError, match='Close the report in Excel'):
        q.write_report(destination, version='1', nodeids=NODES, runs=[entry], **scope(tmp_path))
