"""client_briefing reads the client's own records (Arturo miss, 12-04: every run failed on a module the install never
had, and an access question got a generic tip after 83 s of silence)."""
import importlib.util
import os
import pathlib
import sqlite3

import pytest

from services.arturo import client_brief as cb


@pytest.fixture()
def data(tmp_path, monkeypatch):
    monkeypatch.setenv("ORCHESTRA_DIR", str(tmp_path))
    monkeypatch.setenv("ARTURO_MESSAGES_STORE", str(tmp_path / "none.db"))
    monkeypatch.delenv("ACCOUNTABILITY_DB", raising=False)
    monkeypatch.delenv("ARTURO_PEOPLE_DB", raising=False)
    c = tmp_path / "state" / "clients"
    for d in ("acmerx", "acmerx-g2", "northwind"):
        (c / d).mkdir(parents=True)
    (c / "acmerx" / "ACMERX-BRIEF.md").write_text("# AcmeRx brief\n\n## 0. Read this first\n1. They sell tablets online.\n"
                                                  "2. Careful compliance.\n\n## 1. The business\nlong text\n")
    db = sqlite3.connect(tmp_path / "state" / "tasks.db")
    db.execute("CREATE TABLE people (name TEXT, aliases TEXT, company TEXT, company_slugs TEXT, context TEXT,"
               " merged_into TEXT, last_contact TEXT, updated_at TEXT)")
    db.executemany("INSERT INTO people VALUES (?,?,?,?,?,?,?,?)", [
        ("Dana", "[]", None, None, "met on a call: Dana and Bob, the team behind Acme Rx", None, "2", "2"),
        ("Robert Hale", '["Bob Hale"]', "Brightline", None, "agency; works with AcmeRX on ads", None, "1", "1"),
        ("Someone Else", None, "Globex", None, "unrelated", None, "3", "3")])
    db.commit()
    ob = tmp_path / "state" / "accountability" / "obligations.db"
    ob.parent.mkdir(parents=True)
    o = sqlite3.connect(ob)
    o.execute("CREATE TABLE obligations (id TEXT, person TEXT, what TEXT, direction TEXT, status TEXT, by_when TEXT,"
              " updated_at INTEGER)")
    o.executemany("INSERT INTO obligations VALUES (?,?,?,?,?,?,?)", [
        ("1", "Bob Hale", "Get the intent audience uploaded into their Meta account", "promised", "offered",
         "2026-12-04 17:00", 5),
        ("2", "Dana", "Check whether retargeting is turned on in Meta", "owed", "open", None, 4),
        ("3", "Dana", "An old thing", "promised", "done", None, 3),
        ("4", "Someone Else", "Globex invoice", "promised", "open", None, 2),
        ("5", "Ann", "Give AcmeRX access to the intent data", "promised", "open", None, 1)])
    o.commit()
    return tmp_path


def test_a_spoken_name_resolves_to_the_clients_folder_never_a_generation_copy(data):
    assert cb.resolve("Acme Rx") == "acmerx" and cb.resolve("acmeRX") == "acmerx"
    assert cb.resolve("north") == "northwind" and cb.resolve("Initech") is None


def test_the_briefing_reads_the_brief_people_and_open_obligations(data):
    out = cb.briefing("Acme Rx")
    assert "They sell tablets online" in out and "long text" not in out
    assert "Their side: Dana, Robert Hale." in out and "Someone Else" not in out
    assert "Bob Hale: we promised: Get the intent audience uploaded into their Meta account (offered, due 2026-12-04 17:00)" in out
    assert "Dana: they owe: Check whether retargeting is turned on in Meta (open)" in out
    assert "Give AcmeRX access" in out                          # names the client, whoever it is with
    assert "An old thing" not in out and "Globex" not in out


def test_an_access_question_gets_what_we_know_and_the_three_checks(data):
    out = cb.briefing("Acme Rx", topic="access", platform="Meta")
    assert out.startswith("Access check: Acme Rx on Meta.")
    assert "uploaded into their Meta account" in out and "Business settings > Requests" in out
    assert "1. Which email" in out and "3. The business portfolio switcher" in out


