"""Qualifications suivies en continu : stockage, mise a jour run par run, tableau."""
import json

import pytest

from runner.domain.history import RunEntry
from runner.domain.models import Status
from runner.domain import qualification_store as qs
from runner.domain.qualification_store import fingerprint

NODES = ['tests/test_atr.py::test_cold', 'tests/test_atr.py::test_warm',
         'tests/test_apdu.py::TestSelect::test_aid[1]', 'tests/test_apdu.py::TestSelect::test_aid[2]',
         'tests/test_cl.py::test_anticollision']
T0 = 1_763_000_000  # Vrais horodatages : Windows refuse les dates proches de 1970.
LAB = 'readers: [A, B]\nlog: lab\n'


def run(tmp_path, run_id, offset, statuses, reader='A', config=LAB, executions=()):
    return RunEntry(run_id, T0 + offset, str(tmp_path / 'project'), reader=reader, run_name=run_id,
                    test_statuses=dict(statuses), executions=tuple(executions),
                    replay_profile={'configuration_name': 'config.yaml', 'configuration_text': config})


def qualification(tmp_path, store=None, readers=('A', 'B'), since=0):
    store = store or qs.QualificationStore(tmp_path / 'qualifications')
    return store, store.create(name='FW 2.1', workspace=str(tmp_path / 'project'), yaml=fingerprint(LAB),
                               readers=readers, since=T0 + since)


def test_store_round_trip_names_and_notes_copied_to_the_next_version(tmp_path):
    store, q = qualification(tmp_path)
    q.notes['test:tests/test_atr.py::test_warm'] = {'jira': 'CARD-1', 'comment': 'Known'}
    q.closed = T0 + 100
    store.save(q)
    with pytest.raises(ValueError, match='already exists'):
        qualification(tmp_path, store)
    second = store.create(name='FW 2.2', workspace=str(tmp_path / 'project'), yaml='', readers=('A',), since=T0)
    assert second.note('test:tests/test_atr.py::test_warm') == {'jira': 'CARD-1', 'comment': 'Known'}
    assert [item.name for item in store.all()] == ['FW 2.2', 'FW 2.1']  # En cours d'abord.
    (store.root / 'broken.json').write_text('{', encoding='utf-8')
    assert len(store.all()) == 2 and store.errors
    assert json.loads((store.root / f'{q.id}.json').read_text(encoding='utf-8'))['schema'] == qs.SCHEMA


def test_runs_feed_the_qualification_by_project_reader_yaml_and_date(tmp_path):
    _, q = qualification(tmp_path, since=10)
    entries = [run(tmp_path, 'before', 0, {NODES[0]: 'FAILED'}),
               run(tmp_path, 'first', 20, {NODES[0]: 'PASSED', NODES[1]: 'FAILED'}),
               run(tmp_path, 'other-yaml', 30, {NODES[1]: 'PASSED'}, config='log: prod\n'),
               run(tmp_path, 'on-b', 25, {NODES[0]: 'FAILED'}, reader='B')]
    tracker = qs.Tracker(q)
    assert tracker.update(entries) and not tracker.update(entries)
    assert {n: o.status for n, o in tracker.outcomes['A'].items()} == {NODES[0]: Status.PASSED, NODES[1]: Status.FAILED}
    # Un run plus recent s'ajoute sans recalcul ; un run ecarte provoque le recalcul.
    entries.append(run(tmp_path, 'rerun', 40, {NODES[1]: 'PASSED', NODES[2]: 'NOT_RUN'}))
    assert tracker.update(entries)
    assert tracker.outcomes['A'][NODES[1]].status is Status.PASSED and tracker.outcomes['A'][NODES[1]].tries == 2
    assert NODES[2] not in tracker.outcomes['A']
    q.excluded = (qs.run_key(entries[-1]),)
    assert tracker.update(entries) and tracker.outcomes['A'][NODES[1]].status is Status.FAILED


def test_board_counts_tests_per_group_reader_and_disagreement(tmp_path):
    _, q = qualification(tmp_path)
    entries = [run(tmp_path, 'a', 10, {NODES[0]: 'PASSED', NODES[1]: 'PASSED', NODES[2]: 'FAILED'}),
               run(tmp_path, 'b', 10, {NODES[0]: 'PASSED', NODES[1]: 'FAILED'}, reader='B')]
    tracker = qs.Tracker(q)
    tracker.update(entries)
    board = qs.build_board(NODES, tracker)
    root = board.roots[0]
    assert root.name == 'tests' and root.disagree and root.failed and root.incomplete
    a, b = root.cells['A'], root.cells['B']
    assert (a.tests, a.run, a.complete, a.failed, a.cases_run, a.percent) == (4, 3, 2, 1, 3, 60)
    assert (b.tests, b.run, b.failed, b.label(False)) == (4, 2, 1, '1 failed · 40 %')
    aid = board.nodes['test:tests/test_apdu.py::TestSelect::test_aid']
    assert aid.cells['A'].label(True) == 'FAILED · 1/2' and aid.cells['B'].label(True) == 'not run'
    assert board.nodes['test:tests/test_atr.py::test_cold'].cells['A'].label(True) == 'PASSED'
    assert not board.nodes['test:tests/test_atr.py::test_cold'].disagree
    assert board.totals['B'].percent == 40
    assert board.missing('B') == [NODES[2], NODES[3], NODES[4]] and board.failing('A') == [NODES[2]]


