"""approval.py retitle: a SILENT title change on a pending card (gm msg_94884b0c).

First use: a reminder sweep renamed a person card ("still open: ..."); its author restores the person title with no
push. So retitle:
- keeps the row and its status (pending stays pending; never pending-again, never an answer cleared);
- sets the new title (`question`, and a menu card's menu.question) and keeps the old one on a RETITLED history line;
- touches nothing a notifier reads (notified_at, created_at, expires_at) and calls no notifier;
- is the patch circle: the author, its current generation, or gm; and refuses cards whose text it must not own
  (not pending, safety-gate, human_task, bridged, multi-part, secure form, Connect).

Hermetic: tmp tasks.db + registry beside it, tmp HOME, ntfy fenced.
"""
import json
import os
import sqlite3
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import pytest  # noqa: E402

from approval_schema import ApprovalStore  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
NO_NTFY = "/nonexistent/ntfy-token-for-tests"
LIVE_ARMED = "m20260825_answer_attribution,m20260825_human_task,m20261010_card_retire"
REG_DDL = """
CREATE TABLE lineages (root TEXT PRIMARY KEY);
CREATE TABLE generations (id INTEGER PRIMARY KEY AUTOINCREMENT, root TEXT NOT NULL, generation INTEGER NOT NULL,
  promoted_at TEXT, retired_at TEXT, UNIQUE(root, generation));
CREATE TABLE canonical (root TEXT PRIMARY KEY, generation_id INTEGER NOT NULL, tmux_session TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'online');
"""
TITLE = "Start posting the videos Alex approved"
SWEPT = "still open: Start posting the videos Alex approved"


def _registry(d):
    """intake: g5 retired, g6 canonical. gm: g102 canonical. postcall: g3 canonical."""
    c = sqlite3.connect(os.path.join(d, "orchestra-registry.db"))
    c.executescript(REG_DDL)
    for root, gens, cur in (("intake", (5, 6), 6), ("gm", (101, 102), 102), ("postcall", (3,), 3)):
        for n in gens:
            gid = c.execute("INSERT INTO generations(root, generation, promoted_at, retired_at) VALUES (?,?,?,?)",
                            [root, n, "2026-11-01T00:00:00+00:00",
                             None if n == cur else "2026-10-31T00:00:00Z"]).lastrowid
            if n == cur:
                c.execute("INSERT INTO canonical VALUES (?,?,?, 'online')", (root, gid, root))
    c.commit()
    c.close()


@pytest.fixture(autouse=True)
def fenced(tmp_path, monkeypatch):
    h = tmp_path / "home"
    (h / "runtime").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(h))
    monkeypatch.setenv("NTFY_TOKEN_FILE", NO_NTFY)
    monkeypatch.setenv("ORCHESTRA_DIR", str(tmp_path / "orch"))
    monkeypatch.setenv("OUTWARD_LEDGER_PATH", str(tmp_path / "outward-actions.db"))
    monkeypatch.setenv("ORCHESTRA_CONFIG", str(tmp_path / "none.toml"))
    monkeypatch.setenv("APPROVAL_DDL_ARMED", LIVE_ARMED)
    return h


@pytest.fixture
def store(tmp_path, monkeypatch):
    _registry(str(tmp_path))
    s = ApprovalStore(db_path=str(tmp_path / "tasks.db"))
    s.migrate()
    monkeypatch.setenv("APPROVAL_DB_PATH", s.db_path)
    return s


def _row(store, rid):
    c = sqlite3.connect(store.db_path)
    c.row_factory = sqlite3.Row
    try:
        return dict(c.execute("SELECT * FROM approval_requests WHERE id=?", [rid]).fetchone())
    finally:
        c.close()


def _set(store, rid, **cols):
    c = sqlite3.connect(store.db_path)
    try:
        c.execute(f"UPDATE approval_requests SET {', '.join(f'{k}=?' for k in cols)} WHERE id=?",
                  [*cols.values(), rid])
        c.commit()
    finally:
        c.close()


def _card(store, author="intake-g6", question=SWEPT, **kw):
    kw.setdefault("options", ["Done", "Not now"])
    return store.create(from_agent=author, question=question, worker_kind="pane",
                        summary="Alex approved six videos on the call.", **kw)


# ------------------------------------------------------------------ silent, in place
def test_a_pending_card_takes_the_new_title_silently_with_history(store):
    rid = _card(store)
    _set(store, rid, notified_at="2027-01-01T08:00:00+00:00")
    before = _row(store, rid)
    ok, why, changed = store.retitle(rid, "intake-g6", TITLE, now_iso="2027-01-01T14:10:00Z")
    assert ok and changed, why
    after = _row(store, rid)
    assert after["question"] == TITLE and after["status"] == "pending"
    assert after["summary"].endswith(f"— RETITLED 2027-01-01T14:10:00Z by intake-g6 (no push): title was: {SWEPT}")
    moved = {k for k in before if before[k] != after[k]}
    assert moved == {"question", "summary"}, f"nothing a notifier reads moved: {moved}"


