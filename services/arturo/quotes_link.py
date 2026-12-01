"""Who said it, and which project/company a conversation belongs to (plan step 2), from the data files only.

Registry, read from $ORCHESTRA_DIR/state:
  knowledge/projects.json   slug -> {name, aliases, agents}
  clients/<slug>/client.json  one directory per company (the directory name and the file's own slug both count)
  knowledge/people.json     slug -> {full_name, aliases}
The operator (the human whose words the CLI turns are) is never named in code: the slug is $QUOTES_OPERATOR
(default "operator"), the aliases are $QUOTES_OPERATOR_ALIASES (comma separated), the people.json entry for that
slug if there is one, and the literal "operator".

Links are per conversation and record how they were made (`link_how`):
  cwd          a CLI session's working directory has a path component equal to a project slug, alias or seat
               (projects.json `agents`), or to a company slug. The deepest matching component decides.
  title-alias  a voice or recording conversation's title names exactly one project (or company) by slug or alias,
               as a whole word; failing that, its text does.
  none         anything weaker or ambiguous: project and company stay NULL. Nothing is guessed.
"""
import json
import os
import re
from pathlib import Path

MIN_ALIAS_LEN = 3            # "bb" or "ai" as a whole word says nothing about which project a call was about


def _norm(s):
    return " ".join(str(s or "").casefold().split())


def _load(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


class Registry:
    def __init__(self, projects, project_seats, clients, people, operator, operator_aliases):
        self.projects = projects              # slug -> set of normalised names (slug, name, aliases)
        self.project_seats = project_seats    # slug -> set of seat ids (cwd only)
        self.clients = clients                # slug -> set of normalised names
        self.people = people                  # slug -> set of normalised names
        self.operator = operator
        self.operator_aliases = operator_aliases
        self._label_index = None
        self._patterns = {}

    @classmethod
    def load(cls, orchestra_dir=None):
        od = Path(orchestra_dir or os.environ.get("ORCHESTRA_DIR") or ".")
        state = od / "state"
        projects, seats = {}, {}
        raw = _load(state / "knowledge" / "projects.json", {})
        for slug, p in (raw.items() if isinstance(raw, dict) else []):
            p = p if isinstance(p, dict) else {}
            names = {_norm(slug), _norm(p.get("name"))} | {_norm(a) for a in p.get("aliases") or []}
            projects[slug] = {n for n in names if n}
            seats[slug] = {_norm(a) for a in p.get("agents") or [] if _norm(a)}
        clients = {}
        cdir = state / "clients"
        if cdir.is_dir():
            for d in sorted(cdir.iterdir()):
                if not d.is_dir():
                    continue
                c = _load(d / "client.json", None)
                if not isinstance(c, dict):
                    continue
                names = {_norm(d.name), _norm(c.get("slug"))} | {_norm(a) for a in c.get("aliases") or []}
                clients[d.name] = {n for n in names if n}
        people = {}
        rawp = _load(state / "knowledge" / "people.json", {})
        for slug, p in (rawp.items() if isinstance(rawp, dict) else []):
            p = p if isinstance(p, dict) else {}
            names = {_norm(slug), _norm(p.get("full_name"))} | {_norm(a) for a in p.get("aliases") or []}
            people[slug] = {n for n in names if n}
        operator = os.environ.get("QUOTES_OPERATOR", "").strip() or "operator"
        op = {_norm(operator), "operator"} | {_norm(a) for a in os.environ.get("QUOTES_OPERATOR_ALIASES", "").split(",")}
        op |= people.get(operator, set())
        return cls(projects, seats, clients, people, operator, {a for a in op if a})

    # --- speakers ---------------------------------------------------------------------------------------------

    def operator_label(self, label):
        """The operator's slug when `label` is one of the operator's aliases, else None."""
        return self.operator if _norm(label) in self.operator_aliases else None

    def person_for_label(self, label):
        """The one person slug `label` is an exact alias of (operator included), else None. A label two people
        answer to maps to nobody."""
        n = _norm(label)
        if not n:
            return None
        if n in self.operator_aliases:
            return self.operator
        if self._label_index is None:
            idx = {}
            for slug, names in self.people.items():
                if slug == self.operator:
                    continue
                for a in names:
                    idx.setdefault(a, set()).add(slug)
            self._label_index = idx
        hit = self._label_index.get(n, set())
        return next(iter(hit)) if len(hit) == 1 else None

    # --- links ------------------------------------------------------------------------------------------------

    def _pattern(self, name):
        p = self._patterns.get(name)
        if p is None:
            p = re.compile(r"(?<![\w-])" + re.escape(name) + r"(?![\w-])", re.IGNORECASE)
            self._patterns[name] = p
        return p

    def _named_in(self, text, table):
        if not text:
            return set()
        low = text.casefold()
        hits = set()
        for slug, names in table.items():
            for n in names:
                if len(n) >= MIN_ALIAS_LEN and n in low and self._pattern(n).search(text):
                    hits.add(slug)
                    break
        return hits


def _unique(hits):
    return next(iter(hits)) if len(hits) == 1 else None


def link_cli(cwd, reg):
    """(project, company, link_how) for a CLI session from its working directory."""
    if not cwd:
        return None, None, "none"
    home = set(Path.home().parts)
    parts = [p for p in Path(cwd).parts if p not in home and p != os.sep]
    project = company = None
    for comp in reversed(parts):
        n = _norm(comp)
        if project is None:
            hits = {s for s, names in reg.projects.items() if n in names}
            hits |= {s for s, seats in reg.project_seats.items() if n in seats}
            if hits:
                project = _unique(hits) or ""      # "" = the deepest match was ambiguous: stop looking
        if company is None:
            hits = {s for s, names in reg.clients.items() if n in names}
            if hits:
                company = _unique(hits) or ""
    project, company = project or None, company or None
    return project, company, ("cwd" if (project or company) else "none")


def _pick(title, texts, table, reg):
    hits = reg._named_in(title or "", table)
    if hits:
        return _unique(hits)
    joined = "\n".join(t for t in texts if t)
    return _unique(reg._named_in(joined, table))


def link_text(title, texts, reg):
    """(project, company, link_how) for a voice or recording conversation: title first, then the text."""
    texts = list(texts or [])
    project = _pick(title, texts, reg.projects, reg)
    company = _pick(title, texts, reg.clients, reg)
    return project, company, ("title-alias" if (project or company) else "none")
