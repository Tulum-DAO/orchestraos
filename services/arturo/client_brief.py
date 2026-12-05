"""What the fleet knows about one client, READ-ONLY, for Arturo's client_briefing tool: "brief me on X", and the
access question "X added us to their Meta account, but I don't see it".

Sources, each optional (a missing one is said, never guessed):
  - the client's folder <ORCHESTRA_DIR>/state/clients/<slug>/ (the newest brief's opening lines);
  - the people records (tasks.db `people`, ARTURO_PEOPLE_DB): who is on the client's side;
  - the obligations register (ACCOUNTABILITY_DB, else <ORCHESTRA_DIR>/state/accountability/obligations.db): what we
    promised them and what they owe, open rows only;
  - the owner's received messages (messages_read: gists only) from those people.
Every store is opened `mode=ro` + `PRAGMA query_only=1`, never through its writer.
"""
import json
import os
import re
import sqlite3
from contextlib import closing

from . import messages_read

PEOPLE_ENV = "ARTURO_PEOPLE_DB"
OBLIGATIONS_ENV = "ACCOUNTABILITY_DB"
OPEN = ("open", "offered", "handed", "delivered", "reply_offered")   # what is still moving (declined is not)
LOCK_WAIT_S = 1.0          # a store busy longer than this is left out of the answer, never a held call
MAX_PEOPLE = 6
MAX_OBLIGATIONS = 8
BRIEF_CHARS = 500
ACCESS_WORDS = ("access", "invite", "partner", "account", "meta", "facebook", "google", "stripe", "ads", "admin",
                "portfolio", "business manager", "upload", "connect", "pixel")

# The three checks for "they added us, I don't see it", per platform: never a tip alone (Arturo miss, 12-04).
ACCESS_CHECKS = {
    "meta": ("Which email or business the invite went to: it has to be the one you are logged into (ask them if "
             "nobody knows).",
             "Business settings > Requests (business.facebook.com/settings/requests): a partner or ad-account request "
             "waits there until someone accepts it.",
             "The business portfolio switcher, top left in Business Manager and Ads Manager: a shared account shows "
             "under their portfolio, not yours."),
    "google": ("Which Google login the invite went to: it has to be the one you are signed into.",
               "The invitation email, or Google Ads > Admin > Access and security (Users, and Managers for a "
               "manager-account link request) to accept it.",
               "The account switcher, top right in Google Ads: the client's account shows there once accepted."),
    "stripe": ("Which email the team invite went to: it has to be your Stripe login.",
               "The invite email's accept link (it expires); their Settings > Team shows it as pending until then.",
               "The account switcher, top left in the Stripe dashboard: their account shows there once accepted."),
}
ACCESS_CHECKS["other"] = ("Which email or login the invite went to: it has to be the one you use.",
                          "The platform's pending requests or invitations page, to accept it.",
                          "The account or workspace switcher: a shared account shows under theirs, not yours.")


def norm(s):
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def _data_dir():
    return os.environ.get("ORCHESTRA_DIR") or os.path.expanduser("~/.orchestra")


def clients_dir():
    return os.path.join(_data_dir(), "state", "clients")


def _ro(path):
    if not path or not os.path.exists(path):
        return None
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=LOCK_WAIT_S)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only=1")
    return conn


def resolve(client, base=None):
    """The client's folder slug for a spoken name ("Acme Rx" -> acmerx), or None. An exact match wins;
    else the one folder whose name starts with it (generation copies like <slug>-g2 never beat the plain slug)."""
    want = norm(client)
    if not want:
        return None
    try:
        names = sorted(os.listdir(base or clients_dir()))
    except OSError:
        return None
    exact = [n for n in names if norm(n) == want]
    if exact:
        return exact[0] if len(exact) == 1 else None          # acme-rx and acmerx both there: ambiguous, never a guess
    starts = [n for n in names if norm(n).startswith(want) and not re.search(r"-(g|gen)\d+$", n)]
    return starts[0] if len(starts) == 1 else None


