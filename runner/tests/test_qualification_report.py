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


def results(destination):
    ws = load_workbook(destination)['Results']
    headers = [cell.value for cell in ws[q.HEADER]]
    rows = {}
    for cells in ws.iter_rows(min_row=q.FIRST):
        values = dict(zip(headers, (cell.value for cell in cells)))
        values['hidden'] = bool(ws.row_dimensions[cells[0].row].hidden)
        values['level'] = ws.row_dimensions[cells[0].row].outlineLevel
        rows[values['Row ID']] = values
    return ws, headers, rows


def test_results_is_a_tree_with_one_row_per_group_file_test_and_case(tmp_path):
    destination = tmp_path / 'qualification.xlsx'
    first = run(tmp_path, 'ATR', 10, {NODES[0]: 'PASSED', NODES[1]: 'FAILED', NODES[2]: 'PASSED'})
    cover = q.write_report(destination, version='FW 2.1', nodeids=NODES, runs=[first], **scope(tmp_path))
    assert (cover.not_run, cover.partial, cover.missing) == (1, 1, ('tests / test_cl.py',))
    assert load_workbook(destination).sheetnames == ['Summary', 'Results', q.META]
    ws, headers, rows = results(destination)
    assert headers == list(q.COLUMNS)
    assert list(rows) == ['group:tests', 'group:tests / test_atr.py', 'test:tests/test_atr.py::test_cold',
                          'test:tests/test_atr.py::test_warm', 'group:tests / test_apdu.py',
                          'group:tests / test_apdu.py / TestSelect', 'test:tests/test_apdu.py::TestSelect::test_aid',
                          'case:' + NODES[2], 'case:' + NODES[3], 'group:tests / test_cl.py',
                          'test:tests/test_cl.py::test_anticollision']
    top = rows['group:tests']
    assert (top['Verdict'], top['Cases'], top['level']) == ('1 FAILED · 2 PASSED · 2 not run yet', '3/5', 0)
    aid = rows['test:tests/test_apdu.py::TestSelect::test_aid']
    assert (aid['Verdict'], aid['Flag'], aid['level']) == ('1 PASSED · 1 not run yet', 'Partial 1/2', 3)
    # Niveau Tests par defaut : les parametres sont replies sous leur test.
    assert rows['case:' + NODES[2]]['hidden'] and not aid['hidden']


@pytest.mark.parametrize('level, shown', [
    ('Groups', ['group:tests']),
    ('Sub-groups', ['group:tests', 'group:tests / test_atr.py', 'group:tests / test_apdu.py', 'group:tests / test_cl.py']),
    ('Files', ['group:tests', 'group:tests / test_atr.py', 'group:tests / test_apdu.py', 'group:tests / test_cl.py']),
])
def test_detail_level_decides_which_rows_are_open(tmp_path, level, shown):
    destination = tmp_path / 'qualification.xlsx'
    entry = run(tmp_path, 'ATR', 10, {NODES[0]: 'PASSED', NODES[1]: 'FAILED'})
    q.write_report(destination, version='1', nodeids=NODES, runs=[entry], level=level, **scope(tmp_path))
    _, _, rows = results(destination)
    assert [key for key, row in rows.items() if not row['hidden']] == shown
    assert q.read_report(destination).level == level
    if level == 'Groups':
        # Le test en echec est replie : son lien vise le groupe ouvert.
        link = next(cell for cell in load_workbook(destination)['Summary']['A']
                    if cell.value == 'tests / test_atr.py / test_warm')
        assert link.hyperlink.location == "'Results'!A7" or link.hyperlink.target == "#'Results'!A7"


