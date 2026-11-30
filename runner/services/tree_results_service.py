"""Ecriture Excel hors du fil UI ; l'instantane ne contient aucun objet Qt."""
from PySide6.QtCore import QThread

from runner.domain.tree_results_export import export_tree_results_xlsx


class TreeResultsExportWorker(QThread):
    def __init__(self, destination, snapshot, entries=(), parent=None):
        super().__init__(parent)
        self.destination = destination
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

    def summary(self):
        return f'{self.counts[0]} tests exported · {self.counts[1]} with reader differences'


class QualificationReportWorker(QThread):
    """Le rapport lit l'historique deja charge : aucun objet Qt dans le thread."""

    def __init__(self, destination, report, parent=None):
        super().__init__(parent)
        self.destination = destination
        self.report = dict(report)
        self.result = (False, 'Qualification report did not complete.')
        self.covers = {}

    def run(self):
        from runner.domain.qualification_report import write_report
        try:
            self.covers = write_report(self.destination, **self.report)
            self.result = (True, '')
        except ValueError as exc:
            # Messages ecrits pour l'utilisateur : pas de nom d'exception.
            self.result = (False, str(exc))
        except Exception as exc:
            self.result = (False, f'{type(exc).__name__}: {exc}')

    def summary(self):
        return '\n'.join(f'{reader or "No reader"}: coverage {c.percent} % · {c.tests} tests · '
                         f'{c.complete} complete · {c.partial} partial · {c.not_run} not run yet'
                         for reader, c in self.covers.items())