def brief(slug, base=None):
    """The opening of the newest brief in the client's folder ('' when there is none)."""
    d = os.path.join(base or clients_dir(), slug)
    try:
        mds = sorted((os.path.getmtime(os.path.join(d, f)), f) for f in os.listdir(d)
                     if f.endswith(".md") and os.path.isfile(os.path.join(d, f)))
        if not mds:
            return ""
        with open(os.path.join(d, mds[-1][1]), encoding="utf-8", errors="replace") as f:
            text = f.read()
    except OSError:
        return ""
    m = re.search(r"read this first\s*\n(.*?)(\n## |\Z)", text, re.I | re.S)
    body = m.group(1) if m else re.sub(r"\A#[^\n]*\n", "", text)
    body = " ".join(body.split())
    return body[:BRIEF_CHARS].rsplit(" ", 1)[0] + " ..." if len(body) > BRIEF_CHARS else body


# A person's notes put them on the client's side only with one of these right before the name ("the team behind
# Acme Rx", "works with AcmeRX", "founder of acme-rx"); "a comparison against Acme Rx" is a mention, not a side.
AFFILIATION = (r"(?:behind|with|for|at|from|of|runs?|owns?|founded|founder|owner|ceo|cmo|cto|coo|client|partner"
               r"|agency|joined|represents?)")


def _name_re(n):
    toks = re.findall(r"[a-z0-9]+", (n or "").lower())
    return r"(?<![a-z0-9])" + r"[\s\-_.]*".join(map(re.escape, toks)) + r"(?![a-z0-9])" if toks else None


def _named(text, *names, affiliated=False):
    """True when the text names the client as whole words ("Acme Rx", "AcmeRX", "acme-rx"; never "cinema" for
    "Ema"); affiliated=True also needs an AFFILIATION word at most two words before it."""
    low = (text or "").lower()
    for n in names:
        pat = _name_re(n)
        # the gap never crosses a sentence ("met at the expo. Acme Rx is a competitor" is no affiliation)
        gap = r"[^\w.;\n]+"
        lead = (r"\b" + AFFILIATION + gap + r"(?:[a-z0-9]+(?:'[a-z]+)?" + gap + r"){0,2}") if affiliated else ""
        if pat and re.search(lead + pat, low):
            return True
    return False


def _other_client(company, slug, base=None):
    """The person's company is ANOTHER client's folder (a Globex contact who mentions Acme is not on Acme's side)."""
    other = resolve(company, base) if company else None
    return bool(other) and norm(other) != norm(slug)


def people(slug, name, path=None):
    """The people on the client's side, from the people records: [(name, [aliases])]."""
    path = path or os.environ.get(PEOPLE_ENV) or os.path.join(_data_dir(), "state", "tasks.db")
    try:
        conn = _ro(path)
        if conn is None:
            return []
        with closing(conn):
            rows = conn.execute("SELECT name, aliases, company, company_slugs, context FROM people WHERE merged_into IS NULL"
                                " ORDER BY COALESCE(last_contact, updated_at) DESC").fetchall()
    except sqlite3.Error:
        return []
    out = []
    for r in rows:
        own = " ".join(str(r[c] or "") for c in ("company", "company_slugs"))
        side = _named(own, slug, name) or (_named(r["context"], slug, name, affiliated=True)
                                           and not _other_client(r["company"], slug))
        if side and r["name"] and r["name"] not in [n for n, _ in out]:
            out.append((r["name"], _aliases(r["aliases"])))
    return out[:MAX_PEOPLE]


def _aliases(raw):
    try:
        got = json.loads(raw) if raw else []
    except ValueError:
        return []
    return [a for a in got if isinstance(a, str)] if isinstance(got, list) else []


def _key(name):
    return " ".join(re.sub(r"[^a-z0-9 ]", " ", (name or "").lower()).split())


