"""Bounded qualification preview: index history once, without workbook rows.

The dialog needs counters, not a copy of every outcome under every ancestor
on each checkbox click. Full attempt histories remain available to the export.
"""
from collections import Counter, defaultdict
from concurrent.futures import CancelledError
from dataclasses import dataclass

from runner.domain import qualification_report as q
from runner.domain.disabled_tests import workspace_key
from runner.domain.models import Kind, Status, worst


@dataclass(frozen=True)
class Analysis:
    stats: q.ReaderStats
    contributions: dict


class QualificationIndex:
    def __init__(self, nodeids, entries, workspace, readers, cancelled=lambda: False):
        self.cancelled = cancelled
        self._check()
        rows = q.tree_rows(nodeids, {})
        tests = [row for row in rows if row.kind is Kind.TEST]
        self.cases = tuple(row.cases for row in tests)
        self.case_test = {nodeid: i for i, row in enumerate(tests) for nodeid in row.cases}
        indices = {row.key: i for i, row in enumerate(tests)}
        self.groups = {name: tuple(indices[row.key] for row in members)
                       for name, members in q.group_members(rows).items()}
        self.modules = tuple((row.path, row.cases) for row in rows if row.kind is Kind.MODULE)
        self.eligible = {reader: [] for reader in readers}
        self.verdicts, self.fingerprints = {}, {}
        key = workspace_key(workspace)
        for entry in sorted(entries, key=lambda e: e.timestamp, reverse=True):
            self._check()
            if entry.reader not in self.eligible or workspace_key(entry.workspace) != key:
                continue
            verdicts = q.run_verdicts(entry)
            if not verdicts:
                continue
            own = (entry.reader, entry.id)
            self.eligible[entry.reader].append(entry)
            # Unrelated historical tests must not inflate preview memory.
            self.verdicts[own] = {nodeid: status for nodeid, (status, _) in verdicts.items()
                                  if nodeid in self.case_test}
            self.fingerprints[own] = q.run_fingerprint(entry)
        self.eligible = {reader: tuple(runs) for reader, runs in self.eligible.items()}
        self._check()

    def _check(self):
        if self.cancelled():
            raise CancelledError()

    def analyze(self, reader, selected):
        self._check()
        winners = {}
        for entry in reversed(self.eligible[reader]):
            self._check()
            if entry.id in selected:
                for nodeid, status in self.verdicts[(reader, entry.id)].items():
                    winners[nodeid] = (entry.id, status)
        run_counts, test_status, given = Counter(), {}, defaultdict(set)
        for i, (nodeid, (run_id, status)) in enumerate(winners.items()):
            if i % 2048 == 0:
                self._check()
            test = self.case_test[nodeid]
            run_counts[test] += 1
            test_status[test] = worst((test_status[test], status)) if test in test_status else status
            given[run_id].add(test)
        complete = sum(run_counts[i] == len(cases) for i, cases in enumerate(self.cases))
        partial = sum(0 < run_counts[i] < len(cases) for i, cases in enumerate(self.cases))
        cover = q.Coverage(len(self.cases), complete, partial, len(self.cases) - len(run_counts),
                           len(self.case_test), len(winners),
                           tuple(path for path, cases in self.modules if not any(n in winners for n in cases)))
        counts = Counter(test_status[i].label if i in test_status else q.NOT_RUN_YET
                         for i in range(len(self.cases)))
        groups = tuple(q.GroupState(name, len(members), sum(i in run_counts for i in members),
                                    sum(test_status.get(i) in (Status.FAILED, Status.ERROR) for i in members))
                       for name, members in self.groups.items())
        self._check()
        return Analysis(q.ReaderStats(cover, counts, groups),
                        {entry.id: len(given[entry.id]) for entry in self.eligible[reader] if entry.id in selected})

    def prepare(self, yaml, included=None, known=None):
        selections, analyses = {}, {}
        known = known or {}
        for reader, runs in self.eligible.items():
            self._check()
            previous = set(included.get(reader, ())) if included is not None else None
            seen = set(known.get(reader, ()))
            chosen = {e.id for e in runs if (e.id in previous if previous is not None and e.id in seen
                                           else self.fingerprints[(reader, e.id)] == yaml)}
            selections[reader] = chosen
            analyses[reader] = self.analyze(reader, chosen)
        return selections, analyses
