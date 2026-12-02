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
               registry.json, agents.<id>.cwd, the longest that contains it, and only if no other seat shares
               it), a worktree `.../wt/<seat>/...`, or `.../seats/<pm>/<seat>`. The seat resolves to the one
               project whose `pm`, `agents` or `team` names it or an ancestor, and to the company a seat or
               ancestor is named for (its name, or its name without a PM prefix, is a company slug). The parent
               chain is the registry's `parent` / `reports_to`, else what the seat's own directory implies
               (`.../seats/<pm>/<seat>` -> <pm>). A session-lost day conversation's `agent` is its session's cwd
               encoded ("/" -> "-"); it is decoded (decode_agent_dir) and resolved the same way.
  cwd          failing that, a path component equal to a project slug, alias, seat or repo basename, or to a
               company slug.
               The deepest matching component decides. A company always comes from the path.
  title-alias  a voice or recording conversation's title names exactly one project (or company) by slug or alias,
               as a whole word; failing that, its text does.
  none         anything weaker or ambiguous: project and company stay NULL. Nothing is guessed.
"""
import json
import os
import re
from pathlib import Path

try:
    from scripts import tier_rule as _tier_rule
except ImportError:                                      # run from outside the checkout root
    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    from scripts import tier_rule as _tier_rule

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
        self.project_repos = {}               # slug -> {basename of its `repo`}: a working-directory name only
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
        pms, repos = set(), {}
        for slug, p in (raw.items() if isinstance(raw, dict) else []):
            if isinstance(p, dict) and isinstance(p.get("pm"), str) and _norm(p["pm"]):
                pms.add(_norm(p["pm"]))
            if isinstance(p, dict) and isinstance(p.get("repo"), str) and p["repo"].strip():
                base = _norm(p["repo"].rstrip("/").rsplit("/", 1)[-1].removesuffix(".git"))
                if base:
                    repos[slug] = {base}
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
            entry["path_parent"] = _path_parent(entry["cwd"], aid)
            for name in (aid, a.get("name")):
                if isinstance(name, str) and _norm(name):
                    agents.setdefault(_norm(name), entry)
        reg = cls(projects, seats, clients, people, operator, {a for a in op if a}, agents)
        reg.project_pms = pms
        reg.project_repos = repos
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
SEAT_PREFIXES = ("pm-",)       # a PM seat named after its client: "pm-<client slug>"
TOP_TIERS = ("t0", "t1")


def _seats_tail(cwd):
    """(pm, seat) from a `.../seats/<pm>/<seat>/...` path; (pm, None) for `.../seats/<pm>`; else (None, None)."""
    parts = Path(cwd or "").parts
    if "seats" not in parts:
        return None, None
    i = len(parts) - 1 - parts[::-1].index("seats")
    pm = parts[i + 1] if len(parts) > i + 1 else None
    seat = parts[i + 2] if len(parts) > i + 2 else None
    return pm, seat


def _path_parent(cwd, seat_id):
    """A seat's parent as its own directory says: `.../seats/<pm>/<seat>` -> <pm> (most registry rows have no
    parent field)."""
    pm, seat = _seats_tail(cwd)
    if pm and seat and _norm(pm) != _norm(seat_id):
        return _norm(pm)
    return None


def parent_of(seat, reg):
    """The registry parent, else reports_to, else the parent its seat directory implies; None if unknown."""
    a = reg.agents.get(_norm(seat)) or {}
    return a.get("parent") or a.get("path_parent") or None


def _chain(seat, reg, first_parent=None):
    """[seat, parent, grandparent, ...]: registry or path parents, `first_parent` for an unregistered seat."""
    out, s = [], _norm(seat)
    while s and s not in out and len(out) < MAX_CHAIN:
        out.append(s)
        nxt = parent_of(s, reg)
        if nxt is None and len(out) == 1 and first_parent:
            nxt = _norm(first_parent)
        s = nxt
    return out


def project_for_seat(seat, reg, first_parent=None):
    """The one project a seat belongs to (its `pm`, `agents` or `team` names the seat or an ancestor), walking
    the parent chain; None when unknown or ambiguous."""
    for name in _chain(seat, reg, first_parent):
        hits = {slug for slug, members in reg.project_seats.items() if name in members}
        if hits:
            return _unique(hits)
    return None


def company_for_seat(seat, reg, first_parent=None):
    """The one company a seat chain is named for: a seat (or ancestor) whose name, or name without a PM prefix,
    is a company slug."""
    for name in _chain(seat, reg, first_parent):
        forms = {name} | {name[len(p):] for p in SEAT_PREFIXES if name.startswith(p)}
        hits = {slug for slug, names in reg.clients.items() if forms & names}
        if hits:
            return _unique(hits)
    return None


def link_seat(seat, reg, first_parent=None):
    """(project, company, link_how) for a seat id (a session-lost day conversation's agent)."""
    if not seat:
        return None, None, "none"
    p, c = project_for_seat(seat, reg, first_parent), company_for_seat(seat, reg, first_parent)
    return (p, c, "seat") if (p or c) else (None, None, "none")


def _is_home(path):
    return path.rstrip("/") == str(Path.home()).rstrip("/")


def seat_candidates(cwd, reg):
    """(seat, parent implied by the path) pairs a working directory belongs to, most specific first: a registry
    seat whose cwd contains it (only when that cwd belongs to ONE seat: a directory several seats share, like the
    orchestra root or a shared repo, says nothing), a worktree `.../wt/<seat>/...`, then `.../seats/<pm>/<seat>`
    and its pm. The home directory itself is never a seat."""
    if not cwd or _is_home(cwd):
        return []
    owners = {}
    for aid, a in reg.agents.items():
        ac = a.get("cwd")
        if ac and not _is_home(ac) and (cwd == ac or cwd.startswith(ac + "/")):
            owners.setdefault(ac, set()).add(id(a))
            owners.setdefault(("ids", ac), set()).add(aid)
    out = []
    dirs = [k for k in owners if isinstance(k, str)]
    if dirs:
        best = max(dirs, key=len)
        if len(owners[best]) == 1:
            out.append((sorted(owners[("ids", best)])[0], None))
    parts = Path(cwd).parts
    if "wt" in parts:
        i = len(parts) - 1 - parts[::-1].index("wt")
        if len(parts) > i + 1:
            out.append((parts[i + 1], None))
    pm, seat = _seats_tail(cwd)
    if seat:
        out.append((seat, pm))
    if pm:
        out.append((pm, None))
    seen, uniq = set(), []
    for c in out:
        if _norm(c[0]) not in seen:
            seen.add(_norm(c[0]))
            uniq.append(c)
    return uniq


# --- seat tier (a soft score signal: the operator types mostly to top-level panes, dev seats get mostly mail) --

def is_pm(seat, reg):
    a = reg.agents.get(_norm(seat)) or {}
    return _tier_rule.role_of(a) == "pm" or _norm(seat) in reg.project_pms   # the fleet's one PM rule


def seat_tier(seat, reg, implied_parent=None):
    """'dev' when the seat's parent (registry, its seat path, or `implied_parent` from the cwd) is a known PM;
    'top' for a PM or a T0/T1 seat; None otherwise. Only 'dev' scores (seat-tier); unknown is 0."""
    if not seat:
        return None
    if is_pm(seat, reg) or (reg.agents.get(_norm(seat)) or {}).get("tier") in TOP_TIERS:
        return "top"
    p = parent_of(seat, reg) or (_norm(implied_parent) if implied_parent else None)
    if p and is_pm(p, reg):
        return "dev"
    return None


def seat_tier_for_cwd(cwd, reg):
    """seat_tier of the first seat the working directory resolves to (seat_candidates); None when none does."""
    for seat, implied in seat_candidates(cwd or "", reg):
        if _norm(seat) in reg.agents or implied:
            return seat_tier(seat, reg, implied)
    return None


# --- session-lost day conversations: the dream day file's `agent` is the session's cwd, encoded -----------------

_ENC = re.compile(r"[/._]")
DAY_ROOTS = ("repos", "scripts", "wt")     # `<root>-<name>` decodes to ~/<root>/<name>


def _encode(path):
    return _ENC.sub("-", path.strip("/"))


def decode_agent_dir(agent, reg):
    """The working directory a day file's `agent` names (its path relative to home with "/" encoded as "-"):
    the one registry seat cwd that encodes to it, else `<root>-<name>` -> ~/<root>/<name>, else
    `seats-<pm>-<seat>` split at a known PM. None when nothing decodes (a temp dir, an empty agent)."""
    if not agent or agent.startswith("-"):
        return None
    home = str(Path.home()).rstrip("/")
    hits = set()
    for a in reg.agents.values():
        ac = a.get("cwd")
        if not ac or _is_home(ac):
            continue
        rel = ac[len(home) + 1:] if ac.startswith(home + "/") else None
        if (rel is not None and _encode(rel) == agent) or _encode(ac).endswith("-" + agent):
            hits.add(ac)
    if len(hits) == 1:
        return next(iter(hits))
    head, _, rest = agent.partition("-")
    if head in DAY_ROOTS and rest:
        return str(Path(home, head, rest))
    if head == "seats" and rest:
        for i in (m.start() for m in re.finditer("-", rest)):
            if is_pm(rest[:i], reg):
                return str(Path(home, "seats", rest[:i], rest[i + 1:]))
        return str(Path(home, "seats", rest))
    return None


def link_day_agent(agent, reg):
    """(project, company, link_how) for a session-lost day conversation: through its decoded cwd, else the agent
    as a seat id."""
    cwd = decode_agent_dir(agent, reg)
    if cwd:
        got = link_cli(cwd, reg)
        if got[2] != "none":
            return got
    return link_seat(agent, reg)


def day_agent_tier(agent, reg):
    cwd = decode_agent_dir(agent, reg)
    tier = seat_tier_for_cwd(cwd, reg) if cwd else None
    if tier is None and _norm(agent) in reg.agents:
        tier = seat_tier(agent, reg)
    return tier


def link_cli(cwd, reg):
    """(project, company, link_how) for a CLI session from its working directory."""
    if not cwd:
        return None, None, "none"
    path_project, path_company, how = _link_path(cwd, reg)
    for seat, implied in seat_candidates(cwd, reg):
        p, c = project_for_seat(seat, reg, implied), company_for_seat(seat, reg, implied)
        if p or c:
            return p, c or path_company, "seat"
    return path_project, path_company, how


def _link_path(cwd, reg):
    home = set(Path.home().parts)
    parts = [p for p in Path(cwd).parts if p not in home and p != os.sep]
    project = company = None
    for comp in reversed(parts):
        n = _norm(comp)
        if project is None:
            hits = {s for s, names in reg.projects.items() if n in names}
            hits |= {s for s, seats in reg.project_seats.items() if n in seats}
            hits |= {s for s, repos in reg.project_repos.items() if n in repos}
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
