"""Qualifications suivies en continu, sans Qt.

Une qualification est un objet durable : un nom de version, un projet, un YAML
(par son contenu), des lecteurs et une date de depart. Elle ne lance rien et
ne demande aucun ajout manuel : tout run archive qui correspond l'alimente.
Les tickets Jira et commentaires sont saisis ici, par ligne de l'arbre ; Excel
n'est plus qu'un export.
"""
from collections import Counter
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime
from hashlib import sha256
import json
import os
import re
from pathlib import Path
import time
import uuid

from runner.domain.disabled_tests import parameter_base, workspace_key
from runner.domain.models import Kind, Status, worst
from runner.domain.tree import build_tree

SCHEMA = 1
VERDICTS = (Status.PASSED, Status.FAILED, Status.ERROR, Status.SKIPPED)


# ---------------------------------------------------------------------------
# Regles de verdict
# ---------------------------------------------------------------------------

def fingerprint(text):
    """Empreinte du contenu YAML, pas de son nom.

    Un onglet de run travaille sur une copie toujours nommee config.yaml : le
    nom ne distingue pas deux environnements, le contenu si.
    """
    return '' if text is None else sha256(text.replace('\r\n', '\n').encode('utf-8')).hexdigest()[:12]


def _executed(name):
    status = Status.__members__.get(str(name))
    # NOT RUN signale une execution manquante : il n'efface jamais un vrai verdict.
    return status if status in VERDICTS else None


def run_verdicts(entry):
    """Verdict de chaque test dans un run : le pire de ses executions.

    Un echec sur trois repetitions est un vrai signal pour une qualification ;
    la derniere execution reussie ne doit pas le masquer.
    """
    executions = {}
    for nodeid, name in entry.executions:
        status = _executed(name)
        if status is not None:
            executions.setdefault(nodeid, []).append(status)
    for nodeid, name in entry.test_statuses.items():
        status = _executed(name)
        if status is not None and nodeid not in executions:
            executions[nodeid] = [status]
    return {nodeid: (worst(values), tuple(values)) for nodeid, values in executions.items()}


@dataclass(frozen=True)
class Outcome:
    status: Status
    entry: object
    tries: int
    history: tuple = ()        # ((entry, status), ...) du plus ancien au plus recent
    executions: tuple = ()     # executions du run retenu
    was: Status | None = None  # verdict anterieur masque par un SKIPPED recent

    @property
    def unstable(self):
        return len(set(self.executions)) > 1


def apply_run(outcomes, entry, verdicts=None):
    """Ajoute un run plus recent que ceux deja appliques ; le dernier verdict gagne.

    Separe de merge : une qualification suivie en continu applique chaque
    nouveau run sans recalculer tout son historique.
    """
    for nodeid, (status, executions) in (run_verdicts(entry) if verdicts is None else verdicts).items():
        previous = outcomes.get(nodeid)
        steps = (previous.history if previous else ()) + ((entry, status),)
        was = None
        if status is Status.SKIPPED:
            earlier = [value for _, value in steps[:-1] if value is not Status.SKIPPED]
            was = earlier[-1] if earlier else None
        outcomes[nodeid] = Outcome(status, entry, len(steps), steps, executions, was)
    return outcomes


def merge(runs):
    """Dernier verdict par test entre les runs ; le pire a l'interieur d'un run."""
    outcomes = {}
    for entry in sorted(runs, key=lambda entry: entry.timestamp):
        apply_run(outcomes, entry)
    return outcomes


def run_label(entry):
    return (entry.run_name.strip() or entry.profile_name.strip()
            or (f'Run #{entry.build_number}' if entry.build_number is not None else entry.id))


def run_date(entry):
    return datetime.fromtimestamp(entry.timestamp).strftime('%Y-%m-%d %H:%M')


BAD = (Status.FAILED, Status.ERROR)
# Empreinte YAML par run : lire la copie archivee a chaque rafraichissement
# coutait un acces disque par run et par lecteur.
_FINGERPRINTS = {}


def run_key(entry):
    """Un run et un lecteur : un meme run archive une entree par lecteur."""
    return f'{entry.id}\x1f{entry.reader}'


def run_fingerprint(entry):
    key = run_key(entry)
    if key not in _FINGERPRINTS:
        _FINGERPRINTS[key] = fingerprint(entry.configuration_text())
    return _FINGERPRINTS[key]


