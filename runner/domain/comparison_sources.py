"""Sources immuables d'une comparaison : un run et un lecteur, jamais leur nom seul."""
from dataclasses import asdict, dataclass
from datetime import datetime
from hashlib import sha256
import json

from runner.domain.disabled_tests import workspace_key
from runner.domain.models import Reader, Status, worst
from runner.domain.tree import build_tree
from runner.domain.tree_results_export import TreeExportRow, TreeResult, TreeSnapshot


@dataclass(frozen=True)
class ComparisonSource:
    id: str
    version: str
    run: str
    reader: str
    date: str
    snapshot: TreeSnapshot
    execution_counts: tuple = ()
    executions: tuple = ()

    def to_dict(self):
        return asdict(self)

    @classmethod
    def from_dict(cls, value):
        data = value['snapshot']
        readers = tuple(Reader(**reader) for reader in data['readers'])
        if len(readers) != 1:
            raise ValueError('A comparison source must contain exactly one reader.')
        rows = []
        for row in data['rows']:
            results = tuple(TreeResult(**dict(result, status=Status(result['status']) if result['status'] else None))
                            for result in row['results'])
            rows.append(TreeExportRow(**dict(row, results=results)))
        snapshot = TreeSnapshot(data['workspace'], readers, tuple(rows), data['at'])
        return cls(value['id'], value['version'], value['run'], value['reader'], value['date'], snapshot,
                   tuple(tuple(v) for v in value.get('execution_counts', ())),
                   tuple(tuple(v) for v in value.get('executions', ())))


def tree_sources(snapshot, version='', entries=()):
    tests = [row for row in snapshot.rows if row.nodeid]
    if not snapshot.readers or not tests:
        raise ValueError('Collect tests before exporting results.')
    if len({reader.name for reader in snapshot.readers}) != len(snapshot.readers):
        raise ValueError('Reader names must be unique.')
    if len({row.nodeid for row in tests}) != len(tests):
        raise ValueError('Duplicate test identifiers in the collected tree.')
    if any(len(row.results) != len(snapshot.readers) for row in tests):
        raise ValueError('Reader columns do not match the results.')
    archives = {(entry.id, entry.reader): entry for entry in entries
                if workspace_key(entry.workspace) == workspace_key(snapshot.workspace)}
    sources = []
    for position, reader in enumerate(snapshot.readers):
        rows = tuple(TreeExportRow(row.name, row.kind, row.depth, row.path, row.nodeid,
            (row.results[position],) if row.nodeid else (), row.note) for row in snapshot.rows)
        own = TreeSnapshot(snapshot.workspace, (reader,), rows, snapshot.at)
        # L'heure de l'export ne transforme pas des resultats identiques en
        # nouveau run. En revanche, les vrais identifiants de runs font partie de la cle.
        content = json.dumps([workspace_key(snapshot.workspace), reader.name,
                              [asdict(row) for row in rows]], sort_keys=True, ensure_ascii=False)
        source_id = 'tree:' + sha256(content.encode()).hexdigest()
        runs = {result.run_id for row in rows for result in row.results if result.run_id}
        label = next(iter(runs)) if len(runs) == 1 else 'Latest known results'
        entry = archives.get((label, reader.name))
        if entry and not entry.collection_errors:
            try:
                historical = historical_source(entry, version)
            except ValueError:
                historical = None
            actual = {row.nodeid: row.results[0] for row in rows if row.nodeid}
            archived = {row.nodeid: row.results[0] for row in historical.snapshot.rows if row.nodeid} if historical else {}
            if (actual.keys() == archived.keys()
                    and all(result.run_id == entry.id and result.status == archived[nodeid].status
                            for nodeid, result in actual.items())):
                sources.append(historical)
                continue
        sources.append(ComparisonSource(source_id, version or 'Tree snapshot', label,
                                        reader.name or 'No reader', snapshot.at, own))
    return tuple(sources)


def historical_source(entry, version=''):
    nodeids = list(dict.fromkeys([*entry.nodeids, *entry.test_statuses, *(n for n, _ in entry.executions)]))
    if not nodeids:
        raise ValueError(f'Run {entry.id} has no recorded test identifiers.')
    statuses = {}
    for nodeid, name in entry.executions:
        status = Status.__members__.get(name)
        if status is not None and status.is_final:
            statuses.setdefault(nodeid, []).append(status)
    for nodeid, name in entry.test_statuses.items():
        status = Status.__members__.get(name)
        if status is not None and status.is_final:
            statuses.setdefault(nodeid, []).append(status)
    at = datetime.fromtimestamp(entry.timestamp).astimezone().isoformat(timespec='seconds')
    outcomes = {nodeid: TreeResult(worst(values), entry.id, at, entry.configuration_file)
                for nodeid, values in statuses.items()}
    rows = []
    def visit(node, parents=()):
        path = parents + (node.name,)
        results = (outcomes.get(node.nodeid, TreeResult()),) if node.nodeid else ()
        rows.append(TreeExportRow(node.name, node.kind.value, len(parents), ' / '.join(path),
                                  node.nodeid, results, node.collection_error))
        for child in node.children:
            visit(child, path)
    for root in build_tree(nodeids):
        visit(root)
    snapshot = TreeSnapshot(entry.workspace, (Reader(entry.reader, 0),), tuple(rows), at)
    key = json.dumps([workspace_key(entry.workspace), entry.id, entry.reader])
    source_id = 'run:' + sha256(key.encode()).hexdigest()
    label = version.strip() or entry.run_name.strip() or entry.profile_name.strip() or (
        f'Run #{entry.build_number}' if entry.build_number is not None else entry.id)
    counts = tuple((name, int(value)) for name, value in entry.counts.items()
                   if name in Status.__members__ and Status[name].is_final)
    return ComparisonSource(source_id, label, entry.id, entry.reader or 'No reader', at, snapshot,
                            counts, tuple(entry.executions))


def union_snapshot(sources):
    if not sources:
        raise ValueError('Select at least one source to compare.')
    workspace = sources[0].snapshot.workspace
    if any(workspace_key(s.snapshot.workspace) != workspace_key(workspace) for s in sources):
        raise ValueError('All comparison sources must belong to the same project.')
    nodeids, outcomes = {}, []
    for source in sources:
        own = {row.nodeid: row.results[0] for row in source.snapshot.rows if row.nodeid}
        nodeids.update(dict.fromkeys(own))
        outcomes.append(own)
    rows = []
    def visit(node, parents=()):
        path = parents + (node.name,)
        results = tuple(own.get(node.nodeid, TreeResult()) for own in outcomes) if node.nodeid else ()
        rows.append(TreeExportRow(node.name, node.kind.value, len(parents), ' / '.join(path), node.nodeid, results))
        for child in node.children:
            visit(child, path)
    for root in build_tree(nodeids):
        visit(root)
    # Les noms d'affichage peuvent etre identiques pour deux versions ; la
    # cle interne reste unique et ne depend jamais d'un libelle editable.
    readers = tuple(Reader(s.id, i) for i, s in enumerate(sources))
    return TreeSnapshot(workspace, readers, tuple(rows), max(s.date for s in sources))


def comparison(rows):
    """Compare les vrais cas, pas seulement un total de statuts identique."""
    present = [row for row in rows if row is not None]
    if not present:
        return ''
    if len(present) != len(rows):
        return 'Not in all runs'
    if len({row[0] for row in present}) > 1:
        return 'Cases changed'
    return 'Different' if len({row[1] for row in present}) > 1 else 'Identical'
