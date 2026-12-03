"""Rapport de qualification dans la vraie fenetre : dialogue, thread et mise a jour."""
from pathlib import Path

from PySide6.QtCore import QModelIndex, Qt
from PySide6.QtWidgets import QDialog
from openpyxl import load_workbook

from runner.domain import qualification_report as q
from runner.domain.history import RunEntry
from runner.tests.test_tree_result_history import window, NODES
from runner.ui.qualification_dialog import QualificationDialog
from runner.ui.qualification_sources import QualificationRunsDialog

T0 = 1_763_000_000


def archive(window, run_id, offset, statuses, reader='Reader A', config=None):
    # Par defaut, le YAML courant du workspace de test, comme un vrai run.
    text = Path(window.workspace.config_path).read_text(encoding='utf-8-sig') if config is None else config
    entry = RunEntry(run_id, T0 + offset, window.workspace.path, reader=reader, run_name=run_id,
                     test_statuses=statuses, replay_profile={'configuration_name': 'config.yaml',
                                                             'configuration_text': text})
    window.history.add(entry)
    return entry


def dialog(window, **extra):
    options = dict(entries=window.history.entries(), workspace=window.workspace.path,
                   yaml=window.tree_results.exporter.environment(window), nodeids=NODES,
                   readers=('Reader A',), checked=('Reader A',), current='Reader A')
    options.update(extra)
    return QualificationDialog(window, **options)


def test_actions_are_in_both_tree_menus(window):
    actions = (window.tree_results.qualification_action, window.tree_results.update_qualification_action)
    window.tree_tools.populate_menu()
    context = window._tree_context_menu(QModelIndex()).actions()
    for action in actions:
        assert action in window.tree_tools.menu.actions() and action in context
        assert action.isEnabled()
    window.profile_tree_button.setChecked(True)
    assert not any(action.isEnabled() for action in actions)


def test_global_runs_picker_shows_yaml_and_keeps_only_the_chosen_version(window, qtbot):
    archive(window, 'old', 10, {n: 'PASSED' for n in NODES})
    archive(window, 'other-yaml', 15, {n: 'FAILED' for n in NODES}, config='log: prod\n')
    archive(window, 'new', 20, {NODES[0]: 'FAILED', NODES[1]: 'PASSED'})
    view = dialog(window)
    qtbot.addWidget(view)
    picker = QualificationRunsDialog(view)
    qtbot.addWidget(picker)
    rows = {entry.id: item for entry, item, _ in picker.rows}
    assert list(rows) == ['new', 'other-yaml', 'old']
    assert rows['other-yaml'].checkState(0) == Qt.Unchecked
    assert rows['other-yaml'].isHidden()
    assert rows['other-yaml'].text(4) == 'Other YAML'
    assert view.cards['Reader A'].coverage == 100
    picker.tree.setCurrentItem(rows['new'])
    picker.start_from_selected()
    view.set_runs(picker.selected())
    assert [entry.id for entry in view.selected_runs()] == ['new']
    assert view.cards['Reader A'].coverage == 66
    assert view.status_buttons['not_run'].text() == 'Not run 1'
    assert view.stats['Reader A'].groups[0].label == '1 failed · 2/3 run'
    rows['old'].setCheckState(0, Qt.Checked)
    view.set_runs(picker.selected())
    assert view.cards['Reader A'].coverage == 100
    assert view.summary.text() == 'Reader A 100 %'


def test_update_keeps_excluded_runs_unchecked_and_proposes_new_ones(window, qtbot):
    for run_id, offset in (('kept', 10), ('excluded', 20), ('newer', 30)):
        archive(window, run_id, offset, {NODES[0]: 'PASSED'})
    view = dialog(window, included={'Reader A': ('kept',)}, known={'Reader A': ('kept', 'excluded')}, update=True)
    qtbot.addWidget(view)
    picker = QualificationRunsDialog(view)
    qtbot.addWidget(picker)
    states = {entry.id: item.checkState(0) for entry, item, _ in picker.rows}
    assert states == {'newer': Qt.Checked, 'excluded': Qt.Unchecked, 'kept': Qt.Checked}