@dataclass
class Qualification:
    id: str
    name: str
    workspace: str
    yaml: str
    readers: tuple
    since: float
    created: float
    closed: float | None = None
    excluded: tuple = ()
    notes: dict = field(default_factory=dict)   # cle de ligne -> {'jira', 'comment'}

    @property
    def open(self):
        return self.closed is None

    def note(self, key):
        return self.notes.get(key, {})

    def to_json(self):
        value = asdict(self)
        value.update(schema=SCHEMA, readers=list(self.readers), excluded=list(self.excluded))
        return value

    @classmethod
    def from_json(cls, value):
        if value.get('schema') != SCHEMA:
            raise ValueError('Unsupported qualification format.')
        notes = {str(key): {'jira': str(note.get('jira', '')), 'comment': str(note.get('comment', ''))}
                 for key, note in dict(value.get('notes') or {}).items()}
        return cls(str(value['id']), str(value['name']), str(value['workspace']), str(value.get('yaml', '')),
                   tuple(str(reader) for reader in value['readers']), float(value['since']),
                   float(value['created']), None if value.get('closed') is None else float(value['closed']),
                   tuple(str(key) for key in value.get('excluded', ())), notes)


class QualificationStore:
    """Un fichier JSON par qualification, ecrit de facon atomique."""

    def __init__(self, root):
        self.root = Path(root)
        self.errors = []

    def all(self):
        self.errors = []
        found = []
        if not self.root.is_dir():
            return found
        for path in self.root.glob('*.json'):
            try:
                found.append(Qualification.from_json(json.loads(path.read_text(encoding='utf-8'))))
            except (OSError, ValueError, KeyError, TypeError) as exc:
                # Un fichier abime ne doit pas masquer les autres qualifications.
                self.errors.append(f'{path.name}: {exc}')
        return sorted(found, key=lambda q: (not q.open, -(q.closed or q.created)))

    def for_workspace(self, workspace):
        key = workspace_key(workspace)
        return [q for q in self.all() if q.workspace == key]

    def save(self, qualification):
        self.root.mkdir(parents=True, exist_ok=True)
        path = self.root / f'{qualification.id}.json'
        temporary = path.with_suffix('.tmp')
        temporary.write_text(json.dumps(qualification.to_json(), indent=1, ensure_ascii=False), encoding='utf-8')
        os.replace(temporary, path)
        return qualification

    def delete(self, qualification):
        (self.root / f'{qualification.id}.json').unlink(missing_ok=True)

    def create(self, *, name, workspace, yaml, readers, since, copy_notes=True):
        name = name.strip()
        if not name:
            raise ValueError('Give the qualification a name, for example FW 2.1.')
        readers = tuple(dict.fromkeys(readers))
        if not readers:
            raise ValueError('Choose at least one reader.')
        existing = self.for_workspace(workspace)
        if any(q.name.casefold() == name.casefold() for q in existing):
            raise ValueError(f'A qualification named {name} already exists for this project.')
        notes = {}
        if copy_notes and existing:
            # Un defaut connu garde son ticket d'une version a l'autre.
            latest = max(existing, key=lambda q: q.created)
            notes = {key: dict(note) for key, note in latest.notes.items()}
        return self.save(Qualification(uuid.uuid4().hex, name, workspace_key(workspace), yaml, readers,
                                       float(since), time.time(), notes=notes))


# ---------------------------------------------------------------------------
# Verdicts retenus, mis a jour run par run
# ---------------------------------------------------------------------------

class Tracker:
    """Applique les nouveaux runs sans recalculer tout l'historique.

    Un run plus recent que les precedents s'ajoute simplement ; un run ecarte,
    reintegre ou arrive dans le desordre provoque un recalcul de ce lecteur.
    """

    def __init__(self, qualification):
        self.qualification = qualification
        self.outcomes = {reader: {} for reader in qualification.readers}
        self.used = {reader: () for reader in qualification.readers}

    def eligible(self, entries, reader, *, ignore_exclusions=False):
        q = self.qualification
        runs = [entry for entry in entries
                if entry.reader == reader and workspace_key(entry.workspace) == q.workspace
                and entry.timestamp >= q.since and (q.closed is None or entry.timestamp <= q.closed)
                and (ignore_exclusions or run_key(entry) not in q.excluded)
                and run_fingerprint(entry) == q.yaml and run_verdicts(entry)]
        return sorted(runs, key=lambda entry: entry.timestamp)

    def update(self, entries):
        changed = False
        for reader in self.qualification.readers:
            runs = self.eligible(entries, reader)
            keys = tuple(run_key(entry) for entry in runs)
            previous = self.used.get(reader, ())
            if keys == previous:
                continue
            if keys[:len(previous)] == previous:
                outcomes = self.outcomes[reader]
                for entry in runs[len(previous):]:
                    apply_run(outcomes, entry)
            else:
                outcomes = {}
                for entry in runs:
                    apply_run(outcomes, entry)
                self.outcomes[reader] = outcomes
            self.used[reader] = keys
            changed = True
        return changed

    def runs(self, entries, reader):
        return self.eligible(entries, reader)


