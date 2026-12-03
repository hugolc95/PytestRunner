"""Lecture des resultats et reprise exacte, sans lancer les tests physiques."""
from dataclasses import replace
from pathlib import Path
import json

import pytest

import yaml
from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import QDialogButtonBox

from runner.domain import qualification_report as q
from runner.domain.execution import Collection
from runner.domain.history import RunEntry
from runner.domain.models import Reader, Status
from runner.domain.qualification_analysis import QualificationIndex
from runner.tests.test_tree_result_history import window
from runner.tests.test_qualification_report_ui import archive
from runner.ui.qualification_dialog import QualificationDialog
from runner.ui import tokens as t


NODES = ['tests/crypto/test_hmac.py::TestCrypto::test_hmac[a]',
         'tests/crypto/test_hmac.py::TestCrypto::test_hmac[b]',
         'tests/crypto/test_hmac.py::TestCrypto::test_hmac[c]',
         'tests/crypto/test_rsa.py::test_rsa', 'tests/access/test_pin.py::test_pin']


def build(window, qtbot):
    window.workspace = replace(window.workspace, reader_override=(Reader('Reader A', 0), Reader('Reader B', 1)))
    window._on_collected(Collection(tuple(NODES)))
    archive(window, 'old', 10, {NODES[0]: 'FAILED', NODES[1]: 'PASSED', NODES[4]: 'PASSED'})
    archive(window, 'new', 20, {NODES[0]: 'PASSED', NODES[3]: 'ERROR'})
    archive(window, 'b', 30, {NODES[0]: 'FAILED'}, reader='Reader B')
    view = QualificationDialog(window, entries=window.history.entries(), workspace=window.workspace.path,
        yaml=window.tree_results.exporter.environment(window), nodeids=NODES, readers=['Reader A', 'Reader B'],
        checked=['Reader A', 'Reader B'], current='Reader A')
    qtbot.addWidget(view)
    view.show()
    return view


def test_status_filters_use_exact_cases_and_never_change_report_runs(window, qtbot):
    view = build(window, qtbot)
    selected_runs = view.selection()
    assert set(view.rerun_nodeids()) == {NODES[2], NODES[3]}
    assert view.status_buttons['passed'].text() == 'Passed 3'
    assert view.status_buttons['not_run'].text() == 'Not run 1'
    assert any('partial' in group.label for group in view.stats['Reader A'].groups)
    qtbot.mouseClick(view.status_buttons['not_run'], Qt.LeftButton)
    assert view.result_model.matching == {NODES[2]}
    assert view.rerun_nodeids() == (NODES[2],)
    assert view.selection() == selected_runs
    # Un seul cas manquant ne recochera pas les parametres a et b.
    node = view.result_model.leaves[NODES[2]].parent
    view.result_model.setData(view.result_model.index_for(node), Qt.Checked, Qt.CheckStateRole)
    view.set_result_filter('passed')
    assert view.rerun_nodeids() == (NODES[2],)  # La selection explicite reste prioritaire.
    view.result_model.check_displayed(False)
    assert set(view.rerun_nodeids()) == {NODES[0], NODES[1], NODES[4]}
    assert not any(n.row.kind.name == 'CLASS' for n in view.result_model.nodes.values())
    view.show_reader('Reader B')
    assert not view.result_model.checked
    assert view.status_buttons['failed'].text() == 'Failed 1'
    assert view.status_buttons['not_run'].text() == 'Not run 4'


def test_search_and_run_changes_refresh_results_without_losing_filter(window, qtbot):
    view = build(window, qtbot)
    view.result_view.collapseAll()
    view.check_all(False)
    view.check_all(True)
    assert not view.result_view.isExpanded(view.result_proxy.index(0, 0))
    view.set_result_filter('not_run')
    view.search_results.setText('hmac[c]')
    qtbot.waitUntil(lambda: view.result_model.matching == {NODES[2]})
    view.search_results.clear()
    view.set_result_filter('failed')
    assert not view.result_model.matching  # L'echec ancien a ete remplace par un succes.
    newest = next(item for e, item in view.items() if e.id == 'new')
    newest.setCheckState(0, Qt.Unchecked)
    assert view.result_model.matching == {NODES[0]}
    assert view.rerun_nodeids() == (NODES[0],)
    root = view.result_model.index(0, 1)
    assert view.result_model.data(root) == 'FAILED'  # L'erreur masquee ne colore pas le groupe filtre.
    view.search_results.setText('no-such-test')
    view.prepare_rerun()  # Un clic rapide doit attendre la derniere recherche.
    assert not view.rerun_request and not view.result_model.matching