def test_create_then_update_report_in_background(window, qtbot, tmp_path, monkeypatch):
    archive(window, 'ATR', 10, {NODES[0]: 'PASSED', NODES[1]: 'FAILED'})
    destination = tmp_path / 'report.xlsx'
    monkeypatch.setattr(QualificationDialog, 'exec', lambda self: (self.version.setText('FW 2.1'), QDialog.Accepted)[1])
    monkeypatch.setattr('runner.ui.tree_results_export.QFileDialog.getSaveFileName', lambda *_: (str(tmp_path / 'report'), ''))
    exporter = window.tree_results.exporter
    opened = []
    monkeypatch.setattr(exporter, 'offer_open', lambda *args: opened.append(args))
    window.tree_results.qualification_action.trigger()
    qtbot.waitUntil(lambda: exporter.worker is None, timeout=30000)
    assert opened and opened[-1][1].startswith('Reader A: coverage 66 %')
    assert window.status_label.text() == 'Qualification report saved'
    assert window.settings.value(exporter.report_key(window)) == str(destination)
    book = load_workbook(destination)
    ws = book['Results']
    pin = next(r for r in range(q.FIRST, ws.max_row + 1) if ws.cell(r, len(q.COLUMNS)).value == 'test:' + NODES[1])
    ws.cell(pin, q.COLUMNS.index('Jira ticket') + 1).value = 'CARD-7'
    book.save(destination)

    archive(window, 'Rerun', 20, {NODES[1]: 'PASSED', NODES[2]: 'PASSED'})
    monkeypatch.setattr('runner.ui.tree_results_export.QFileDialog.getOpenFileName', lambda *_: (str(destination), ''))
    window.tree_results.update_qualification_action.trigger()
    qtbot.waitUntil(lambda: exporter.worker is None, timeout=30000)
    assert opened[-1][1].startswith('Reader A: coverage 100 %')
    info = q.read_report(destination)
    assert info.version == 'FW 2.1' and set(info.included['Reader A']) == {'ATR', 'Rerun'}
    rows = list(load_workbook(destination)['Results'].iter_rows(min_row=q.FIRST, values_only=True))
    pin = next(row for row in rows if row[-1] == 'test:' + NODES[1])
    assert pin[1] == 'PASSED' and pin[q.COLUMNS.index('Jira ticket')] == 'CARD-7'


def test_update_rejects_a_report_from_another_project(window, qtbot, tmp_path, monkeypatch):
    archive(window, 'ATR', 10, {NODES[0]: 'PASSED'})
    other = tmp_path / 'other.xlsx'
    entry = RunEntry('x', T0, str(tmp_path / 'elsewhere'), reader='Reader A', test_statuses={NODES[0]: 'PASSED'},
                     replay_profile={'configuration_name': ''})
    q.write_report(other, workspace=str(tmp_path / 'elsewhere'), yaml='', readers=('Reader A',),
                   version='1', nodeids=NODES, runs={'Reader A': [entry]})
    warnings = []
    monkeypatch.setattr('runner.ui.tree_results_export.QFileDialog.getOpenFileName', lambda *_: (str(other), ''))
    monkeypatch.setattr('runner.ui.tree_results_export.QMessageBox.warning', lambda *args: warnings.append(args))
    window.tree_results.update_qualification_action.trigger()
    assert 'another project' in warnings[0][-1] and window.tree_results.exporter.worker is None


