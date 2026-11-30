"""Ecriture Excel hors du fil UI ; l'instantane ne contient aucun objet Qt."""
from PySide6.QtCore import QThread
from pathlib import Path

from runner.domain.analysis_workbook import export_analysis_xlsx


def export_tree_results_xlsx(destination, snapshot, entries=()):
    destination = Path(destination)
    if destination.suffix.lower() == '.xlsm':
        from runner.domain.comparison_sources import tree_sources
        from runner.domain.excel_comparison import export_comparison_xlsm
        return export_comparison_xlsm(destination, tree_sources(snapshot, entries=entries))
    return export_analysis_xlsx(destination, snapshot, entries)


class TreeResultsExportWorker(QThread):
    def __init__(self, destination, snapshot, entries=(), parent=None):
        super().__init__(parent)
        self.destination = Path(destination)
        self.snapshot = snapshot
        self.entries = tuple(entries)
        self.result = (False, 'Tree export did not complete.')
        self.counts = (0, 0)

    def run(self):
        try:
            self.counts = export_tree_results_xlsx(self.destination, self.snapshot, self.entries)
            self.result = (True, '')
        except Exception as exc:
            self.result = (False, f'{type(exc).__name__}: {exc}')


class HistoryComparisonExportWorker(TreeResultsExportWorker):
    def __init__(self, destination, entries, version='', parent=None):
        super().__init__(destination, None, entries, parent)
        self.version = version

    def run(self):
        try:
            from runner.domain.comparison_sources import historical_source
            from runner.domain.excel_comparison import export_comparison_xlsm
            sources = [historical_source(entry, self.version) for entry in self.entries]
            self.counts = export_comparison_xlsm(self.destination, sources)
            self.result = (True, '')
        except Exception as exc:
            self.result = (False, f'{type(exc).__name__}: {exc}')
