"""Page Qualification dans la vraie fenetre : alimentation, filtres, notes, actions."""
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QDialog, QMessageBox

from runner.domain.history import RunEntry
from runner.domain.models import Reader
from runner.tests.test_tree_result_history import window, NODES
from runner.ui.qualification_page import NewQualificationDialog, QualificationPage, RunsDialog, StartDialog, short_names

T0 = 1_763_000_000


def archive(window, run_id, offset, statuses, reader='Reader A', config=None):
    text = Path(window.workspace.config_path).read_text(encoding='utf-8-sig') if config is None else config
    entry = RunEntry(run_id, T0 + offset, window.workspace.path, reader=reader, run_name=run_id,
                     test_statuses=statuses, replay_profile={'configuration_name': 'config.yaml',
                                                             'configuration_text': text})
    window.history.add(entry)
    return entry


def create(window, readers=('Reader A', 'Reader B')):
    page = window.qualification_page
    q = page.store.create(name='FW 2.1', workspace=window.workspace.path, yaml=page._current_yaml(),
                          readers=readers, since=T0)
    window._show_page('qualification')
    page.refresh()
    return page, q


def rows(page):
    """(nom, cellules) des lignes visibles, arbre entierement deplie."""
    page.view.expandAll()
    found, stack = [], [page.proxy.index(r, 0) for r in reversed(range(page.proxy.rowCount()))]
    while stack:
        index = stack.pop()
        found.append([page.proxy.index(index.row(), c, index.parent()).data() for c in range(page.proxy.columnCount())])
        stack.extend(page.proxy.index(r, 0, index) for r in reversed(range(page.proxy.rowCount(index))))
    return found


def test_page_is_in_the_sidebar_and_invites_to_create(window):
    assert 'qualification' in window.nav_buttons
    window._show_page('qualification')
    page = window.qualification_page
    assert window.pages.currentWidget() is page
    assert page.empty.isVisibleTo(page) and not page.view.isVisibleTo(page)


def test_archived_runs_feed_readers_tree_and_filters(window, qtbot):
    archive(window, 'a1', 10, {NODES[0]: 'PASSED', NODES[1]: 'FAILED'})
    archive(window, 'b1', 10, {NODES[0]: 'PASSED', NODES[1]: 'PASSED'}, reader='Reader B')
    archive(window, 'other-yaml', 20, {NODES[2]: 'PASSED'}, config='log: prod\n')
    page, q = create(window)
    assert [w.percent.text() for w in page._reader_widgets] == ['66 %', '66 %']
    assert '1 failed' in page._reader_widgets[0].legend.text()
    table = rows(page)
    assert table[0][:4] == ['test_card.py', '3', '1 failed · 66 %', '66 %']
    assert [row[0] for row in table] == ['test_card.py', 'test_read', 'test_pin', 'test_serial']
    assert table[3][2:4] == ['not run', 'not run']
    page.filter_buttons['failed'].click()
    assert [row[0] for row in rows(page)] == ['test_card.py', 'test_pin']
    page.filter_buttons['disagree'].click()
    assert [row[0] for row in rows(page)] == ['test_card.py', 'test_pin']
    page.filter_buttons['missing'].click()
    assert [row[0] for row in rows(page)] == ['test_card.py', 'test_serial']
    page.filter_buttons['all'].click()
    page.search.setText('serial')
    qtbot.waitUntil(lambda: page.proxy.text == 'serial', timeout=5000)
    assert [row[0] for row in rows(page)] == ['test_card.py', 'test_serial']
    # Un nouveau run archive met la page a jour sans action.
    archive(window, 'a2', 30, {NODES[2]: 'PASSED', NODES[1]: 'PASSED'})
    page.history_changed()
    page.search.clear()
    qtbot.waitUntil(lambda: page.proxy.text == '', timeout=5000)
    assert page._reader_widgets[0].percent.text() == '100 %'
    assert rows(page)[0][2] == 'done'


