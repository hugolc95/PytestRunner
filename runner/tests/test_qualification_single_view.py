"""Parcours utilisateur : plusieurs runs/readers et aucune perte de selection."""
from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import QDialogButtonBox

from runner.domain import qualification_report as q
from runner.domain.history import RunEntry
from runner.ui.qualification_dialog import QualificationDialog

NODES = ['tests/crypto/test_hmac.py::test_hmac[a]', 'tests/crypto/test_hmac.py::test_hmac[b]',
         'tests/access/test_pin.py::test_pin']
TEXT = 'PROTOCOL: T0\n'


def build(qtbot, tmp_path):
    entries = [RunEntry('a', 1763000000, str(tmp_path), reader='A',
                       test_statuses=dict(zip(NODES, ['FAILED', 'ERROR', 'PASSED'])),
                       replay_profile={'configuration_text': TEXT, 'configuration_name': 'config.yaml'}),
               RunEntry('b', 1763000010, str(tmp_path), reader='B',
                       test_statuses={NODES[0]: 'PASSED', NODES[1]: 'PASSED'},
                       replay_profile={'configuration_text': TEXT, 'configuration_name': 'config.yaml'}),
               RunEntry('other', 1763000020, str(tmp_path), reader='B',
                       test_statuses={NODES[2]: 'FAILED'},
                       replay_profile={'configuration_text': 'PROTOCOL: T1\n', 'configuration_name': 'config.yaml'})]
    view = QualificationDialog(None, entries=entries, workspace=str(tmp_path), nodeids=NODES,
                               yaml=q.fingerprint(TEXT), readers=['A', 'B', 'C'], checked=['A'])
    qtbot.addWidget(view)
    view.show()
    return view


def test_add_runs_applies_together_adds_readers_and_cancel_changes_nothing(qtbot, tmp_path):
    view = build(qtbot, tmp_path)
    before = view.selection()
    def cancel():
        d = view.source_dialog
        d.check_displayed(True)
        d.reject()
    QTimer.singleShot(0, cancel)
    qtbot.mouseClick(view.add_runs_button, Qt.LeftButton)
    assert view.selection() == before and view.selected_readers() == ('A',)
    def apply():
        d = view.source_dialog
        assert next(item for e, item, _ in d.rows if e.id == 'other').isHidden()
        d.reader.setCurrentIndex(2)
        d.check_displayed(True)
        assert '1 selected runs hidden' in d.count.text()
        d.accept()
    QTimer.singleShot(0, apply)
    qtbot.mouseClick(view.add_runs_button, Qt.LeftButton)
    assert view.selected_readers() == ('A', 'B')
    assert {e.id for e in view.selected_runs('B')} == {'b'}
    assert view.result_model.readers == ('A', 'B')
    assert view.stats['B'].cover.cases_run == 2
    assert view.analysis_ready


def test_add_reader_can_use_matching_runs_or_keep_every_case_not_run(qtbot, tmp_path):
    view = build(qtbot, tmp_path)
    def add():
        d = view.source_dialog
        assert d.selected_runs() == {'b'}
        assert 'all dates' in d.hint.text()
        d.accept()
    QTimer.singleShot(0, add)
    qtbot.mouseClick(view.add_reader_button, Qt.LeftButton)
    assert view.current == 'B' and view.stats['B'].cover.cases_run == 2
    QTimer.singleShot(0, lambda: view.source_dialog.accept())
    qtbot.mouseClick(view.add_reader_button, Qt.LeftButton)
    assert view.current == 'C' and view.rerun_nodeids() == tuple(NODES)
    assert view.stats['C'].cover.cases_run == 0
    assert view.status_buttons['not_run'].text() == 'Not run 3'
    assert not view.add_reader_button.isEnabled()
    view._reader_included('C', False)
    assert view.current == 'A' and view.add_reader_button.isEnabled()
    view.set_runs({'A': {'a'}, 'B': {'other'}})
    view._reader_included('B', False)
    def restore():
        d = view.source_dialog
        assert d.selected_runs() == {'other'}
        assert 'Restore previous' in d.runs.text()
        d.accept()
    QTimer.singleShot(0, restore)
    qtbot.mouseClick(view.add_reader_button, Qt.LeftButton)
    assert {e.id for e in view.selected_runs('B')} == {'other'}


def test_comparison_filters_selections_expansion_and_widths_survive_reader_changes(qtbot, tmp_path):
    view = build(qtbot, tmp_path)
    view.set_runs({'A': {'a'}, 'B': {'b'}})
    model = view.result_model
    model.checked.add(NODES[0])
    view.result_view.setColumnWidth(1, 245)
    view.result_view.collapseAll()
    view.show_reader('B')
    assert not model.checked
    model.checked.add(NODES[2])
    view.show_reader('A')
    assert model.checked == {NODES[0]}
    assert view.result_view.columnWidth(1) == 245
    assert not view.result_view.isExpanded(view.result_proxy.index(0, 0))
    view.differences.setChecked(True)
    assert model.matching == set(NODES)
    view.set_result_filter('error')
    assert model.matching == {NODES[1]}
    leaf = model.leaves[NODES[1]]
    assert model.data(model.index(leaf.position, 1, model.parent(model.index_for(leaf)))).upper() == 'ERROR'
    assert model.summary(leaf, 'B')[1] == 'PASSED'
    view._reader_included('B', False)
    assert not view.differences.isChecked() and not view.differences.isEnabled()
    assert model.checked == {NODES[0]}
    assert view.result_view.columnWidth(1) == 245


def test_preparation_preview_can_cancel_then_prepare_exact_jobs_for_all_readers(qtbot, tmp_path):
    view = build(qtbot, tmp_path)
    view.set_runs({'A': {'a'}, 'B': {'b'}})
    def cancel():
        d = view.source_dialog
        assert d.windowTitle() == 'Prepare re-run'
        d.reject()
    QTimer.singleShot(0, cancel)
    qtbot.mouseClick(view.rerun_all_button, Qt.LeftButton)
    assert view.rerun_request is None and not view._preparing
    QTimer.singleShot(0, lambda: view.source_dialog.accept())
    qtbot.mouseClick(view.rerun_all_button, Qt.LeftButton)
    qtbot.waitUntil(lambda: view.rerun_request is not None, timeout=10000)
    assert {d.reader: d.nodeids for d in view.rerun_request} == {
        'A': tuple(NODES[:2]), 'B': (NODES[2],)}
    assert all(d.configuration_text == TEXT for d in view.rerun_request)


def test_remove_last_reader_clears_tree_and_prevents_export_or_re_run(qtbot, tmp_path):
    view = build(qtbot, tmp_path)
    view._reader_included('A', False)
    assert view.current is None and not view.selected_readers()
    assert view.result_proxy.rowCount() == 0
    assert not view.buttons.button(QDialogButtonBox.Ok).isEnabled()
    assert not view.rerun_button.isEnabled()


def test_sources_are_visible_without_exporting_and_do_not_change_selection(qtbot, tmp_path):
    view = build(qtbot, tmp_path)
    leaf = view.result_model.leaves[NODES[0]]
    proxy = view.result_proxy.mapFromSource(view.result_model.index_for(leaf))
    before = view.selection()
    QTimer.singleShot(0, lambda: view.source_dialog.reject())
    view.show_case_sources(proxy)
    assert view.selection() == before and view.rerun_request is None