# ---------------------------------------------------------------------------
# Tableau : arbre agrege par lecteur
# ---------------------------------------------------------------------------

@dataclass
class Cell:
    """Etat d'une ligne pour un lecteur, compte en tests (fonctions)."""
    tests: int = 0
    run: int = 0
    complete: int = 0
    failed: int = 0
    skipped: int = 0
    cases: int = 0
    cases_run: int = 0
    verdict: Status | None = None     # lignes test et parametre seulement

    def add(self, other):
        for name in ('tests', 'run', 'complete', 'failed', 'skipped', 'cases', 'cases_run'):
            setattr(self, name, getattr(self, name) + getattr(other, name))

    @property
    def percent(self):
        # Arrondi vers le bas : jamais 100 % tant qu'un cas manque.
        return int(100 * self.cases_run / self.cases) if self.cases else 0

    @property
    def state(self):
        """Categorie de couleur : done, failed, partial, skipped ou missing."""
        if not self.cases_run:
            return 'missing'
        # Un parametre ne compte pas comme test : son echec se lit sur son verdict.
        if self.failed or self.verdict in BAD:
            return 'failed'
        if self.cases_run < self.cases:
            return 'partial'
        if self.verdict is Status.SKIPPED:
            return 'skipped'
        return 'done'

    def label(self, leaf):
        if not self.cases_run:
            return 'not run'
        if leaf:
            text = self.verdict.label if self.verdict else 'not run'
            return text + (f' · {self.cases_run}/{self.cases}' if self.cases_run < self.cases else '')
        if self.failed:
            return f'{self.failed} failed' + (f' · {self.percent} %' if self.cases_run < self.cases else '')
        return 'done' if self.cases_run == self.cases else f'{self.percent} %'


@dataclass
class Node:
    name: str
    kind: Kind
    key: str
    path: str
    depth: int
    parent: 'Node | None' = None
    children: list = field(default_factory=list)
    cases: tuple = ()
    cells: dict = field(default_factory=dict)  # reader -> Cell
    disagree: bool = False
    history: dict = field(default_factory=dict)  # reader -> {nodeid: Outcome}

    @property
    def leaf(self):
        return self.kind in (Kind.TEST, Kind.CASE)

    @property
    def failed(self):
        return any(cell.failed for cell in self.cells.values())

    @property
    def incomplete(self):
        return any(cell.cases_run < cell.cases for cell in self.cells.values())


@dataclass
class Board:
    roots: list
    totals: dict           # reader -> Cell
    nodes: dict            # cle -> Node
    from_history: bool     # arbre reconstruit depuis l'historique, faute de collecte

    def missing(self, reader):
        return [nodeid for node in self.nodes.values() if node.kind is Kind.CASE or (node.kind is Kind.TEST and not node.children)
                for nodeid in node.cases if nodeid not in node.history.get(reader, {})]

    def failing(self, reader):
        return [nodeid for node in self.nodes.values() if node.kind is Kind.CASE or (node.kind is Kind.TEST and not node.children)
                for nodeid in node.cases
                if (outcome := node.history.get(reader, {}).get(nodeid)) is not None and outcome.status in BAD]