def test_board_scales_to_thirty_thousand_tests(tmp_path):
    import time
    nodeids = [f'suite_{i // 1000}/test_m{i // 50}.py::test_{i}' for i in range(30000)]
    _, q = qualification(tmp_path, readers=('A', 'B', 'C'))
    entries = [run(tmp_path, f'r{r}', r, {n: 'PASSED' for n in nodeids[r * 10000:(r + 1) * 10000]}, reader=reader)
               for r in range(3) for reader in ('A', 'B', 'C')]
    tracker = qs.Tracker(q)
    start = time.perf_counter()
    tracker.update(entries)
    board = qs.build_board(nodeids, tracker)
    assert board.totals['A'].percent == 100
    assert time.perf_counter() - start < 20


def test_export_is_a_read_only_workbook_with_overview_results_and_runs(tmp_path):
    from openpyxl import load_workbook
    from runner.domain.qualification_export import export_xlsx, import_notes
    store, q = qualification(tmp_path)
    entries = [run(tmp_path, 'a', 10, {NODES[0]: 'PASSED', NODES[1]: 'FAILED', NODES[2]: 'PASSED'}),
               run(tmp_path, 'a2', 20, {NODES[0]: 'FAILED'}),
               run(tmp_path, 'b', 10, {NODES[0]: 'PASSED'}, reader='B')]
    q.notes['test:tests/test_atr.py::test_warm'] = {'jira': 'https://jira.example/browse/CARD-9', 'comment': 'Bench'}
    q.notes['group:tests / test_apdu.py'] = {'jira': '', 'comment': 'Whole file blocked'}
    tracker = qs.Tracker(q)
    tracker.update(entries)
    board = qs.build_board(NODES, tracker)
    runs = {reader: tracker.runs(entries, reader) for reader in q.readers}
    destination = tmp_path / 'export.xlsx'
    export_xlsx(destination, q, board, runs, {'A': 'A', 'B': 'B'})
    book = load_workbook(destination)
    assert book.sheetnames == ['Overview', 'Jira', 'Groups', 'Sub-groups', 'Files', 'Tests', 'Parameters', 'Runs']
    names = lambda sheet: [row[0] for row in book[sheet].iter_rows(min_row=7, values_only=True)]
    # Racine unique « tests » : les groupes partent des fichiers qu'elle contient.
    assert names('Groups') == ['tests', 'test_atr.py', 'test_apdu.py', 'test_cl.py']
    assert names('Files') == ['tests', 'test_atr.py', 'test_apdu.py', 'test_cl.py']
    assert 'test_aid' in names('Tests') and '[1]' not in names('Tests')
    assert names('Parameters').count('[1]') == 1
    assert not any(book['Tests'].row_dimensions[r].hidden for r in range(7, book['Tests'].max_row + 1))
    overview = [row for row in book['Overview'].iter_rows(min_row=7, values_only=True) if row[0]]
    assert overview[0][:7] == ('A', '60 %', '3/4', 2, 0, 1, 2)
    assert overview[3][:4] == ('tests / test_atr.py', 2, '2 failed', '50 %')
    failed = [row for row in overview if row[0] == 'tests / test_atr.py / test_warm'][0]
    assert failed[1:5] == ('FAILED', 'not run', 'CARD-9', 'Bench')
    ws = book['Tests']
    rows = {row[0].value: row for row in ws.iter_rows(min_row=7)}
    assert rows['test_warm'][4].hyperlink.target == 'https://jira.example/browse/CARD-9'
    assert rows['test_apdu.py'][5].value == 'Whole file blocked'
    # Un groupe sans ticket montre ceux de ses tests, en gris.
    assert rows['test_atr.py'][4].value == '↳ CARD-9'
    jira = [row for row in book['Jira'].iter_rows(min_row=7, values_only=True) if row[0]]
    assert jira[0][:2] == ('CARD-9', '1 row') and jira[1][:3] == ('tests / test_atr.py / test_warm', 'Test', 'FAILED')
    assert book['Jira']['A7'].hyperlink.target == 'https://jira.example/browse/CARD-9'
    cold = rows['test_cold'][2]
    assert cold.value == 'FAILED' and 'PASSED' in cold.comment.text  # Historique en note.
    assert [row[1] for row in book['Runs'].iter_rows(min_row=7, values_only=True)] == ['a2', 'a', 'b']
    assert not any(name.startswith('_') for name in book.sheetnames)

    # Import ponctuel depuis un rapport 1.10.0 : meme cles, rien n'est ecrase.
    # Un rapport 1.10.0 : feuille Results, en-tetes en ligne 6, colonne Row ID.
    from openpyxl import Workbook
    old = tmp_path / 'old.xlsx'
    book = Workbook()
    sheet = book.active
    sheet.title = 'Results'
    for c, header in enumerate(['Name', 'Verdict', 'Jira ticket', 'Comment', 'Row ID'], 1):
        sheet.cell(6, c, header)
    for r, key in enumerate(['test:tests/test_atr.py::test_warm', 'test:tests/test_atr.py::test_cold',
                             'section:unavailable', 'group:tests'], 7):
        sheet.cell(r, 5, key)
        if key.startswith('test:'):
            sheet.cell(r, 3, 'OLD-1')
    book.save(old)
    assert import_notes(old, q) == (1, 1)
    assert q.notes['test:tests/test_atr.py::test_cold']['jira'] == 'OLD-1'
    assert q.notes['test:tests/test_atr.py::test_warm']['jira'].endswith('CARD-9')