def test_notes_are_saved_as_you_type_and_shown_in_the_tree(window, qtbot):
    archive(window, 'a1', 10, {NODES[1]: 'FAILED'})
    page, q = create(window, readers=('Reader A',))
    page.view.expandAll()
    pin = page.proxy.index(1, 0, page.proxy.index(0, 0))
    page.view.setCurrentIndex(pin)
    assert page.detail_title.text() == 'test_pin' and page.detail_table.item(0, 1).text() == 'FAILED'
    assert page.detail_table.item(0, 2).text().startswith('a1 · ')
    runs = page.detail_runs
    assert [runs.topLevelItem(0).text(c) for c in (1, 2, 3)] == ['Reader A', 'a1', 'FAILED']
    qtbot.keyClicks(page.jira, 'CARD-7')
    page.comment.setPlainText('Bench timing')
    qtbot.waitUntil(lambda: page.saved.text() == 'Saved', timeout=5000)
    stored = {item.id: item for item in page.store.all()}[q.id]
    assert stored.notes['test:test_card.py::test_pin'] == {'jira': 'CARD-7', 'comment': 'Bench timing'}
    assert page.proxy.index(1, 3, page.proxy.index(0, 0)).data() == 'CARD-7'
    # Changer de ligne enregistre immediatement la saisie en cours.
    page.view.setCurrentIndex(pin)
    page.comment.setPlainText('Bench timing, retest')
    page.view.setCurrentIndex(page.proxy.index(0, 0))
    stored = {item.id: item for item in page.store.all()}[q.id]
    assert stored.notes['test:test_card.py::test_pin']['comment'] == 'Bench timing, retest'


def test_run_missing_checks_the_tests_and_starts_a_normal_run(window, qtbot, monkeypatch):
    archive(window, 'a1', 10, {NODES[0]: 'PASSED'})
    page, q = create(window, readers=('Reader A',))
    started = []
    monkeypatch.setattr(window, '_start', lambda nodeids, **_: started.append(list(nodeids)))
    monkeypatch.setattr(QMessageBox, 'question', lambda *args: QMessageBox.Yes)
    action = page.missing_button.menu().actions()[0]
    assert action.text() == 'Reader A · 2 tests'
    action.trigger()
    assert started == [NODES[1:]] and window.model.checked_nodeids() == NODES[1:]
    assert window.pages.currentWidget() is window.workspace_page


def test_new_qualification_dialog_and_excluded_runs(window, qtbot, monkeypatch):
    archive(window, 'a1', 10, {NODES[0]: 'FAILED'})
    archive(window, 'a2', 20, {NODES[0]: 'PASSED'})
    page = window.qualification_page
    window._show_page('qualification')
    def accept(self):
        self.name.setText('FW 3.0')
        # Point de depart : le plus ancien run archive, pas une date.
        assert self.start.next.isChecked() and self.start.tree.topLevelItemCount() == 2
        self.start.tree.setCurrentItem(self.start.tree.topLevelItem(1))
        assert self.start.archived.isChecked() and self.start.since() == T0 + 10
        return QDialog.Accepted
    monkeypatch.setattr(NewQualificationDialog, 'exec', accept)
    page.new_qualification()
    assert page.current.name == 'FW 3.0' and page.title.text() == 'FW 3.0'
    assert rows(page)[1][2] == 'PASSED'
    def exclude_latest(self):
        reader = self.tree.topLevelItem(0)
        reader.child(0).setCheckState(0, Qt.Unchecked)  # Le plus recent d'abord.
        return QDialog.Accepted
    monkeypatch.setattr(RunsDialog, 'exec', exclude_latest)
    page.edit_runs()
    assert rows(page)[1][2] == 'FAILED' and len(page.current.excluded) == 1