def test_preparing_returns_a_draft_request_instead_of_accepting_an_export(window, qtbot):
    view = build(window, qtbot)
    view.prepare_rerun()
    qtbot.waitUntil(lambda: view.rerun_request is not None, timeout=10000)
    assert view.result() == view.PREPARE_RERUN
    assert len(view.rerun_request) == 1
    draft = view.rerun_request[0]
    assert draft.reader == 'Reader A' and draft.nodeids == (NODES[2], NODES[3])
    assert q.fingerprint(draft.configuration_text) == view.yaml
    assert not window.service.busy


def test_reader_without_selected_runs_is_exported_as_missing(window, qtbot):
    view = build(window, qtbot)
    view.show_reader('Reader B')
    view.check_all(False)
    assert view.stats['Reader B'].cover.percent == 0
    assert view.buttons.button(QDialogButtonBox.Ok).isEnabled()
    assert 'included in the report as not run' in view.summary.text()
    assert set(view.rerun_nodeids()) == set(NODES)


def test_new_draft_keeps_original_checkboxes_and_imports_archived_yaml(window, qtbot, monkeypatch):
    view = build(window, qtbot)
    Path(window.workspace.config_path).write_text('PROTOCOL: T0\n', encoding='utf-8')
    entry = archive(window, 'source', 40, {NODES[0]: 'FAILED'})
    index = QualificationIndex(NODES, [entry], window.workspace.path, ['Reader A'])
    analysis = index.analyze('Reader A', {'source'})
    drafts = index.rerun_drafts('Reader A', analysis, [NODES[0]], q.fingerprint('PROTOCOL: T0\n'), [entry])
    window.model.set_checked_nodeids([NODES[4]])
    original_config = Path(window.workspace.config_path)
    original_config.write_text('PROTOCOL: T1\n', encoding='utf-8')
    count = len(window.run_tabs.entries)
    failures = []
    monkeypatch.setattr('runner.ui.tree_results_export.QMessageBox.warning', lambda *args: failures.append(args))
    def forbidden(*args, **kwargs):
        raise AssertionError('Preparing a draft must never start pytest')
    monkeypatch.setattr(type(window.service), 'start', forbidden)
    exporter = window.tree_results.exporter
    exporter.prepare_qualification_runs(window, drafts, 'FW 2.1')
    qtbot.waitUntil(lambda: not exporter._preparing_reruns, timeout=10000)
    assert not failures
    assert len(window.run_tabs.entries) == count + 1
    context = window.run_tabs.current.context
    assert context is not window and context.model.checked_nodeids() == [NODES[0]]
    assert window.model.checked_nodeids() == [NODES[4]]
    assert [r.name for r in context._readers_to_run()] == ['Reader A']
    assert yaml.safe_load(Path(context.workspace.config_path).read_text())['PROTOCOL'] == 'T0'
    assert yaml.safe_load(original_config.read_text())['PROTOCOL'] == 'T1'
    assert context.workspace.config_path != window.workspace.config_path
    assert not context.service.busy and not window.run_tabs.queue
    # Une nouvelle collecte garde le lecteur de reprise sans toucher au YAML.
    monkeypatch.setattr(context, '_require_interpreter', lambda: '')
    context.load_workspace()
    assert [r.name for r in context._readers_to_run()] == ['Reader A']
    assert yaml.safe_load(Path(context.workspace.config_path).read_text())['PROTOCOL'] == 'T0'
    window.run_tabs.save_sessions()
    saved = json.loads(window.settings.value('runs/session'))
    assert saved[-1]['reader_override'] == ['Reader A', 'Reader B']
    assert saved[-1]['readers'] == [0]
    from runner.ui.main_window import MainWindow
    window.close()
    reopened = MainWindow()
    qtbot.addWidget(reopened)
    reopened.show()
    try:
        qtbot.waitUntil(lambda: len(reopened.run_tabs.entries) == count + 1, timeout=10000)
        restored = reopened.run_tabs.current.context
        assert restored.model.checked_nodeids() == [NODES[0]]
        assert [r.name for r in restored._readers_to_run()] == ['Reader A']
        assert yaml.safe_load(Path(restored.workspace.config_path).read_text())['PROTOCOL'] == 'T0'
    finally:
        reopened.close()