@pytest.mark.parametrize('base, current, expected', [
    (Status.PASSED, Status.FAILED, 'Regression'), (Status.FAILED, Status.PASSED, 'Fixed'),
    (Status.ERROR, Status.FAILED, 'Still failing'), (None, Status.PASSED, 'New'),
    (Status.PASSED, None, 'Not rerun'), (Status.PASSED, Status.PASSED, 'Same'),
    (Status.FAILED, Status.SKIPPED, 'Changed'), (None, None, '')])
def test_change_between_two_versions(base, current, expected):
    assert qs.change(base, current) == expected


def test_compare_annotates_the_tree_per_common_reader(tmp_path):
    store, current = qualification(tmp_path)
    base = store.create(name='FW 2.0', workspace=str(tmp_path / 'project'), yaml=fingerprint(LAB),
                        readers=('A', 'C'), since=T0)
    entries = [run(tmp_path, 'old', 1, {NODES[0]: 'PASSED', NODES[1]: 'FAILED', NODES[2]: 'PASSED',
                                         'tests/test_gone.py::test_old': 'PASSED'}),
               run(tmp_path, 'new', 10, {NODES[0]: 'FAILED', NODES[1]: 'PASSED', NODES[3]: 'PASSED'})]
    base_tracker, current_tracker = qs.Tracker(base), qs.Tracker(current)
    base.closed = T0 + 5
    base_tracker.update(entries)
    current.since = T0 + 5
    current_tracker.update(entries)
    board = qs.build_board(NODES, current_tracker)
    comparison = qs.compare(board, base_tracker, current.readers)
    assert comparison.readers == ('A',) and comparison.removed == {'A': 1}
    node = lambda key: board.nodes[key]
    assert node('test:tests/test_atr.py::test_cold').changes['A'] == 'Regression'
    assert node('test:tests/test_atr.py::test_warm').changes['A'] == 'Fixed'
    # Un parametre rejoue et l'autre pas : le test garde son pire verdict de chaque cote.
    assert node('test:tests/test_apdu.py::TestSelect::test_aid').changes['A'] == 'Same'
    assert node('case:' + NODES[2]).changes['A'] == 'Not rerun'
    assert node('case:' + NODES[3]).changes['A'] == 'New'
    totals = qs.change_totals(board, 'A')
    assert (totals['Regression'], totals['Fixed'], totals['Same'], totals['']) == (1, 1, 1, 1)
    assert qs.change_label(node('group:tests / test_atr.py').change_counts['A']) == '1 regression · 1 fixed'
    assert qs.change_state(node('group:tests / test_atr.py').change_counts['A']) == 'failed'


def test_latest_run_wins_worst_inside_a_run_and_not_run_never_erases(tmp_path):
    first = run(tmp_path, 'first', 10, {NODES[0]: 'FAILED', NODES[1]: 'PASSED', NODES[4]: 'PASSED'})
    repeated = run(tmp_path, 'repeat', 20, {NODES[1]: 'PASSED'},
                   executions=[(NODES[1], 'PASSED'), (NODES[1], 'FAILED'), (NODES[1], 'PASSED')])
    fixed = run(tmp_path, 'fixed', 30, {NODES[0]: 'PASSED', NODES[4]: 'NOT_RUN'})
    outcomes = qs.merge([fixed, first, repeated])
    assert outcomes[NODES[0]].status is Status.PASSED and outcomes[NODES[0]].tries == 2
    assert [s for _, s in outcomes[NODES[0]].history] == [Status.FAILED, Status.PASSED]
    assert outcomes[NODES[1]].status is Status.FAILED and outcomes[NODES[1]].unstable
    assert outcomes[NODES[4]].status is Status.PASSED and outcomes[NODES[4]].entry.id == 'first'