def test_long_reader_names_show_once_and_start_can_move_to_a_run(window, qtbot, monkeypatch):
    names = [f'OnmikeyCardman 3x21 Reader {i}' for i in (1, 0, 15)]
    assert short_names(names) == {names[0]: 'Reader 1', names[1]: 'Reader 0', names[2]: 'Reader 15'}
    assert short_names(['Reader A']) == {'Reader A': 'Reader A'}
    archive(window, 'old', 10, {NODES[0]: 'PASSED'}, reader=names[0])
    archive(window, 'new', 20, {NODES[1]: 'PASSED'}, reader=names[0])
    page, q = create(window, readers=tuple(names))
    assert page.model.headerData(2, Qt.Horizontal) == 'Reader 1'
    assert page.model.headerData(2, Qt.Horizontal, Qt.ToolTipRole) == names[0]
    page.view.setCurrentIndex(page.proxy.index(0, 0))
    assert [page.detail_table.item(r, 0).text() for r in range(3)] == ['Reader 1', 'Reader 0', 'Reader 15']
    assert page.detail_table.item(0, 1).text() == '66 %'
    # Deplacer le depart sur le run le plus recent ecarte l'ancien.
    def newest(self):
        self.start.tree.setCurrentItem(self.start.tree.topLevelItem(0))
        return QDialog.Accepted
    monkeypatch.setattr(StartDialog, 'exec', newest)
    page.change_start()
    assert page.current.since == T0 + 20 and page._reader_widgets[0].percent.text() == '33 %'


def test_export_excel_from_the_page_in_the_background(window, qtbot, tmp_path, monkeypatch):
    from openpyxl import load_workbook
    archive(window, 'a1', 10, {NODES[0]: 'PASSED', NODES[1]: 'FAILED'})
    page, q = create(window, readers=('Reader A',))
    assert page.export_button.isVisibleTo(page) and page.export_button.menu() is None
    destination = tmp_path / 'out' / 'export.xlsx'
    destination.parent.mkdir()
    monkeypatch.setattr('runner.ui.qualification_page.QFileDialog.getSaveFileName',
                        lambda *_: (str(destination.with_suffix('')), ''))
    opened = []
    monkeypatch.setattr(page, 'offer_open', lambda path: opened.append(path))
    page.export_button.click()
    assert page.export_button.text() == 'Exporting…' and not page.export_button.isEnabled()
    qtbot.waitUntil(lambda: page.export_worker is None, timeout=30000)
    assert opened == [destination] and page.export_button.isEnabled()
    assert load_workbook(destination).sheetnames == ['Overview', 'Jira', 'Groups', 'Sub-groups', 'Files',
                                                     'Tests', 'Parameters', 'Runs']
    assert window.settings.value(page.export_key()) == str(destination.parent)


