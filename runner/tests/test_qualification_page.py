"""Page Qualification dans la vraie fenetre : alimentation, filtres, notes, actions."""
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QDialog, QMessageBox

from runner.domain.history import RunEntry
from runner.domain.models import Reader
from runner.tests.test_tree_result_history import window, NODES
from runner.ui.qualification_page import NewQualificationDialog, QualificationPage, RunsDialog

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
    assert page.detail_title.text() == 'test_pin' and 'FAILED' in page.detail_body.text()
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
        self.since.setDate(self.since.date().addYears(-5))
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