def test_recent_skip_is_kept_and_remembers_the_earlier_verdict(tmp_path):
    outcomes = qs.merge([run(tmp_path, 'first', 10, {NODES[0]: 'PASSED'}),
                         run(tmp_path, 'later', 20, {NODES[0]: 'SKIPPED'})])
    assert outcomes[NODES[0]].status is Status.SKIPPED and outcomes[NODES[0]].was is Status.PASSED


def test_tickets_go_up_to_parents_and_are_indexed(tmp_path):
    _, q = qualification(tmp_path)
    tracker = qs.Tracker(q)
    tracker.update([run(tmp_path, 'a', 10, {NODES[0]: 'FAILED', NODES[2]: 'FAILED'})])
    board = qs.build_board(NODES, tracker)
    assert qs.ticket_keys('card-1, https://jira.example/browse/CARD-2 and CARD-1') == ['CARD-1', 'CARD-2']
    qs.link_ticket(q, ['test:tests/test_atr.py::test_cold', 'case:' + NODES[2]], 'CARD-7')
    qs.link_ticket(q, ['test:tests/test_atr.py::test_cold'], 'CARD-7')  # Pas de doublon.
    q.notes['group:tests / test_apdu.py'] = {'jira': 'https://jira.example/browse/CARD-9', 'comment': ''}
    assert q.notes['test:tests/test_atr.py::test_cold']['jira'] == 'CARD-7'
    qs.annotate_tickets(board, q.notes)
    root = board.nodes['group:tests']
    assert root.own_tickets == [] and root.child_tickets == ['CARD-7', 'CARD-9']
    apdu = board.nodes['group:tests / test_apdu.py']
    assert apdu.own_tickets == ['CARD-9'] and apdu.child_tickets == ['CARD-7']
    index = qs.ticket_index(board)
    assert [node.key for node in index['CARD-7']] == ['test:tests/test_atr.py::test_cold', 'case:' + NODES[2]]
    assert qs.ticket_urls([q.notes]) == {'CARD-9': 'https://jira.example/browse/CARD-9'}
    assert qs.known_tickets([q]) == ['CARD-7', 'CARD-9']
    qs.unlink_tickets(q, ['test:tests/test_atr.py::test_cold'])
    assert 'test:tests/test_atr.py::test_cold' not in q.notes


def test_free_text_tickets_are_offered_again_and_not_doubled(tmp_path):
    _, q = qualification(tmp_path)
    q.notes['test:a'] = {'jira': '1423', 'comment': ''}
    q.notes['test:b'] = {'jira': 'voir Paul; 1423', 'comment': ''}
    q.notes['test:c'] = {'jira': 'https://jira.example/browse/CARD-9', 'comment': ''}
    assert qs.known_tickets([q]) == ['1423', 'voir Paul', 'CARD-9']
    qs.link_ticket(q, ['test:a', 'test:d'], '1423')
    assert q.notes['test:a']['jira'] == '1423' and q.notes['test:d']['jira'] == '1423'
    qs.link_ticket(q, ['test:c'], 'card-9')  # Deja present sous forme de lien.
    assert q.notes['test:c']['jira'] == 'https://jira.example/browse/CARD-9'


def test_free_text_tickets_reach_parents_and_the_excel_jira_sheet(tmp_path):
    from openpyxl import load_workbook
    from runner.domain.qualification_export import export_xlsx
    _, q = qualification(tmp_path)
    tracker = qs.Tracker(q)
    entries = [run(tmp_path, 'a', 10, {NODES[0]: 'FAILED', NODES[1]: 'PASSED'})]
    tracker.update(entries)
    board = qs.build_board(NODES, tracker)
    q.notes['test:tests/test_atr.py::test_cold'] = {'jira': 'jira22', 'comment': 'seen'}
    q.notes['group:tests / test_cl.py'] = {'jira': 'jira45', 'comment': ''}
    qs.annotate_tickets(board, q.notes)
    assert board.nodes['group:tests / test_atr.py'].child_tickets == ['jira22']
    destination = tmp_path / 'export.xlsx'
    export_xlsx(destination, q, board, {r: tracker.runs(entries, r) for r in q.readers})
    jira = [row[:3] for row in load_workbook(destination)['Jira'].iter_rows(min_row=7, values_only=True) if row[0]]
    assert jira == [('jira22', '1 row', None), ('tests / test_atr.py / test_cold', 'Test', 'FAILED'),
                    ('jira45', '1 row', None), ('tests / test_cl.py', 'File', 'not run')]