def test_compare_two_versions_on_common_readers(window, qtbot, tmp_path, monkeypatch):
    from openpyxl import load_workbook
    archive(window, 'v1', 10, {NODES[0]: 'PASSED', NODES[1]: 'FAILED', NODES[2]: 'PASSED'})
    archive(window, 'v2', 30, {NODES[0]: 'FAILED', NODES[1]: 'PASSED'})
    page = window.qualification_page
    base = page.store.create(name='V1', workspace=window.workspace.path, yaml=page._current_yaml(),
                             readers=('Reader A', 'Reader Z'), since=T0)
    base.closed = T0 + 20
    page.store.save(base)
    current = page.store.create(name='V2', workspace=window.workspace.path, yaml=page._current_yaml(),
                                readers=('Reader A',), since=T0 + 20)
    window._show_page('qualification')
    page.refresh()
    page.list.setCurrentRow([q.id for q in page.qualifications].index(current.id))
    actions = [a for a in page.compare_button.menu().actions() if not a.isSeparator()]
    assert [a.text() for a in actions] == ['V1 · closed ' + __import__('datetime').datetime.fromtimestamp(T0 + 20).strftime('%Y-%m-%d')]
    actions[0].trigger()
    assert page.title.text() == 'V2  vs  V1' and page.compare_button.text() == 'Comparing with V1'
    assert page.compare_buttons['Regression'].isVisibleTo(page) and not page.filter_buttons['failed'].isVisibleTo(page)
    table = rows(page)
    assert table[0][2] == '1 regression +'
    assert [row[2] for row in table[1:]] == ['Regression', 'Fixed', 'Not rerun']
    assert '1 regression' in page._reader_widgets[0].legend.text()
    page.compare_buttons['Fixed'].click()
    assert [row[0] for row in rows(page)] == ['test_card.py', 'test_pin']
    page.view.setCurrentIndex(page.proxy.index(0, 0, page.proxy.index(0, 0)))
    assert page.detail_table.horizontalHeaderItem(2).text() == 'V1'
    assert page.detail_table.item(0, 2).text() == 'FAILED' and page.detail_table.item(0, 3).text() == 'Fixed'
    destination = tmp_path / 'compare.xlsx'
    monkeypatch.setattr('runner.ui.qualification_page.QFileDialog.getSaveFileName', lambda *_: (str(destination), ''))
    monkeypatch.setattr(page, 'offer_open', lambda path: None)
    page.export()
    qtbot.waitUntil(lambda: page.export_worker is None, timeout=30000)
    book = load_workbook(destination)
    assert book.sheetnames == ['Overview', 'Comparison', 'Jira', 'Groups', 'Sub-groups', 'Files',
                               'Tests', 'Parameters', 'Runs']
    lines = [row for row in book['Comparison'].iter_rows(min_row=7, values_only=True) if row[0]]
    assert lines[0][:2] == ('test_card.py / test_read', 'PASSED → FAILED · Regression')
    page.compare_with(None)
    assert page.title.text() == 'V2' and page.filter_buttons['all'].isChecked()


def test_detail_says_what_a_recent_skip_hides(window, qtbot):
    archive(window, 'a1', 10, {NODES[0]: 'PASSED'})
    archive(window, 'a2', 20, {NODES[0]: 'SKIPPED'})
    page, q = create(window, readers=('Reader A',))
    page.view.expandAll()
    page.view.setCurrentIndex(page.proxy.index(0, 0, page.proxy.index(0, 0)))
    assert page.detail_table.item(0, 1).text() == 'SKIPPED'
    assert page.detail_note.text() == 'Skipped now: Reader A was PASSED before'
    assert [page.detail_runs.topLevelItem(i).text(2) for i in range(2)] == ['a2', 'a1']
    # Un groupe resume chaque run : combien de tests et quels verdicts.
    page.view.setCurrentIndex(page.proxy.index(0, 0))
    assert page.detail_runs.topLevelItem(0).text(3) == 'SKIPPED'


def test_link_a_known_ticket_to_several_rows_and_see_it_on_parents(window, qtbot):
    from PySide6.QtCore import QItemSelectionModel
    archive(window, 'a1', 10, {NODES[0]: 'FAILED', NODES[1]: 'FAILED', NODES[2]: 'PASSED'})
    page, q = create(window, readers=('Reader A',))
    page.view.expandAll()
    group = page.proxy.index(0, 0)
    jira = 3  # Name, Tests, Reader A, Jira
    page.view.setCurrentIndex(page.proxy.index(0, 0, group))
    page.jira.setText('https://jira.example/browse/CARD-12')
    page._note_edited()
    page._save_now()
    assert page.proxy.index(0, jira, group).data() == 'CARD-12'
    assert group.siblingAtColumn(jira).data() == '↳ CARD-12'  # Herite du test, en gris.
    assert page.known_tickets() == ['CARD-12']
    assert page.jira_completer.model().stringList() == ['CARD-12']
    # Selection de deux tests en echec, puis lien vers le ticket deja connu.
    selection = page.view.selectionModel()
    selection.clearSelection()
    for row in (1, 2):
        selection.select(page.proxy.index(row, 0, group), QItemSelectionModel.Select | QItemSelectionModel.Rows)
    page.link_ticket(page.selected_nodes(), 'CARD-12')
    assert [page.proxy.index(r, jira, group).data() for r in range(3)] == ['CARD-12', 'CARD-12', 'CARD-12']
    stored = {item.id: item for item in page.store.all()}[q.id]
    assert stored.notes['test:test_card.py::test_pin']['jira'] == 'CARD-12'
    page.unlink_tickets(page.selected_nodes())
    assert [page.proxy.index(r, jira, group).data() for r in range(3)] == ['CARD-12', '', '']
    page.view.setCurrentIndex(group)
    assert 'Tickets on tests below: CARD-12' in page.detail_note.text()