def test_a_menu_card_shows_the_new_title_in_its_own_question(store):
    rid = _card(store, kind="menu", menu={"question": SWEPT, "options": ["Done", "Not now"]})
    assert store.retitle(rid, "intake-g6", TITLE)[0]
    assert json.loads(_row(store, rid)["menu"])["question"] == TITLE


def test_the_same_title_again_writes_nothing(store):
    rid = _card(store, question=TITLE)
    before = _row(store, rid)
    assert store.retitle(rid, "intake-g6", f"  {TITLE} ") == (True, None, False)
    assert _row(store, rid) == before


def test_an_empty_title_is_refused(store):
    rid = _card(store)
    ok, why, _ = store.retitle(rid, "intake-g6", "   ")
    assert not ok and "title is required" in why


# ------------------------------------------------------------------ who may
def test_gm_and_the_authors_root_may_retitle(store):
    rid = _card(store)
    assert store.retitle(rid, "gm", TITLE)[0]
    assert store.retitle(rid, "intake", SWEPT)[0]


@pytest.mark.parametrize("caller", ["postcall", "intake-g5"])
def test_another_seat_or_a_retired_generation_is_refused(store, caller):
    rid = _card(store)
    before = _row(store, rid)
    ok, why, _ = store.retitle(rid, caller, TITLE)
    assert not ok and why
    assert _row(store, rid) == before


# ------------------------------------------------------------------ what it refuses
@pytest.mark.parametrize("status", ["answered", "resumed", "discarded", "retired", "expired"])
def test_only_a_pending_card_is_retitled(store, status):
    rid = _card(store)
    _set(store, rid, status=status)
    ok, why, _ = store.retitle(rid, "intake-g6", TITLE)
    assert not ok and "not pending" in why
    assert _row(store, rid)["question"] == SWEPT


@pytest.mark.parametrize("kw, word", [
    ({"kind": "human_task", "options": None}, "human_task"),
    ({"kind": "secret_form"}, "secure form"),
    ({"kind": "connect"}, "Connect"),
    ({"kind": "menu", "origin": "menu_bridge", "menu": {"question": SWEPT, "source_session": "intake"}}, "bridged"),
    ({"kind": "menu", "menu": {"question": SWEPT, "parts": [{"question": "a"}, {"question": "b"}]}}, "multi-part"),
])
def test_cards_whose_text_belongs_elsewhere_are_refused(store, kw, word):
    rid = _card(store, **kw)
    ok, why, _ = store.retitle(rid, "intake-g6", TITLE)
    assert not ok and word in why, why
    assert _row(store, rid)["question"] == SWEPT


@pytest.mark.parametrize("kw, word", [
    ({"origin": "gate"}, "safety-gate"),
    ({"origin": "headless"}, "headless"),
    ({"op_key": "menu:intake:1"}, "bridged"),
])
def test_gate_headless_and_terminal_menu_cards_are_refused(store, kw, word):
    rid = _card(store, **kw)
    ok, why, _ = store.retitle(rid, "intake-g6", TITLE)
    assert not ok and word in why, why


def test_an_unreadable_menu_is_refused(store):
    rid = _card(store, kind="menu", menu={"question": SWEPT})
    _set(store, rid, menu="{not json")
    ok, why, _ = store.retitle(rid, "intake-g6", TITLE)
    assert not ok and "not a JSON object" in why


def test_a_menu_with_no_question_key_keeps_its_menu(store):
    rid = _card(store, kind="menu", menu={"options": ["Done", "Not now"]})
    before = _row(store, rid)["menu"]
    assert store.retitle(rid, "intake-g6", TITLE)[0]
    assert _row(store, rid)["menu"] == before and _row(store, rid)["question"] == TITLE


# ------------------------------------------------------------------ outward cards keep their words (review r1)
@pytest.mark.parametrize("evidence", [{"action": {"kind": "email"}}, {"send": {"to": "x"}}, {"send_approval": True}])
def test_a_card_that_runs_something_outward_is_refused(store, evidence):
    rid = _card(store, evidence=json.dumps(evidence))
    ok, why, _ = store.retitle(rid, "intake-g6", TITLE)
    assert not ok and "outward" in why, why
    assert _row(store, rid)["question"] == SWEPT


def test_unreadable_evidence_is_refused(store):
    rid = _card(store)
    _set(store, rid, evidence="{not json")
    ok, why, _ = store.retitle(rid, "intake-g6", TITLE)
    assert not ok and "outward" in why


@pytest.mark.parametrize("held, word", [(True, "ledger row"), (None, "cannot be read")])
def test_a_ledger_held_or_unreadable_ledger_card_is_refused(store, held, word):
    rid = _card(store)
    ok, why, _ = store.retitle(rid, "intake-g6", TITLE, ledger_has_card=lambda r: held)
    assert not ok and word in why, why
    assert _row(store, rid)["question"] == SWEPT


def test_a_superseded_card_is_refused(store):
    rid = _card(store)
    _set(store, rid, superseded_by="apr_newer")
    ok, why, _ = store.retitle(rid, "intake-g6", TITLE)
    assert not ok and "superseded" in why