def test_repeated_cases_with_different_group_yaml_create_separate_drafts(tmp_path):
    text = 'PROTOCOL: T0\nLOG_LEVEL: INFO\n'
    entry = RunEntry('run', 1763000000, str(tmp_path), reader='A',
        test_statuses={NODES[0]: 'FAILED', NODES[1]: 'NOT_RUN'},
        replay_profile={'configuration_name': 'config.yaml', 'configuration_text': text,
                        'sequence': [NODES[0], NODES[1]],
                        'step_overrides': [{}, {'PROTOCOL': 'T1'}]})
    index = QualificationIndex(NODES, [entry], str(tmp_path), ['A'])
    analysis = index.analyze('A', {'run'})
    drafts = index.rerun_drafts('A', analysis, NODES[:2], q.fingerprint(text), [entry])
    assert [(d.nodeids, yaml.safe_load(d.configuration_text)['PROTOCOL']) for d in drafts] == [
        ((NODES[0],), 'T0'), ((NODES[1],), 'T1')]


def test_too_many_configurations_are_rejected_before_creating_tabs(tmp_path):
    nodes = [f'tests/test_crypto.py::test_hmac[{i}]' for i in range(6)]
    entry = RunEntry('run', 1763000000, str(tmp_path), reader='A',
        test_statuses=dict.fromkeys(nodes, 'FAILED'),
        replay_profile={'configuration_name': 'config.yaml', 'configuration_text': 'PROTOCOL: T0\n',
                        'sequence': nodes, 'step_overrides': [{'size': i} for i in range(6)]})
    index = QualificationIndex(nodes, [entry], str(tmp_path), ['A'])
    with pytest.raises(ValueError, match='more than four'):
        index.rerun_drafts('A', index.analyze('A', {'run'}), nodes,
                          q.fingerprint('PROTOCOL: T0\n'), [entry])


def test_30000_case_results_can_be_filtered_selected_and_prepared(qtbot, tmp_path):
    nodes = [f'tests/group_{i//1000}/test_crypto.py::test_hmac_{i//3}[case-{i%3}]' for i in range(30000)]
    text = 'PROTOCOL: T0\n'
    entries = [RunEntry(f'part-{part}', 1763000000 + part, str(tmp_path), reader=reader,
                        test_statuses={n: ('FAILED' if i % 333 == 0 else 'PASSED')
                                       for i, n in enumerate(nodes[part*7500:(part+1)*7500])},
                        replay_profile={'configuration_name': 'config.yaml', 'configuration_text': text})
               for reader in ['A', 'B'] for part in range(3 if reader == 'A' else 4)]
    view = QualificationDialog(None, entries=entries, workspace=str(tmp_path), yaml=q.fingerprint(text),
                               nodeids=nodes, readers=['A', 'B'], checked=['A', 'B'], current='A')
    qtbot.addWidget(view)
    view.show()
    timer = QTimer(view)
    ticks = []
    timer.timeout.connect(lambda: ticks.append(True))
    timer.start(5)
    qtbot.waitUntil(lambda: view.analysis_ready, timeout=30000)
    assert ticks and view.status_buttons['not_run'].text() == 'Not run 7500'
    view.set_result_filter('failed')
    failed = set(view.result_model.matching)
    assert len(failed) == 69
    view.result_model.check_displayed()
    assert set(view.rerun_nodeids()) == failed
    view.prepare_rerun()
    qtbot.waitUntil(lambda: view.rerun_request is not None, timeout=30000)
    assert len(view.rerun_request) == 1
    assert set(view.rerun_request[0].nodeids) == failed
    assert view.rerun_request[0].reader == 'A'


