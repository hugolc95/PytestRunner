"""Ecriture Excel hors du fil UI ; l'instantane ne contient aucun objet Qt."""
from PySide6.QtCore import QThread

from runner.domain.tree_results_export import export_tree_results_xlsx


class QualificationAnalysisWorker(QThread):
    """Pure Python preview data; never read or write a widget in this thread."""

    def __init__(self, *, build=None, index=None, reader=None, selected=(), drafts=None, parent=None):
        super().__init__(parent)
        self.build, self.index, self.reader = build, index, reader
        self.selected = frozenset(selected)
        self.drafts = drafts
        self.value, self.error = None, ''

    def run(self):
        from concurrent.futures import CancelledError
        from runner.domain.qualification_analysis import QualificationIndex
        try:
            if self.build is not None:
                options = self.build
                index = QualificationIndex(options['nodeids'], options['entries'], options['workspace'],
                                           options['readers'], self.isInterruptionRequested)
                selections, analyses = index.prepare(options['yaml'], options['included'], options['known'])
                # The index is reused by later workers, each with its own cancellation token.
                index.cancelled = lambda: False
                self.value = (index, selections, analyses)
            else:
                self.index.cancelled = self.isInterruptionRequested
                if self.drafts is not None:
                    jobs = (self.drafts,) if isinstance(self.drafts, dict) else self.drafts
                    values = []
                    for job in jobs:
                        values.extend(self.index.rerun_drafts(**job))
                        if len(values) > 4:
                            raise ValueError('This selection needs more than four run tabs. '
                                             'Prepare fewer readers or tests at a time.')
                    self.value = tuple(values)
                else:
                    self.value = self.index.analyze(self.reader, self.selected)
        except CancelledError:
            pass
        except Exception as exc:
            self.error = f'{type(exc).__name__}: {exc}'
        finally:
            if self.index is not None:
                self.index.cancelled = lambda: False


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
