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
    results: dict
    case_contributions: dict


@dataclass(frozen=True, slots=True)
class CaseResult:
    status: Status
    entry: object


@dataclass(frozen=True)
class RerunDraft:
    reader: str
    nodeids: tuple
    configuration_text: str
    yaml: str


class QualificationIndex:
    def __init__(self, nodeids, entries, workspace, readers, cancelled=lambda: False):
        self.cancelled = cancelled
        self._check()
        rows = q.tree_rows(nodeids, {})
        self.rows = tuple(rows)
        tests = [row for row in rows if row.kind is Kind.TEST]
        self.cases = tuple(row.cases for row in tests)
        self.case_test = {nodeid: i for i, row in enumerate(tests) for nodeid in row.cases}
        indices = {row.key: i for i, row in enumerate(tests)}
        self.groups = {name: tuple(indices[row.key] for row in members)
                       for name, members in q.group_members(rows).items()}
        self.modules = tuple((row.path, row.cases) for row in rows if row.kind is Kind.MODULE)
        self.eligible = {reader: [] for reader in readers}
        self.verdicts, self.fingerprints = {}, {}
        self.entries = {}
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
            self.entries[own] = entry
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
                                    sum(test_status.get(i) is Status.FAILED for i in members),
                                    sum(0 < run_counts[i] < len(self.cases[i]) for i in members),
                                    errors=sum(test_status.get(i) is Status.ERROR for i in members))
                       for name, members in self.groups.items())
        self._check()
        return Analysis(q.ReaderStats(cover, counts, groups),
                        {entry.id: len(given[entry.id]) for entry in self.eligible[reader] if entry.id in selected},
                        {nodeid: CaseResult(status, self.entries[(reader, run_id)])
                         for nodeid, (run_id, status) in winners.items()},
                        Counter(run_id for run_id, _ in winners.values()))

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

    def rerun_drafts(self, reader, analysis, nodeids, yaml, selections):
        """Reprendre les cas exacts, avec leur YAML archive et leurs surcharges.

        Un changement de protocole entre deux groupes ne doit jamais etre
        aplati silencieusement en un run avec le YAML courant du workspace.
        """
        import yaml as yaml_module
        from runner.domain.execution_profile import (ExecutionProfile, effective_step_overrides,
                                                     merge_configuration)
        selected = {e.id for e in selections}
        base = next((e for e in self.eligible[reader]
                     if e.id in selected and self.fingerprints[(reader, e.id)] == yaml), None)
        if base is None:
            base = next((e for own, e in self.entries.items() if self.fingerprints[own] == yaml), None)
        sources, groups, effective = {}, {}, {}

        def settings(entry):
            own = (entry.reader, entry.id)
            if own not in sources:
                text = entry.configuration_text()
                if text is None:
                    raise ValueError(f'The YAML of {q.run_label(entry)} was not archived. '
                                     'Choose a run with an archived YAML before preparing a re-run.')
                if q.fingerprint(text) != self.fingerprints[own]:
                    raise ValueError('An archived YAML changed. Reopen qualification before preparing a re-run.')
                saved = entry.replay_profile or {}
                patches = {}
                sequence = saved.get('sequence', ())
                if saved.get('step_overrides') or saved.get('step_groups'):
                    profile = ExecutionProfile('Qualification re-run', list(sequence), 'config.yaml', text,
                                               step_overrides=saved.get('step_overrides', []),
                                               step_groups=saved.get('step_groups', []))
                    overrides = effective_step_overrides(profile)
                    for i, case in enumerate(sequence):
                        patch = overrides[i] if overrides else {}
                        if patch not in patches.setdefault(case, []):
                            patches[case].append(patch)
                sources[own] = text, patches
            return sources[own]

        for i, nodeid in enumerate(dict.fromkeys(nodeids)):
            if i % 1024 == 0:
                self._check()
            if nodeid not in self.case_test:
                raise ValueError('The selected test is no longer in this collection.')
            result = analysis.results.get(nodeid)
            entry = result.entry if result is not None else base
            if entry is None:
                raise ValueError('No archived YAML matches this qualification. Choose a matching run first.')
            text, patches = settings(entry)
            for patch in patches.get(nodeid, [{}]):
                import json
                cache_key = entry.reader, entry.id, json.dumps(patch, sort_keys=True)
                if cache_key not in effective:
                    content = text
                    if patch:
                        value = yaml_module.safe_load(text) or {}
                        if not isinstance(value, dict):
                            raise ValueError('The archived YAML must contain a mapping.')
                        content = yaml_module.safe_dump(merge_configuration(value, patch), sort_keys=False)
                    effective[cache_key] = content, q.fingerprint(content)
                content, signature = effective[cache_key]
                if signature not in groups and len(groups) >= 4:
                    raise ValueError('This selection uses more than four YAML configurations. '
                                     'Select fewer tests to prepare at most four run tabs at a time.')
                group = groups.setdefault(signature, [content, [], set()])
                if nodeid not in group[2]:
                    group[2].add(nodeid)
                    group[1].append(nodeid)
        return tuple(RerunDraft(reader, tuple(cases), text, signature)
                     for signature, (text, cases, _) in groups.items())