def test_annotations_follow_any_row_on_update(tmp_path):
    destination = tmp_path / 'qualification.xlsx'
    first = run(tmp_path, 'ATR', 10, {NODES[0]: 'PASSED', NODES[1]: 'FAILED'})
    q.write_report(destination, version='FW 2.1', nodeids=NODES, runs=[first], **scope(tmp_path))
    book = load_workbook(destination)
    ws = book['Results']
    headers = [cell.value for cell in ws[q.HEADER]]
    ids = {ws.cell(r, headers.index('Row ID') + 1).value: r for r in range(q.FIRST, ws.max_row + 1)}
    warm, group = ids['test:tests/test_atr.py::test_warm'], ids['group:tests / test_apdu.py']
    ws.cell(warm, headers.index('Jira ticket') + 1).value = 'https://jira.example/browse/CARD-12'
    ws.cell(warm, headers.index('Comment') + 1).value = 'Known issue'
    ws.cell(group, headers.index('Comment') + 1).value = 'Whole file blocked by bench'
    ws.cell(q.HEADER, len(headers) + 1).value = 'Owner'
    ws.cell(warm, len(headers) + 1).value = 'Hugo'
    book.save(destination)

    second = run(tmp_path, 'APDU', 20, {NODES[1]: 'PASSED', NODES[2]: 'PASSED', NODES[3]: 'FAILED'})
    q.write_report(destination, version='FW 2.1', nodeids=list(reversed(NODES)),
                   runs=[first, second], known=['ATR', 'APDU', 'skipped-run'], **scope(tmp_path))
    ws, headers, rows = results(destination)
    assert headers[-2:] == ['Owner', 'Row ID']
    warm = rows['test:tests/test_atr.py::test_warm']
    assert (warm['Verdict'], warm['Tries'], warm['Run']) == ('PASSED', 2, 'APDU')
    assert (warm['Jira ticket'], warm['Comment'], warm['Owner']) == ('CARD-12', 'Known issue', 'Hugo')
    assert ws.cell(q.FIRST, 1).value  # Ecrit, mais l'ordre suit la nouvelle collecte.
    assert rows['group:tests / test_apdu.py']['Comment'] == 'Whole file blocked by bench'
    assert rows['test:tests/test_apdu.py::TestSelect::test_aid']['Verdict'] == '1 FAILED · 1 PASSED'
    info = q.read_report(destination)
    assert info.included == ('ATR', 'APDU') and info.known == ('ATR', 'APDU', 'skipped-run')
    assert (info.reader, info.version, info.yaml) == ('Reader A', 'FW 2.1', q.fingerprint(LAB))
    summary = load_workbook(destination)['Summary']
    values = {row[0]: row[1:] for row in summary.iter_rows(min_row=q.FIRST, max_col=4, values_only=True) if row[0]}
    assert values['Coverage'][0] == '80 %' and values['FAILED'][0] == 1 and values[q.NOT_RUN_YET][0] == 1
    # Liste des echecs : lien vers la ligne, ticket et commentaire repris de Results.
    failed = values['tests / test_apdu.py / TestSelect / test_aid']
    assert failed[1].startswith('=IF(')
    link = next(cell for cell in summary['A'] if cell.value == 'tests / test_apdu.py / TestSelect / test_aid')
    assert link.hyperlink.location or link.hyperlink.target


def test_annotated_rows_that_disappear_stay_at_the_end(tmp_path):
    destination = tmp_path / 'qualification.xlsx'
    entry = run(tmp_path, 'ATR', 10, {NODES[0]: 'FAILED'})
    q.write_report(destination, version='1', nodeids=NODES[:2], runs=[entry], **scope(tmp_path))
    book = load_workbook(destination)
    ws = book['Results']
    row = next(r for r in range(q.FIRST, ws.max_row + 1)
               if ws.cell(r, len(q.COLUMNS)).value == 'test:tests/test_atr.py::test_cold')
    ws.cell(row, q.COLUMNS.index('Comment') + 1).value = 'Investigate'
    book.save(destination)
    q.write_report(destination, version='1', nodeids=NODES[1:2], runs=[entry], **scope(tmp_path))
    rows = list(load_workbook(destination)['Results'].iter_rows(min_row=q.FIRST, values_only=True))
    assert rows[-2][0] == 'Not in current collection'
    assert rows[-1][:2] == ('test_cold', 'Not collected') and rows[-1][q.COLUMNS.index('Comment')] == 'Investigate'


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
    with pytest.raises(ValueError, match='no Row ID'):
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