def test_an_access_question_with_no_records_says_so_and_still_gives_the_checks(data):
    out = cb.briefing("Northwind", topic="access", platform="google")
    assert "nothing in our records says when the invite was sent" in out
    assert "Google Ads > Admin > Access and security" in out


def test_no_records_at_all_is_said_plainly(data):
    assert cb.briefing("Initech") == "No records found for 'Initech' (no client folder, people, obligations or messages)."


def test_the_stores_are_opened_read_only(data):
    conn = cb._ro(str(data / "state" / "tasks.db"))
    with pytest.raises(sqlite3.OperationalError):
        conn.execute("DELETE FROM people")


def _proxy(monkeypatch, tmp_path):
    monkeypatch.setenv("ORCHESTRA_DIR", str(tmp_path))
    spec = importlib.util.spec_from_file_location("arturo_proxy_brief",
                                                  pathlib.Path(__file__).resolve().parent / "arturo-proxy.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    # client_briefing is fleet-only (ARTURO-V3 P0.1): run these as the dashboard's verified fleet turn
    tok = mod._TEAM_TURN.set(mod._begin_team_turn(None, None, "fleet", None))
    monkeypatch.setattr(mod, "_test_fleet_token", tok, raising=False)
    return mod


def test_the_tool_never_imports_the_missing_module_and_answers(data, monkeypatch):
    P = _proxy(monkeypatch, data)
    monkeypatch.setattr(P, "_knowledge_lookup", lambda q: "No knowledge found")
    out = P.execute_tool("client_briefing", {"client": "Acme Rx"})
    assert "Briefing error" not in out and "Their side: Dana" in out
    out = P.execute_tool("client_briefing", {"client": "Acme Rx", "topic": "access", "platform": "meta"})
    assert "Business settings > Requests" in out
    spec = next(t for t in P.TOOLS if t["function"]["name"] == "client_briefing")["function"]
    assert spec["parameters"]["properties"]["topic"]["enum"] == ["all", "access"]
    assert "never answer an access question with a tip alone" in spec["description"]
    src = pathlib.Path(P.__file__).read_text()
    assert "import context_engine" not in src and "from context_engine" not in src


# ---- review round 1 ------------------------------------------------------------------------------------------------

def test_a_name_is_matched_as_whole_words_never_inside_another_word():
    assert cb._named("Give AcmeRX access", "acmerx", "Acme Rx") and cb._named("the team behind acme-rx", "x", "Acme Rx")
    assert not cb._named("renew the cinema subscription", "ema", "Ema")


def test_a_contact_of_another_client_who_mentions_this_one_is_not_on_its_side(data):
    import sqlite3 as _s
    db = _s.connect(data / "state" / "tasks.db")
    db.execute("INSERT INTO people VALUES ('Gil Rivals', NULL, 'Northwind', NULL, 'competitor comparison against Acme Rx',"
               " NULL, '9', '9')")
    db.commit()
    assert "Gil Rivals" not in [n for n, _ in cb.people("acmerx", "Acme Rx")]


def test_two_folders_with_the_same_name_are_ambiguous(data):
    (data / "state" / "clients" / "acme-rx").mkdir()
    assert cb.resolve("Acme Rx") is None


def test_a_mere_mention_is_not_a_side_even_when_the_company_has_no_folder_or_an_ambiguous_one(data):
    import sqlite3 as _s
    (data / "state" / "clients" / "initech").mkdir()
    (data / "state" / "clients" / "ini-tech").mkdir()
    db = _s.connect(data / "state" / "tasks.db")
    db.executemany("INSERT INTO people VALUES (?, NULL, ?, NULL, ?, NULL, '9', '9')", [
        ("Nora Nofolder", "Hooli", "competitor comparison against Acme Rx"),
        ("Ida Ambig", "Initech", "pricing notes vs Acme Rx and others"),
        ("Cal Company", "AcmeRX", "billing contact"),
        ("Fay Founder", None, "founder of Acme Rx")])
    db.commit()
    side = [n for n, _ in cb.people("acmerx", "Acme Rx")]
    assert "Nora Nofolder" not in side and "Ida Ambig" not in side
    assert "Cal Company" in side and "Fay Founder" in side


def test_our_lone_first_name_never_takes_a_fuller_name_from_the_register():
    assert cb.same_person("Dana", ["Dana Hale"])                    # the register only had the first name
    assert not cb.same_person("Dana Whitfield", ["Dana"])           # someone else's Dana
    assert cb.same_person("Bob Hale", ["Robert Hale", "Bob Hale"])  # an alias


def test_messages_are_searched_by_the_whole_name(monkeypatch):
    asked = []
    monkeypatch.setattr(cb.messages_read, "search", lambda sender=None, limit=3, **k: asked.append(sender) or [])
    cb._messages(["Robert Hale", "Dana"])
    assert asked == ["Robert Hale", "Dana"]


def test_a_locked_store_is_waited_on_for_at_most_a_second():
    assert cb.LOCK_WAIT_S <= 1.0


# ---- final gate --------------------------------------------------------------------------------------------------

def test_each_register_direction_is_read_out_as_what_it_means():
    row = {"person": "Dana", "what": "send the audit", "status": "open", "by_when": None}
    assert cb._ob_line({**row, "direction": "asked"}) == "- Dana: they asked us: send the audit (open)"
    assert cb._ob_line({**row, "direction": "owed"}) == "- Dana: they owe: send the audit (open)"
    assert cb._ob_line({**row, "direction": "promised"}) == "- Dana: we promised: send the audit (open)"


def test_an_access_answer_never_depends_on_the_message_store(data, monkeypatch):
    def boom(**k):
        raise sqlite3.OperationalError("database is locked")
    monkeypatch.setattr(cb.messages_read, "search", boom)
    assert "Business settings > Requests" in cb.briefing("Acme Rx", topic="access", platform="meta")
    assert "Their side" in cb.briefing("Acme Rx")                 # a locked message store drops only the messages


def test_a_brief_that_is_a_folder_or_unreadable_is_skipped(data):
    (data / "state" / "clients" / "northwind" / "ODD.md").mkdir()
    assert cb.brief("northwind") == ""


def test_the_proxy_still_gives_the_checks_when_the_records_fail(data, monkeypatch):
    P = _proxy(monkeypatch, data)
    monkeypatch.setattr(cb, "briefing", lambda *a, **k: 1 / 0)
    out = P.execute_tool("client_briefing", {"client": "Acme Rx", "topic": "access", "platform": "meta"})
    assert "could not be read" in out and "Business settings > Requests" in out


def test_an_unverified_caller_never_gets_a_client_briefing(data, monkeypatch):
    """Audit 2 P0: with no verified fleet turn (a voice line with no record, a raw loopback call) the tool is refused
    before it reads a record."""
    P = _proxy(monkeypatch, data)
    P._TEAM_TURN.reset(P._test_fleet_token)
    monkeypatch.setattr(cb, "briefing", lambda *a, **k: (_ for _ in ()).throw(AssertionError("read a client record")))
    out = P.execute_tool("client_briefing", {"client": "Acme Rx"})
    assert out.startswith("NOT RUN") and "Dana" not in out


def test_an_affiliation_never_reaches_across_a_sentence_and_never_hangs():
    import time
    assert not cb._named("met at the expo. acme rx is a competitor", "acmerx", "Acme Rx", affiliated=True)
    assert cb._named("the team behind acme rx", "acmerx", "Acme Rx", affiliated=True)
    t = time.time()
    cb._named("with " + "'" * 300 + " x", "acmerx", "Acme Rx", affiliated=True)
    assert time.time() - t < 0.5


def test_personal_register_rows_never_reach_a_client_briefing(data):
    o = sqlite3.connect(data / "state" / "accountability" / "obligations.db")
    o.execute("ALTER TABLE obligations ADD COLUMN kind TEXT NOT NULL DEFAULT 'work'")
    o.execute("INSERT INTO obligations VALUES ('7', 'Dana', 'Dinner on Sunday', 'promised', 'open', NULL, 9, 'personal')")
    o.commit()
    out = cb.briefing("Acme Rx")
    assert "Dinner on Sunday" not in out and "retargeting" in out