def same_person(person, known):
    """A register row's person is one of ours: the full name or an alias matches, or the REGISTER has only a first name
    and it is one of ours ("Dana" in the register, "Dana Hale" on our side). Never the other way: our "Dana" is not
    the register's "Dana Whitfield", who may be someone else's."""
    p = _key(person)
    for n in known:
        k = _key(n)
        if p and k and (p == k or (len(p.split()) == 1 and p == k.split()[0])):
            return True
    return False


def obligations(known, slug, name, path=None):
    """Open register rows with one of those people (names and aliases), or that name the client."""
    path = path or os.path.expanduser(os.environ.get(OBLIGATIONS_ENV) or
                                      os.path.join(_data_dir(), "state", "accountability", "obligations.db"))
    try:
        conn = _ro(path)
        if conn is None:
            return []
        with closing(conn):
            work = ("kind" in {c[1] for c in conn.execute("PRAGMA table_info(obligations)")})
            rows = conn.execute(f"SELECT person, what, direction, status, by_when FROM obligations WHERE status IN "
                                f"({','.join('?' * len(OPEN))})" + (" AND kind = 'work'" if work else "")
                                + " ORDER BY updated_at DESC", OPEN).fetchall()
    except sqlite3.Error:
        return []
    out = []
    for r in rows:
        if same_person(r["person"], known) or _named(r["what"], slug, name):
            out.append(dict(r))
    return out[:MAX_OBLIGATIONS]


SIDES = {"promised": "we promised", "asked": "they asked us", "owed": "they owe"}   # the register's directions


def _ob_line(r):
    side = SIDES.get(r["direction"], r["direction"] or "open")
    due = f", due {r['by_when']}" if r.get("by_when") else ""
    return f"- {r['person']}: {side}: {r['what']} ({r['status']}{due})"


def _messages(names):
    out = []
    for n in names:
        try:
            out += messages_read.search(sender=n, limit=3)        # the whole name: "Robert Hale", not every Robert
        except (messages_read.StoreUnavailable, sqlite3.Error):
            return []
    return sorted(out, key=lambda r: r.get("ts") or 0, reverse=True)[:5]


def access_checks(platform=None):
    """The three checks alone (what an access answer still says when the records cannot be read)."""
    plat = (platform or "").lower()
    plat = plat if plat in ACCESS_CHECKS else ("meta" if plat in ("facebook", "instagram") else "other")
    return "Check, in this order:\n" + "\n".join(f"{i}. {c}" for i, c in enumerate(ACCESS_CHECKS[plat], 1))


def briefing(client, topic="all", platform=None):
    """The briefing text. topic='access': what we know about access/invites for the client + the three checks."""
    slug = resolve(client)
    name = client.strip()
    side = people(slug or name, name)
    names = [n for n, _ in side]
    obs = obligations(names + [a for _, al in side for a in al], slug or name, name)
    msgs = _messages(names) if topic != "access" else []
    parts = []
    if topic == "access":
        about = [r for r in obs if any(w in r["what"].lower() for w in ACCESS_WORDS)]
        parts.append(f"Access check: {name}" + (f" on {platform}" if platform else "") + ".")
        if about:
            parts.append("What we know:\n" + "\n".join(_ob_line(r) for r in about))
        else:
            parts.append("What we know: nothing in our records says when the invite was sent or to which email.")
        if names:
            parts.append("Their side: " + ", ".join(names) + ".")
        parts.append(access_checks(platform))
        return "\n".join(parts)
    if slug:
        b = brief(slug)
        if b:
            parts.append(f"Brief ({slug}): {b}")
    if names:
        parts.append("Their side: " + ", ".join(names) + ".")
    if obs:
        parts.append("Open with them:\n" + "\n".join(_ob_line(r) for r in obs))
    if msgs:
        parts.append("Recent messages:\n" + messages_read.say_rows(msgs, ""))
    if not parts:
        return f"No records found for '{name}' (no client folder, people, obligations or messages)."
    return "\n".join(parts)