def test_a_menu_that_changed_under_us_is_not_overwritten(store, monkeypatch):
    import seat_identity
    rid = _card(store, kind="menu", menu={"question": SWEPT})
    real = seat_identity.may_patch

    def racing(reg, caller, author):
        _set(store, rid, menu=json.dumps({"question": SWEPT, "options": ["changed"]}))
        return real(reg, caller, author)
    monkeypatch.setattr(seat_identity, "may_patch", racing)
    ok, why, _ = store.retitle(rid, "intake-g6", TITLE)
    assert not ok and "changed under us" in why
    assert json.loads(_row(store, rid)["menu"])["options"] == ["changed"]


def test_cli_asks_the_outward_ledger(store, monkeypatch, capsys):
    import approval
    monkeypatch.setattr(approval, "_caller_identities", lambda: {"intake-g6"})
    monkeypatch.setattr(approval, "_ledger_has_card", lambda rid: True)
    rid = _card(store)
    assert approval.main(["retitle", "--id", rid, "--from", "intake-g6", "--title", TITLE]) == 4
    assert "ledger row" in capsys.readouterr().err
    assert _row(store, rid)["question"] == SWEPT


def test_evidence_that_changed_under_us_is_not_overwritten(store, monkeypatch):
    """An outward mirror landing between the read and the write: the compare-and-set sees it."""
    import seat_identity
    rid = _card(store)
    real = seat_identity.may_patch

    def racing(reg, caller, author):
        _set(store, rid, evidence=json.dumps({"action": {"kind": "email"}}))
        return real(reg, caller, author)
    monkeypatch.setattr(seat_identity, "may_patch", racing)
    ok, why, _ = store.retitle(rid, "intake-g6", TITLE)
    assert not ok and "changed under us" in why
    assert _row(store, rid)["question"] == SWEPT


def test_cli_interposer_guard_refuses_a_from_that_is_not_the_caller(store, monkeypatch, capsys):
    import approval
    monkeypatch.setattr(approval, "_caller_identities", lambda: {"postcall"})
    rid = _card(store)
    assert approval.main(["retitle", "--id", rid, "--from", "intake-g6", "--title", TITLE]) == 4
    assert "REFUSED" in capsys.readouterr().err
    assert _row(store, rid)["question"] == SWEPT


def test_a_title_that_changed_under_us_is_not_overwritten(store, monkeypatch):
    import seat_identity
    rid = _card(store)
    real = seat_identity.may_patch

    def racing(reg, caller, author):
        _set(store, rid, question="retitled by someone else meanwhile")
        return real(reg, caller, author)
    monkeypatch.setattr(seat_identity, "may_patch", racing)
    ok, why, _ = store.retitle(rid, "intake-g6", TITLE)
    assert not ok and "changed under us" in why
    assert _row(store, rid)["question"] == "retitled by someone else meanwhile"


# ------------------------------------------------------------------ CLI: no notifier
def test_cli_retitle_pushes_nothing(store, monkeypatch, capsys):
    import approval
    import approval_notify
    calls = []
    for name in ("notify", "repush_notify"):
        if hasattr(approval_notify, name):
            monkeypatch.setattr(approval_notify, name, lambda *a, **k: calls.append(a) or "sent")
    monkeypatch.setattr(approval, "_caller_identities", lambda: {"intake-g6"})
    rid = _card(store)
    assert approval.main(["retitle", "--id", rid, "--from", "intake-g6", "--title", TITLE]) == 0
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert out == {"id": rid, "card": "retitled", "push": "none"}
    assert calls == [], "retitle called a notifier"
    assert _row(store, rid)["question"] == TITLE


def _cli(store, tmp_path, *args):
    env = {**os.environ, "APPROVAL_DB_PATH": store.db_path, "HOME": os.environ["HOME"],
           "NTFY_TOKEN_FILE": NO_NTFY, "WATCH_GATEWAY_URL": "http://127.0.0.1:9",
           "ORCHESTRA_DIR": str(tmp_path / "orch"), "OUTWARD_LEDGER_PATH": str(tmp_path / "outward-actions.db"),
           "ORCHESTRA_CONFIG": str(tmp_path / "none.toml"), "APPROVAL_DDL_ARMED": LIVE_ARMED}
    env.pop("TMUX_PANE", None)
    env.pop("TMUX", None)
    return subprocess.run([sys.executable, os.path.join(HERE, "approval.py"), *args],
                          capture_output=True, text=True, env=env, timeout=60)


def test_cli_refuses_a_foreign_seat_and_a_questionnaire(store, tmp_path):
    rid = _card(store)
    p = _cli(store, tmp_path, "retitle", "--id", rid, "--from", "postcall", "--title", TITLE)
    assert p.returncode == 4 and "REFUSED" in p.stderr, (p.returncode, p.stdout, p.stderr)
    assert _row(store, rid)["question"] == SWEPT
    p = _cli(store, tmp_path, "retitle", "--id", "qnr_0000", "--from", "intake-g6", "--title", TITLE)
    assert p.returncode == 4 and "apr_" in p.stderr