def test_update_can_add_configured_reader_without_any_run(window, monkeypatch):
    from dataclasses import replace
    from runner.domain.models import Reader
    archive(window, 'one', 10, {NODES[0]: 'PASSED'})
    window.workspace = replace(window.workspace, reader_override=(Reader('New empty reader', 0),))
    info = q.ReportInfo(window.workspace.path, window.tree_results.exporter.environment(window),
                        ('Reader A',), 'FW 2.1', {'Reader A': ('one',)}, {'Reader A': ('one',)})
    monkeypatch.setattr(q, 'read_report', lambda *_: info)
    monkeypatch.setattr('runner.ui.tree_results_export.QFileDialog.getOpenFileName', lambda *_: ('report.xlsx', ''))
    def inspect(view):
        assert view.reader_names == ['Reader A', 'New empty reader']
        assert view.eligible['New empty reader'] == ()
        return QDialog.Rejected
    monkeypatch.setattr(QualificationDialog, 'exec', inspect)
    window.tree_results.exporter.open_qualification(window, update=True)


def test_each_reader_keeps_its_selection_and_shows_its_coverage(window, qtbot):
    archive(window, 'a-old', 10, {n: 'PASSED' for n in NODES})
    archive(window, 'a-new', 20, {NODES[0]: 'PASSED'})
    archive(window, 'b-run', 30, {NODES[0]: 'FAILED', NODES[1]: 'PASSED'}, reader='Reader B')
    view = dialog(window, readers=('Reader A', 'Reader B'), checked=('Reader A', 'Reader B'))
    qtbot.addWidget(view)
    cards = view.cards
    assert cards['Reader A'].coverage == 100 and cards['Reader B'].coverage == 66
    assert '2 included runs' in cards['Reader A'].button.toolTip()
    assert '1 FAILED' in cards['Reader B'].button.toolTip()
    assert view.result_model.readers == ('Reader A', 'Reader B')
    view.set_runs({'Reader A': {'a-new'}, 'Reader B': {'b-run'}})
    assert cards['Reader A'].coverage == 33
    qtbot.mouseClick(cards['Reader B'].button, Qt.LeftButton)
    assert view.current == 'Reader B'
    qtbot.mouseClick(cards['Reader A'].button, Qt.LeftButton)
    assert [entry.id for entry in view.selected_runs()] == ['a-new']
    assert {reader: [e.id for e in runs] for reader, runs in view.selection().items()} == {
        'Reader A': ['a-new'], 'Reader B': ['b-run']}
    assert view.summary.text() == 'Reader A 33 % · Reader B 66 %'
    view._reader_included('Reader B', False)
    assert view.selected_readers() == ('Reader A',)
    assert view.result_model.readers == ('Reader A',)


def test_report_with_two_readers_from_the_tree_menu(window, qtbot, tmp_path, monkeypatch):
    archive(window, 'run', 10, {NODES[0]: 'PASSED', NODES[1]: 'PASSED'})
    archive(window, 'run', 10, {NODES[0]: 'PASSED', NODES[1]: 'FAILED'}, reader='Reader B')
    def accept(self):
        for card in self.cards.values():
            card.active = True
        return QDialog.Accepted
    monkeypatch.setattr(QualificationDialog, 'exec', accept)
    destination = tmp_path / 'two.xlsx'
    monkeypatch.setattr('runner.ui.tree_results_export.QFileDialog.getSaveFileName', lambda *_: (str(destination), ''))
    exporter = window.tree_results.exporter
    opened = []
    monkeypatch.setattr(exporter, 'offer_open', lambda *args: opened.append(args))
    window.tree_results.qualification_action.trigger()
    qtbot.waitUntil(lambda: exporter.worker is None, timeout=30000)
    assert opened[-1][1].splitlines() == [
        'Reader B: coverage 66 % · 3 tests · 2 complete · 0 partial · 1 not run yet',
        'Reader A: coverage 66 % · 3 tests · 2 complete · 0 partial · 1 not run yet']
    headers = [cell.value for cell in load_workbook(destination)['Results'][q.HEADER]]
    assert headers[1:4] == ['Verdict · Reader B', 'Verdict · Reader A', 'Reader differences']
