"""Rapport de qualification dans la vraie fenetre : dialogue, thread et mise a jour."""
from pathlib import Path

from PySide6.QtCore import QModelIndex, Qt
from PySide6.QtWidgets import QDialog
from openpyxl import load_workbook

from runner.domain import qualification_report as q
from runner.domain.history import RunEntry
from runner.tests.test_tree_result_history import window, NODES
from runner.ui.qualification_dialog import DATE, GIVES, YAML, QualificationDialog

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


def test_dialog_shows_what_each_run_gives_and_starts_from_a_run(window, qtbot):
    archive(window, 'old', 10, {n: 'PASSED' for n in NODES})
    archive(window, 'other-yaml', 15, {n: 'FAILED' for n in NODES}, config='log: prod\n')
    archive(window, 'new', 20, {NODES[0]: 'FAILED', NODES[1]: 'PASSED'})
    view = dialog(window)
    qtbot.addWidget(view)
    rows = {entry.id: item for entry, item in view.items()}
    assert list(rows) == ['new', 'other-yaml', 'old']  # Plus recent d'abord.
    assert rows['other-yaml'].checkState(DATE) == Qt.Unchecked and rows['other-yaml'].text(YAML) == 'Other YAML'
    assert rows['new'].text(GIVES) == '2 cases' and rows['old'].text(GIVES) == '1 case'
    card = view.cards['Reader A']
    assert card.percent.text() == '100 %' and view.delta.isHidden()
    assert 'not run' in card.legend.text() and '3 runs' not in card.legend.text()
    view.tree.setCurrentItem(rows['new'])
    view.start_from_selected()
    assert rows['old'].checkState(DATE) == Qt.Unchecked and rows['old'].text(GIVES) == '—'
    assert rows['other-yaml'].checkState(DATE) == Qt.Unchecked
    assert [entry.id for entry in view.selected_runs()] == ['new']
    # L'effet du clic se lit sur la carte, dans l'ecart et dans le tableau des groupes.
    assert card.percent.text() == '66 %' and view.delta.text() == '-1 tests on Reader A'
    assert '1 not run' in card.legend.text()
    assert view.groups.item(0, 2).text() == '1 failed · 2/3 run'
    rows['old'].setCheckState(DATE, Qt.Checked)
    assert card.percent.text() == '100 %' and view.delta.text() == '+1 tests on Reader A'
    assert view.summary.text() == 'Reader A 100 %'


def test_update_keeps_excluded_runs_unchecked_and_proposes_new_ones(window, qtbot):
    for run_id, offset in (('kept', 10), ('excluded', 20), ('newer', 30)):
        archive(window, run_id, offset, {NODES[0]: 'PASSED'})
    view = dialog(window, included={'Reader A': ('kept',)}, known={'Reader A': ('kept', 'excluded')}, update=True)
    qtbot.addWidget(view)
    states = {entry.id: item.checkState(DATE) for entry, item in view.items()}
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


def test_each_reader_keeps_its_selection_and_shows_its_coverage(window, qtbot):
    archive(window, 'a-old', 10, {n: 'PASSED' for n in NODES})
    archive(window, 'a-new', 20, {NODES[0]: 'PASSED'})
    archive(window, 'b-run', 30, {NODES[0]: 'FAILED', NODES[1]: 'PASSED'}, reader='Reader B')
    view = dialog(window, readers=('Reader A', 'Reader B'), checked=('Reader A', 'Reader B'))
    qtbot.addWidget(view)
    cards = view.cards
    assert cards['Reader A'].percent.text() == '100 %' and cards['Reader B'].percent.text() == '66 %'
    assert '2 runs' in cards['Reader A'].legend.text() and '1 failed' in cards['Reader B'].legend.text()
    assert [view.groups.horizontalHeaderItem(c).text() for c in range(view.groups.columnCount())] == [
        'Group', 'Functions', 'Reader A', 'Reader B']
    assert (view.groups.item(0, 2).text(), view.groups.item(0, 3).text()) == ('done', '1 failed · 2/3 run')
    # Point de depart sur A, puis passage a B et retour : la selection de A tient.
    view.tree.setCurrentItem(view.tree.topLevelItem(0))
    view.start_from_selected()
    assert cards['Reader A'].percent.text() == '33 %'
    qtbot.mouseClick(cards['Reader B'], Qt.LeftButton)
    assert view.current == 'Reader B' and [entry.id for entry, _ in view.items()] == ['b-run']
    qtbot.mouseClick(cards['Reader A'], Qt.LeftButton)
    assert [entry.id for entry in view.selected_runs()] == ['a-new'] and cards['Reader A'].percent.text() == '33 %'
    assert {reader: [e.id for e in runs] for reader, runs in view.selection().items()} == {
        'Reader A': ['a-new'], 'Reader B': ['b-run']}
    assert view.summary.text() == 'Reader A 33 % · Reader B 66 %'
    cards['Reader B'].include.setChecked(False)
    assert view.selected_readers() == ('Reader A',) and view.groups.columnCount() == 3


def test_report_with_two_readers_from_the_tree_menu(window, qtbot, tmp_path, monkeypatch):
    archive(window, 'run', 10, {NODES[0]: 'PASSED', NODES[1]: 'PASSED'})
    archive(window, 'run', 10, {NODES[0]: 'PASSED', NODES[1]: 'FAILED'}, reader='Reader B')
    def accept(self):
        for card in self.cards.values():
            card.include.setChecked(True)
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
