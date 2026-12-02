"""Who said it, and which project/company a conversation belongs to (plan step 2), from the data files only.

Registry, read from $ORCHESTRA_DIR/state:
  knowledge/projects.json   slug -> {name, aliases, agents}
  clients/<slug>/client.json  one directory per company (the directory name and the file's own slug both count)
  knowledge/people.json     slug -> {full_name, aliases}
The operator (the human whose words the CLI turns are) is never named in code: the slug is $QUOTES_OPERATOR
(default "operator"), the aliases are $QUOTES_OPERATOR_ALIASES (comma separated), the people.json entry for that
slug if there is one, and the literal "operator".

Links are per conversation and record how they were made (`link_how`):
  seat         a CLI session's working directory is a seat's: a fleet registry agent's cwd ($ORCHESTRA_DIR/
               registry.json, agents.<id>.cwd, the longest that contains it), a worktree `.../wt/<seat>/...`, or
               `.../seats/<pm>/<seat>`. The seat resolves to the one project whose `pm`, `agents` or `team` names
               it, else its registry parent (`parent`, else `reports_to`), and so on up the chain.
               Session-lost day conversations resolve their agent the same way.
  cwd          failing that, a path component equal to a project slug, alias or seat, or to a company slug.
               The deepest matching component decides. A company always comes from the path.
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
    def __init__(self, projects, project_seats, clients, people, operator, operator_aliases, agents=None):
        self.projects = projects              # slug -> set of normalised names (slug, name, aliases)
        self.project_seats = project_seats    # slug -> set of seat ids (cwd only)
        self.clients = clients                # slug -> set of normalised names
        self.people = people                  # slug -> set of normalised names
        self.operator = operator
        self.operator_aliases = operator_aliases
        self.agents = agents or {}            # seat id -> {"cwd", "parent", "role", "tier"} from the fleet registry
        self.project_pms = set()              # the `pm` of every project
        self._label_index = None
        self._patterns = {}
        self._third = None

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
            members = list(p.get("agents") or []) + list(p.get("team") or []) + [p.get("pm")]
            seats[slug] = {_norm(a) for a in members if isinstance(a, str) and _norm(a)}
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
        pms = set()
        for p in (raw.values() if isinstance(raw, dict) else []):
            if isinstance(p, dict) and isinstance(p.get("pm"), str) and _norm(p["pm"]):
                pms.add(_norm(p["pm"]))
        agents = {}
        rawr = _load(od / "registry.json", {})
        rawa = rawr.get("agents") if isinstance(rawr, dict) else None
        for aid, a in (rawa.items() if isinstance(rawa, dict) else []):
            if not isinstance(a, dict):
                continue
            entry = {"cwd": os.path.expanduser(a["cwd"]).rstrip("/") if isinstance(a.get("cwd"), str) and a["cwd"]
                     else None,
                     "parent": _norm(a.get("parent") or a.get("reports_to")) or None,
                     "role": _norm(a.get("role")) or None, "tier": _norm(a.get("tier")) or None}
            for name in (aid, a.get("name")):
                if isinstance(name, str) and _norm(name):
                    agents.setdefault(_norm(name), entry)
        reg = cls(projects, seats, clients, people, operator, {a for a in op if a}, agents)
        reg.project_pms = pms
        return reg

    # --- speakers ---------------------------------------------------------------------------------------------

    @property
    def third_person_re(self):
        """The operator named in the third person ("per <alias>", "<alias>'s directive", "<ALIAS> DIRECTIVE"), a
        shape the operator does not type about themself: relayed or machine text. Built from the operator's
        aliases (env and people.json), never from a name in code; None when only the literal "operator" is known,
        since that word alone is ordinary prose."""
        if self._third is None:
            names = sorted((a for a in self.operator_aliases if a != "operator"), key=len, reverse=True)
            if not names:
                self._third = False
            else:
                alt = "|".join(re.escape(a).replace("\\ ", r"\s+") for a in names)
                self._third = re.compile(
                    r"\b(?:per|from|by|via|told|asked|tell|ask)\s+(?:" + alt + r")\b"
                    r"|\b(?:" + alt + r")(?:'s|\u2019s)?\s+(?:confirmed|said|says|wants|directive|approved|ruled|chose)\b",
                    re.IGNORECASE)
        return self._third or None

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


MAX_CHAIN = 8                  # registry parent hops before giving up (and the guard against a parent loop)


def project_for_seat(seat, reg):
    """The one project a seat belongs to, walking registry parents; None when unknown or ambiguous."""
    s, seen = _norm(seat), set()
    while s and s not in seen and len(seen) < MAX_CHAIN:
        seen.add(s)
        hits = {slug for slug, members in reg.project_seats.items() if s in members}
        if hits:
            return _unique(hits)
        s = (reg.agents.get(s) or {}).get("parent")
    return None


def link_seat(seat, reg):
    """(project, None, link_how) for a seat id (a session-lost day conversation's agent)."""
    p = project_for_seat(seat, reg) if seat else None
    return (p, None, "seat") if p else (None, None, "none")


def seat_candidates(cwd, reg):
    """Seat ids a working directory belongs to, most specific first."""
    out = []
    best = None
    for aid, a in reg.agents.items():
        ac = a.get("cwd")
        if ac and (cwd == ac or cwd.startswith(ac + "/")) and (best is None or len(ac) > len(best[1])):
            best = (aid, ac)
    if best:
        out.append(best[0])
    parts = Path(cwd).parts
    if "wt" in parts:
        i = len(parts) - 1 - parts[::-1].index("wt")
        out += list(parts[i + 1:i + 2])
    if "seats" in parts:
        i = len(parts) - 1 - parts[::-1].index("seats")
        out += list(parts[i + 1:i + 3][::-1])               # the seat first, then its pm directory
    return [c for n, c in enumerate(out) if c not in out[:n]]


# --- seat tier (a soft score signal: the operator types mostly to top-level panes, dev seats get mostly mail) --

DEV_TIERS = ("t2", "t3")


def is_pm(seat, reg):
    a = reg.agents.get(_norm(seat)) or {}
    return a.get("role") == "pm" or a.get("tier") == "t1" or _norm(seat) in reg.project_pms


def seat_tier(seat, reg):
    """'dev' for a seat under a PM (its registry parent is a PM: role pm, tier T1, or a project's pm) or whose own
    tier is T2/T3; 'top' for any other registered seat (gm, PMs, an assistant seat); None when unknown."""
    a = reg.agents.get(_norm(seat))
    if a is None:
        return None
    if a.get("tier") in DEV_TIERS or (a.get("parent") and is_pm(a["parent"], reg)):
        return "dev"
    return "top"


def seat_tier_for_cwd(cwd, reg):
    """seat_tier of the seat a working directory belongs to; an unregistered seat directory directly under a
    PM's directory (`.../seats/<pm>/<seat>`) is a dev seat."""
    if not cwd:
        return None
    for seat in seat_candidates(cwd, reg):
        if _norm(seat) in reg.agents:
            return seat_tier(seat, reg)
    parts = Path(cwd).parts
    if "seats" in parts:
        i = len(parts) - 1 - parts[::-1].index("seats")
        if len(parts) > i + 2 and is_pm(parts[i + 1], reg):
            return "dev"
    return None


def link_cli(cwd, reg):
    """(project, company, link_how) for a CLI session from its working directory."""
    if not cwd:
        return None, None, "none"
    seat_project = None
    for seat in seat_candidates(cwd, reg):
        seat_project = project_for_seat(seat, reg)
        if seat_project:
            break
    project, company, how = _link_path(cwd, reg)
    if seat_project:
        return seat_project, company, "seat"
    return project, company, how


def _link_path(cwd, reg):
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