def build_board(nodeids, tracker):
    """Arbre de collecte et etat par lecteur, calcule en une passe.

    Les groupes comptent des tests (fonctions), pas des parametres : un test
    a 200 cas ne pese pas 200 fois plus qu'un test simple dans un groupe.
    """
    readers = tracker.qualification.readers
    outcomes = tracker.outcomes
    nodes = {}

    def leaves(node):
        found = [node.nodeid] if node.nodeid else []
        for child in node.children:
            found.extend(leaves(child))
        return found

    def visit(raw, parent, names):
        names = names + (raw.name,)
        cases = tuple(leaves(raw))
        if raw.kind is Kind.TEST:
            key = 'test:' + parameter_base(cases[0])
        elif raw.kind is Kind.CASE:
            key = 'case:' + raw.nodeid
        else:
            key = 'group:' + ' / '.join(names)
        node = Node(raw.name, raw.kind, key, ' / '.join(names), len(names) - 1, parent, cases=cases)
        nodes.setdefault(key, node)
        if node.leaf:
            node.history = {reader: {n: outcomes[reader][n] for n in cases if n in outcomes[reader]}
                            for reader in readers}
            for reader in readers:
                own = node.history[reader]
                verdict = worst([outcome.status for outcome in own.values()]) if own else None
                is_test = raw.kind is Kind.TEST
                node.cells[reader] = Cell(1 if is_test else 0, 1 if own and is_test else 0,
                                          1 if is_test and len(own) == len(cases) else 0,
                                          1 if is_test and verdict in BAD else 0,
                                          1 if is_test and verdict is Status.SKIPPED else 0,
                                          len(cases), len(own), verdict)
            if len(readers) > 1:
                node.disagree = any(len({node.history[r][n].status if n in node.history[r] else None
                                         for r in readers}) > 1 for n in cases)
        for child in raw.children:
            node.children.append(visit(child, node, names))
        if not node.leaf:
            node.cells = {reader: Cell() for reader in readers}
            for child in node.children:
                if child.kind is Kind.CASE:
                    continue
                for reader in readers:
                    node.cells[reader].add(child.cells[reader])
            node.disagree = any(child.disagree for child in node.children)
        return node

    roots = [visit(raw, None, ()) for raw in build_tree(list(dict.fromkeys(nodeids)))]
    totals = {reader: Cell() for reader in readers}
    for root in roots:
        for reader in readers:
            totals[reader].add(root.cells[reader])
    return Board(roots, totals, nodes, False)


def history_nodeids(entries, workspace):
    """Tests connus par l'historique du projet, quand il n'est pas collecte."""
    key = workspace_key(workspace)
    found = {}
    for entry in entries:
        if workspace_key(entry.workspace) == key:
            found.update(dict.fromkeys(entry.nodeids))
            found.update(dict.fromkeys(entry.test_statuses))
    return list(found)


# ---------------------------------------------------------------------------
# Comparaison de deux versions
# ---------------------------------------------------------------------------

# Ordre d'importance : c'est aussi l'ordre d'affichage dans un groupe.
CHANGES = ('Regression', 'Still failing', 'Fixed', 'New', 'Not rerun', 'Changed', 'Same')
CHANGE_STATES = {'Regression': 'failed', 'Still failing': 'partial', 'Fixed': 'done', 'New': 'info',
                 'Not rerun': 'missing', 'Changed': 'info', 'Same': 'same', '': 'missing'}


def change(base, current):
    """Ce qui a change pour un test entre deux versions."""
    if base is None and current is None:
        return ''
    if base is None:
        return 'New'
    if current is None:
        return 'Not rerun'
    if base in BAD and current in BAD:
        return 'Still failing'
    if base in BAD:
        return 'Fixed' if current is Status.PASSED else 'Changed'
    if current in BAD:
        return 'Regression'
    return 'Same' if base == current else 'Changed'


def change_words(name, count):
    word = name.lower()
    return f'{count} {word}s' if name == 'Regression' and count != 1 else f'{count} {word}'


def change_label(counts, limit=2):
    """Resume d'un groupe : les changements importants d'abord, au plus `limit`."""
    parts = [change_words(name, counts[name]) for name in CHANGES[:-1] if counts.get(name)]
    if not parts:
        return 'same' if counts.get('Same') else ''
    return ' · '.join(parts[:limit]) + (' +' if len(parts) > limit else '')


def change_state(counts):
    for name in CHANGES:
        if counts.get(name):
            return CHANGE_STATES[name]
    return 'missing'


@dataclass
class Comparison:
    base: Qualification
    readers: tuple            # lecteurs communs aux deux versions
    removed: dict             # reader -> tests verifies dans la base, absents de la collecte


def compare(board, base_tracker, current_readers):
    """Annote le tableau courant avec les changements par rapport a une version de base."""
    readers = tuple(r for r in current_readers if r in base_tracker.qualification.readers)
    collected = set()

    def visit(node):
        node.changes, node.base, node.change_counts = {}, {}, {}
        for child in node.children:
            visit(child)
        if node.leaf:
            collected.update(node.cases)
            for reader in readers:
                own = base_tracker.outcomes.get(reader, {})
                values = [own[n].status for n in node.cases if n in own]
                node.base[reader] = worst(values) if values else None
                node.changes[reader] = change(node.base[reader], node.cells[reader].verdict)
        else:
            for reader in readers:
                counts = Counter()
                for child in node.children:
                    if child.kind is Kind.TEST:
                        counts[child.changes.get(reader, '')] += 1
                    elif not child.leaf:
                        counts.update(child.change_counts.get(reader, {}))
                node.change_counts[reader] = counts

    for root in board.roots:
        visit(root)
    removed = {reader: len({parameter_base(n) for n in base_tracker.outcomes.get(reader, {}) if n not in collected})
               for reader in readers}
    return Comparison(base_tracker.qualification, readers, removed)