def test_failed_without_ticket_filter_empties_as_tickets_are_linked(window, qtbot):
    from PySide6.QtCore import QItemSelectionModel
    archive(window, 'a1', 10, {NODES[0]: 'FAILED', NODES[1]: 'FAILED', NODES[2]: 'PASSED'})
    page, q = create(window, readers=('Reader A',))
    page.current.notes['test:test_card.py::test_read'] = {'jira': 'CARD-1', 'comment': ''}
    page._show_board()
    page.filter_buttons['untriaged'].click()
    assert [row[0] for row in rows(page)] == ['test_card.py', 'test_pin']
    page.view.expandAll()
    pin = page.proxy.index(0, 0, page.proxy.index(0, 0))
    page.view.selectionModel().select(pin, QItemSelectionModel.ClearAndSelect | QItemSelectionModel.Rows)
    page.link_ticket(page.selected_nodes(), 'CARD-1')
    assert rows(page) == []
    # Un ticket pose sur le groupe couvre aussi ses tests.
    page.unlink_tickets([page.model.board.nodes['test:test_card.py::test_pin']])
    page.link_ticket([page.model.board.nodes['group:test_card.py']], 'CARD-2')
    assert rows(page) == []


def test_any_text_typed_in_jira_is_shown_on_folders_and_tests(window, qtbot):
    archive(window, 'a1', 10, {NODES[0]: 'FAILED'})
    page, q = create(window, readers=('Reader A',))
    group = page.proxy.index(0, 0)
    page.view.setCurrentIndex(group)
    qtbot.keyClicks(page.jira, '1423')
    qtbot.waitUntil(lambda: page.saved.text() == 'Saved', timeout=5000)
    # Pas une cle Jira, mais une saisie : elle s'affiche et compte comme analysee.
    assert group.siblingAtColumn(3).data() == '1423'
    assert {item.id: item for item in page.store.all()}[q.id].notes['group:test_card.py']['jira'] == '1423'
    page.filter_buttons['untriaged'].click()
    assert rows(page) == []


def test_link_menu_offers_tickets_typed_on_other_tests(window, qtbot, monkeypatch):
    from PySide6.QtCore import QItemSelectionModel
    from PySide6.QtWidgets import QMenu
    archive(window, 'a1', 10, {NODES[0]: 'FAILED', NODES[1]: 'FAILED'})
    page, q = create(window, readers=('Reader A',))
    page.view.expandAll()
    group = page.proxy.index(0, 0)
    page.view.setCurrentIndex(page.proxy.index(0, 0, group))
    qtbot.keyClicks(page.jira, '1423')
    qtbot.waitUntil(lambda: page.saved.text() == 'Saved', timeout=5000)
    assert page.jira_completer.model().stringList() == ['1423']
    pin = page.proxy.index(1, 0, group)
    page.view.selectionModel().select(pin, QItemSelectionModel.ClearAndSelect | QItemSelectionModel.Rows)
    menu = page.ticket_menu(page.selected_nodes())
    link = menu.actions()[0].menu()
    assert [action.text() for action in link.actions() if not action.isSeparator()] == ['1423', 'New ticket…']
    link.actions()[0].trigger()
    assert page.proxy.index(1, 3, group).data() == '1423'
    menu.deleteLater()
