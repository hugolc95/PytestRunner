"""Qualifications suivies en continu : stockage, mise a jour run par run, tableau."""
import json

import pytest

from runner.domain.history import RunEntry
from runner.domain.models import Status
from runner.domain import qualification_store as qs
from runner.domain.qualification_report import fingerprint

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