def change_totals(board, reader):
    counts = Counter()
    for root in board.roots:
        if root.kind is Kind.TEST:
            counts[root.changes.get(reader, '')] += 1
        else:
            counts.update(root.change_counts.get(reader, {}))
    return counts


# ---------------------------------------------------------------------------
# Tickets Jira
# ---------------------------------------------------------------------------

_TICKET = re.compile(r'(https?://\S*?/browse/)?\b([A-Za-z][A-Za-z0-9_]*-\d+)\b')


def ticket_keys(text):
    """Cles de tickets d'un champ Jira : « CARD-1, CARD-2 » ou des liens /browse/."""
    keys = []
    for match in _TICKET.finditer(text or ''):
        key = match.group(2).upper()
        if key not in keys:
            keys.append(key)
    return keys


def ticket_urls(notes_list):
    """Lien connu de chaque ticket, retenu des que l'URL a ete collee une fois."""
    urls = {}
    for notes in notes_list:
        for note in notes.values():
            for match in re.finditer(r'https?://\S+?/browse/([A-Za-z][A-Za-z0-9_]*-\d+)', note.get('jira', '')):
                urls.setdefault(match.group(1).upper(), match.group(0))
    return urls


def ticket_entries(text):
    """Tickets d'un champ, tels qu'on les reutilise.

    Les cles Jira (CARD-12, liens /browse/) sont reconnues ; une saisie libre
    (« 1423 », « voir Paul ») est gardee telle quelle, morceau par morceau :
    sans cela, ces tickets n'etaient jamais proposes a la reutilisation.
    """
    keys = ticket_keys(text)
    if keys:
        return keys
    return [part.strip() for part in re.split(r'[,;\n]', text or '') if part.strip()]


def known_tickets(qualifications):
    """Tickets deja utilises dans le projet, les plus frequents d'abord."""
    counts = Counter()
    for q in qualifications:
        for note in q.notes.values():
            counts.update(ticket_entries(note.get('jira', '')))
    return [key for key, _ in counts.most_common()]


def link_ticket(qualification, keys, ticket):
    """Ajoute un ticket a des lignes ; un ticket deja present n'est pas double."""
    wanted = {entry.casefold() for entry in ticket_entries(ticket)} or {ticket.strip().casefold()}
    for key in keys:
        note = dict(qualification.notes.get(key, {'jira': '', 'comment': ''}))
        current = {entry.casefold() for entry in ticket_entries(note.get('jira', ''))}
        if not wanted <= current:
            note['jira'] = ', '.join(filter(None, [note.get('jira', '').strip(), ticket.strip()]))
        qualification.notes[key] = note


def unlink_tickets(qualification, keys):
    for key in keys:
        note = dict(qualification.notes.get(key, {}))
        note['jira'] = ''
        if note.get('comment'):
            qualification.notes[key] = note
        else:
            qualification.notes.pop(key, None)


def annotate_tickets(board, notes):
    """Tickets propres a chaque ligne, et ceux portes par ses descendants.

    Un groupe montre ainsi les defauts deja connus de ses tests, sans qu'on
    ait a reporter le ticket a la main sur chaque parent.
    """
    def visit(node):
        # Le texte saisi est garde tel quel : « 1423 » ou « voir Paul » n'est pas
        # une cle Jira, mais c'est bien une saisie a afficher et a compter.
        node.own_text = notes.get(node.key, {}).get('jira', '').strip()
        node.own_tickets = ticket_entries(node.own_text)
        below = []
        for child in node.children:
            for key in visit(child):
                if key not in below:
                    below.append(key)
        node.child_tickets = [key for key in below if key not in node.own_tickets]
        return node.own_tickets + [key for key in below if key not in node.own_tickets]

    for root in board.roots:
        visit(root)


def ticket_index(board):
    """Lignes portant chaque ticket, dans l'ordre de l'arbre (apres annotate_tickets)."""
    index = {}

    def visit(node):
        for key in getattr(node, 'own_tickets', ()):
            index.setdefault(key, []).append(node)
        for child in node.children:
            visit(child)

    for root in board.roots:
        visit(root)
    return dict(sorted(index.items()))