def test_plain_and_parameterized_occurrences_remain_selectable(qtbot, tmp_path):
    nodes = ['tests/test_crypto.py::test_hmac', 'tests/test_crypto.py::test_hmac[a]']
    entry = RunEntry('run', 1763000000, str(tmp_path), reader='A',
                     test_statuses={nodes[0]: 'FAILED', nodes[1]: 'PASSED'})
    view = QualificationDialog(None, entries=[entry], workspace=str(tmp_path), yaml='',
                               nodeids=nodes, readers=['A'], checked=['A'])
    qtbot.addWidget(view)
    assert view.result_model.matching == set(nodes)
    view.set_result_filter('failed')
    assert view.rerun_nodeids() == (nodes[0],)
    view.set_result_filter('passed')
    assert view.rerun_nodeids() == (nodes[1],)


def test_error_and_failed_stay_separate_in_cards_groups_filters_and_case_counts(qtbot, tmp_path):
    entry = RunEntry('run', 1763000000, str(tmp_path), reader='A',
        test_statuses={NODES[0]: 'PASSED', NODES[1]: 'FAILED', NODES[3]: 'ERROR', NODES[4]: 'PASSED'})
    view = QualificationDialog(None, entries=[entry], workspace=str(tmp_path), yaml='',
                               nodeids=NODES, readers=['A'], checked=['A'])
    qtbot.addWidget(view)
    legend = view.cards['A'].legend.text()
    assert '1 failed' in legend and '1 error' in legend
    assert 'failed / error' not in legend
    assert view.cards['A'].bar.parts[1] == (1 / 5, t.status_color(Status.FAILED))
    assert view.cards['A'].bar.parts[2] == (1 / 5, t.status_color(Status.ERROR))
    assert '5 cases · 3 functions' in view.coverage_label.text()
    group = next(g for g in view.stats['A'].groups if 'crypto' in g.name)
    assert group.failed == 1 and group.errors == 1
    assert '1 failed' in group.label and '1 error' in group.label
    row = next(r for r in range(view.groups.rowCount()) if 'crypto' in view.groups.item(r, 0).text())
    assert view.groups.item(row, 2).foreground().color().name() == t.status_color(Status.ERROR)
    assert set(view.rerun_nodeids()) == {NODES[1], NODES[2], NODES[3]}
    assert 'error' in view.rerun_button.text()
    view.set_result_filter('error')
    assert view.rerun_nodeids() == (NODES[3],)
    view.set_result_filter('failed')
    assert view.rerun_nodeids() == (NODES[1],)


def test_excel_reader_totals_count_cases_and_group_errors_have_their_own_column(tmp_path):
    entry = RunEntry('run', 1763000000, str(tmp_path), reader='A',
        test_statuses={NODES[0]: 'PASSED', NODES[1]: 'FAILED', NODES[3]: 'ERROR', NODES[4]: 'PASSED'})
    path = tmp_path / 'report.xlsx'
    q.write_report(path, workspace=str(tmp_path), yaml='', readers=['A'], version='1',
                   nodeids=NODES, runs={'A': [entry]})
    from openpyxl import load_workbook
    book = load_workbook(path, data_only=True)
    ws = book['Summary']
    values = list(ws.iter_rows(values_only=True))
    reader = next(row for row in values if row[0] == 'A')
    assert reader[:9] == ('A', '80 %', 2, 1, 2, 1, 1, 0, 1)
    assert next(row for row in values if row[0] == 'Functions')[1] == 3
    assert next(row for row in values if row[0] == 'Cases')[1] == 5
    headers = next(row for row in values if row[0] == 'Group')
    assert headers[:7] == ('Group', 'Functions', 'PASSED', 'FAILED', 'ERROR', 'SKIPPED', q.NOT_RUN_YET)
    group = next(row for row in values if row[0] == 'tests / crypto')
    assert group[headers.index('FAILED')] == 1
    assert group[headers.index('ERROR')] == 1
    assert ws.cell(values.index(group) + 1, headers.index('ERROR') + 1).font.color.rgb == '00' + q.COLORS['ERROR'][1]
    book.close()
