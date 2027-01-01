"""Links on cards and secure forms, the long-URL authoring guard, and the alphanumeric one-time code (kind code).

  L1  card_link.validate: https only (http only for localhost), <= 4096, no user@host, label <= 60, default label.
  L2  the authoring guard: a URL > 60 characters in a card's prose moves into the link (no link given) or is refused
      (a different one), and the prose says "(link below)". No raw long URL reaches a card's text.
  L3  approval.py request --link-url/--link-label: stored at evidence.link, served as the top-level `link` of the web
      feed row (approval.py pending --json) and the gateway's /pending-approvals and /approvals/{id}.
  L4  secret_request.py --link-url/--link-label: stored and served at menu.secret.link, with menu.secret.digits.
  L5  kind code: the same first-read delete, 10-minute expiry and sweep as otp; digits false.

Every test runs against a scratch data dir (ORCHESTRA_DIR) and a scratch approvals db (APPROVAL_DB_PATH). The URLs
are example.com placeholders, never a real client id.
"""
import asyncio
import json
import os
import sqlite3
import sys
import time

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import card_link  # noqa: E402
import secret_store as ss  # noqa: E402
from approval_schema import ApprovalStore  # noqa: E402

SEAT = "seat-a"
LONG = ("https://accounts.example.com/o/oauth2/v2/auth?client_id=example-client&redirect_uri=http%3A%2F%2F"
        "localhost%3A8085&response_type=code&scope=email&state=" + "a" * 40)
OTHER_LONG = "https://login.example.org/device/authorize?user_code=" + "b" * 60
SHORT = "https://example.com/help"


@pytest.fixture
def env(monkeypatch, tmp_path):
    data = tmp_path / "data"
    (data / "state").mkdir(parents=True)
    monkeypatch.setenv("ORCHESTRA_DIR", str(data))
    monkeypatch.delenv("ORCH_DIR", raising=False)
    db = data / "state" / "tasks.db"
    monkeypatch.setenv("APPROVAL_DB_PATH", str(db))
    monkeypatch.setenv("APPROVAL_DDL_ARMED", "all")
    monkeypatch.setenv("NTFY_TOKEN_FILE", str(tmp_path / "no-such-token"))   # nothing can push
    store = ApprovalStore(db_path=str(db))
    store.migrate()
    return {"store": store, "db": db, "root": data / "state" / "secrets", "tmp": tmp_path}


def _no_long_url_in_any_text(row):
    for k in ("question", "summary"):
        assert not card_link.has_long_url(row.get(k)), f"a long URL reached {k}: {row.get(k)!r}"
    menu = json.loads(row.get("menu") or "null") if isinstance(row.get("menu"), str) else row.get("menu")
    if isinstance(menu, dict):
        assert not card_link.has_long_url(menu.get("question"))
        spec = menu.get("secret") or {}
        assert not card_link.has_long_url(spec.get("purpose"))


# ---- L1: validate ----------------------------------------------------------------------------------------

def test_a_good_https_link_passes_with_its_label_or_the_default():
    assert card_link.validate(LONG, "Open Google sign-in") == {"url": LONG, "label": "Open Google sign-in"}
    assert card_link.validate(LONG, None)["label"] == card_link.DEFAULT_LABEL == "Open link"
    assert card_link.validate(LONG, "   ")["label"] == "Open link"
    assert card_link.validate("  " + SHORT + " ", " Open  help ") == {"url": SHORT, "label": "Open help"}


@pytest.mark.parametrize("url", ["http://localhost:8085/callback?code=x", "http://127.0.0.1/cb", "http://[::1]:9/cb"])
def test_http_is_allowed_only_to_this_machine(url):
    assert card_link.validate(url)["url"] == url


@pytest.mark.parametrize("url,why", [
    ("http://accounts.example.com/x", "https"),
    ("javascript:alert(1)", "https"),
    ("ftp://example.com/x", "https"),
    ("https://", "host"),
    ("https://accounts.example.com@evil.example.net/x", "user"),
    ("https://user:pw@example.com/x", "user"),  # pragma: allowlist secret
    ("https://example.com/a b", "whitespace"),
    ("https://example.com/‮x", "control"),
    ("https://example.com/" + "x" * 4090, "4096"),
    ("https://evil.example.net\\accounts.example.com/x", "backslash"),
    ("https://accounts.exa\u043cple.com/x", "ASCII"),          # a Cyrillic look-alike letter in the host
    ("https://[v1.x]/", "IPv6"),
    ("", "empty"),
    (None, "empty"),
])
def test_a_bad_url_is_refused_with_a_reason(url, why):
    with pytest.raises(card_link.LinkError) as e:
        card_link.validate(url, "Open")
    assert why in str(e.value)


def test_the_url_limit_is_4096_characters():
    url = "https://example.com/" + "x" * (4096 - len("https://example.com/"))
    assert len(url) == 4096 and card_link.validate(url)["url"] == url


@pytest.mark.parametrize("label,why", [("x" * 61, "60"), ("see https://example.com", "not a URL"),
                                       ("a\u0000b", "control"), (5, "text")])
def test_a_bad_label_is_refused(label, why):
    with pytest.raises(card_link.LinkError) as e:
        card_link.validate(SHORT, label)
    assert why in str(e.value)


def test_a_label_without_a_url_is_refused():
    with pytest.raises(card_link.LinkError):
        card_link.from_args(None, "Open")
    assert card_link.from_args(None, None) is None


def test_served_gives_exactly_url_and_label_or_nothing():
    assert card_link.served({"url": SHORT, "label": "Help", "extra": "x"}) == {"url": SHORT, "label": "Help"}
    for bad in (None, "x", {"url": "http://example.com"}, {"url": SHORT, "label": 7}, {"label": "x"}):
        assert card_link.served(bad) is None


# ---- L2: the authoring guard -----------------------------------------------------------------------------

def test_a_long_url_moves_into_the_link_and_the_prose_says_link_below():
    texts, link = card_link.guard_text({"question": "Connect Gmail?", "summary": f"Sign in here: {LONG}. Then paste."},
                                       None)
    assert link == {"url": LONG, "label": "Open link"}
    assert texts == {"question": "Connect Gmail?", "summary": "Sign in here: (link below). Then paste."}


def test_a_markdown_link_gives_its_words_as_the_label():
    texts, link = card_link.guard_text({"summary": f"Please [Open Google sign-in]({LONG}) now"}, None)
    assert link == {"url": LONG, "label": "Open Google sign-in"}
    assert texts["summary"] == "Please Open Google sign-in (link below) now"


def test_an_autolink_loses_its_brackets():
    texts, link = card_link.guard_text({"summary": f"go <{LONG}>"}, None)
    assert texts["summary"] == "go (link below)" and link["url"] == LONG


def test_the_same_url_as_the_given_link_is_replaced_and_the_link_kept():
    given = {"url": LONG, "label": "Open Google sign-in"}
    texts, link = card_link.guard_text({"summary": f"{LONG}\n{LONG}"}, given)
    assert link == given and texts["summary"] == "(link below)\n(link below)"


def test_a_different_long_url_with_a_link_given_is_refused():
    with pytest.raises(card_link.LinkError) as e:
        card_link.guard_text({"summary": f"see {OTHER_LONG}"}, {"url": LONG, "label": "x"},
                             {"summary": "--summary"})
    assert "--summary" in str(e.value) and "one link" in str(e.value)


def test_two_different_long_urls_with_no_link_are_refused():
    with pytest.raises(card_link.LinkError) as e:
        card_link.guard_text({"question": f"a {LONG}", "summary": f"b {OTHER_LONG}"}, None)
    assert "2 long URLs" in str(e.value)


def test_a_long_url_that_cannot_be_a_link_is_refused():
    with pytest.raises(card_link.LinkError) as e:
        card_link.guard_text({"summary": "http://accounts.example.com/" + "c" * 80}, None)
    assert "https" in str(e.value)


def test_short_urls_and_plain_text_are_left_alone():
    t = {"question": "Ship it?", "summary": f"Docs: {SHORT}. None.", "other": None}
    assert card_link.guard_text(t, None) == (t, None)


# ---- L3: approval.py request -----------------------------------------------------------------------------

def _request(env, monkeypatch, capsys, *args):
    import approval as A
    monkeypatch.setattr(A, "_store", lambda: env["store"])
    monkeypatch.setattr(A, "notify", lambda rid, store=None: None)
    rc = A.main(["request", *args])
    out = capsys.readouterr()
    return rc, (out.out.strip().splitlines() or [""])[-1], out.err


def test_request_stores_the_link_and_the_feed_serves_it_top_level(env, monkeypatch, capsys):
    import approval as A
    rc, rid, _ = _request(env, monkeypatch, capsys, "Connect Gmail?", "--from", SEAT, "--worker-kind", "pane",
                          "--link-url", LONG, "--link-label", "Open Google sign-in")
    assert rc == 0 and rid.startswith("apr_")
    row = env["store"].get(rid)
    assert json.loads(row["evidence"])["link"] == {"url": LONG, "label": "Open Google sign-in"}
    feed = A._feed_row(row)
    assert feed["link"] == {"url": LONG, "label": "Open Google sign-in"}


def test_request_moves_a_long_summary_url_into_the_link(env, monkeypatch, capsys):
    rc, rid, _ = _request(env, monkeypatch, capsys, f"Sign in at {LONG}", "--from", SEAT, "--worker-kind", "pane",
                          "--summary", f"Open {LONG} and approve.")
    assert rc == 0
    row = env["store"].get(rid)
    assert row["question"] == "Sign in at (link below)" and row["summary"] == "Open (link below) and approve."
    assert json.loads(row["evidence"])["link"] == {"url": LONG, "label": "Open link"}
    _no_long_url_in_any_text(row)


def test_request_refuses_a_second_long_url_and_files_nothing(env, monkeypatch, capsys):
    rc, _, err = _request(env, monkeypatch, capsys, "Connect?", "--from", SEAT, "--worker-kind", "pane",
                          "--link-url", LONG, "--summary", f"or {OTHER_LONG}")
    assert rc == 2 and "bad link" in err and "--summary" in err
    assert env["store"].pending_to_notify() == []


@pytest.mark.parametrize("extra", [["--link-label", "Open"], ["--link-url", "http://example.com/x"],
                                   ["--link-url", SHORT, "--link-label", "y" * 61]])
def test_request_refuses_a_bad_link(env, monkeypatch, capsys, extra):
    rc, _, err = _request(env, monkeypatch, capsys, "Connect?", "--from", SEAT, "--worker-kind", "pane", *extra)
    assert rc == 2 and "bad link" in err
    assert env["store"].pending_to_notify() == []


def test_a_menu_card_question_is_guarded_too(env, monkeypatch, capsys):
    menu = {"question": f"Pick one after {LONG}", "options": [{"n": "1", "label": "Done"}]}
    rc, rid, _ = _request(env, monkeypatch, capsys, "Pick one", "--from", SEAT, "--worker-kind", "pane",
                          "--menu-json", json.dumps(menu))
    assert rc == 0
    row = env["store"].get(rid)
    assert json.loads(row["menu"])["question"] == "Pick one after (link below)"
    assert json.loads(row["evidence"])["link"]["url"] == LONG


def test_options_synthesized_menu_keeps_the_guarded_question(env, monkeypatch, capsys):
    rc, rid, _ = _request(env, monkeypatch, capsys, f"Which? {LONG}", "--from", SEAT, "--worker-kind", "pane",
                          "--options", "A,B")
    assert rc == 0
    row = env["store"].get(rid)
    _no_long_url_in_any_text(row)
    assert json.loads(row["menu"])["question"] == "Which? (link below)"


def test_a_card_with_no_link_serves_link_null(env):
    import approval as A
    rid = env["store"].create(from_agent=SEAT, question="Ship it?", worker_kind="pane")
    assert A._feed_row(env["store"].get(rid))["link"] is None


def test_a_hand_written_bad_link_is_served_as_null(env):
    import approval as A
    rid = env["store"].create(from_agent=SEAT, question="Ship it?", worker_kind="pane",
                              evidence={"link": {"url": "javascript:alert(1)", "label": "x"}})
    assert A._feed_row(env["store"].get(rid))["link"] is None


# ---- L4: secure forms ------------------------------------------------------------------------------------

def _form(env, **kw):
    args = dict(seat=SEAT, name="GMAIL_CODE", kind="code", label="Paste the Google code", purpose="Gmail sign-in",
                store=env["store"])
    args.update(kw)
    return ss.request(**args)


def test_a_form_stores_its_link_and_digits_in_the_spec(env):
    rid = _form(env, link={"url": LONG, "label": "Open Google sign-in"})
    spec = ss.spec_of(env["store"].get(rid))
    assert spec["link"] == {"url": LONG, "label": "Open Google sign-in"} and spec["digits"] is False
    assert ss.spec_of(env["store"].get(_form(env, name="SMS_CODE", kind="otp")))["digits"] is True
    assert ss.spec_of(env["store"].get(_form(env, name="PW", kind="password")))["digits"] is False
    assert "link" not in ss.spec_of(env["store"].get(_form(env, name="PW2", kind="password")))


def test_a_long_url_in_a_forms_purpose_moves_into_its_link(env):
    rid = _form(env, purpose=f"Open {LONG} and paste the code it shows")
    row = env["store"].get(rid)
    spec = ss.spec_of(row)
    assert spec["link"] == {"url": LONG, "label": "Open link"}
    assert spec["purpose"] == "Open (link below) and paste the code it shows"
    _no_long_url_in_any_text(row)


def test_a_form_refuses_a_second_long_url(env):
    with pytest.raises(ss.SecretError) as e:
        _form(env, link={"url": LONG, "label": "x"}, purpose=f"or {OTHER_LONG}")
    assert e.value.code == "bad_link" and "--purpose" in e.value.detail
    assert env["store"].pending_to_notify() == []


def test_a_form_refuses_a_bad_link(env):
    with pytest.raises(ss.SecretError) as e:
        _form(env, link={"url": "http://accounts.example.com/x", "label": "x"})
    assert e.value.code == "bad_link"


def test_asking_again_with_a_new_link_files_a_new_form(env):
    a = _form(env, link={"url": LONG, "label": "x"})
    assert _form(env, link={"url": LONG, "label": "x"}) == a, "the same ask gives the same card"
    b = _form(env, link={"url": LONG + "b", "label": "x"})
    assert b != a and env["store"].get(a)["status"] != "pending"


def test_secret_request_cli_takes_the_link_and_kind_code(env, monkeypatch, capsys):
    import secret_request
    import approval
    monkeypatch.setattr(approval, "_caller_identities", lambda: {SEAT})
    monkeypatch.setattr("approval_notify.notify", lambda rid, store=None: None)
    assert secret_request.main(["--from", SEAT, "--name", "GMAIL_CODE", "--kind", "code", "--label", "Paste it",
                                "--link-url", LONG, "--link-label", "Open Google sign-in"]) == 0
    rid = capsys.readouterr().out.strip().splitlines()[-1]
    spec = ss.spec_of(env["store"].get(rid))
    assert spec["kind"] == "code" and spec["link"]["label"] == "Open Google sign-in" and spec["digits"] is False
    assert secret_request.main(["--from", SEAT, "--name", "X_CODE", "--kind", "code", "--label", "x",
                                "--link-label", "Open"]) == 2
    assert "bad_link" in capsys.readouterr().err


def test_the_web_feed_serves_the_forms_link_in_menu_secret_and_no_top_level_link(env):
    import approval as A
    rid = _form(env, link={"url": LONG, "label": "Open Google sign-in"})
    feed = A._feed_row(env["store"].get(rid))
    assert feed["menu"]["secret"]["link"] == {"url": LONG, "label": "Open Google sign-in"}
    assert feed["menu"]["secret"]["digits"] is False and feed["link"] is None


def test_the_web_feed_drops_a_hand_written_bad_form_link(env):
    import approval as A
    rid = _form(env)
    menu = json.loads(env["store"].get(rid)["menu"])
    menu["secret"]["link"] = {"url": "javascript:alert(1)", "label": "x"}
    con = sqlite3.connect(env["db"])
    con.execute("UPDATE approval_requests SET menu=? WHERE id=?", (json.dumps(menu), rid))
    con.commit()
    con.close()
    assert "link" not in A._feed_row(env["store"].get(rid))["menu"]["secret"]


# ---- L5: kind code ---------------------------------------------------------------------------------------

def test_code_is_a_kind_and_otp_still_is():
    assert "code" in ss.SECRET_KINDS and "otp" in ss.SECRET_KINDS
    assert set(ss.ONE_TIME_KINDS) == {"otp", "code"} and ss.DIGIT_KINDS == ("otp",)


def test_a_code_is_read_once_and_dies_after_ten_minutes(env):
    ss.submit(_form(env), {"value": "4/0AbCdEf-gh_IJ"}, store=env["store"], resume=False)
    assert ss.read(SEAT, "GMAIL_CODE") == "4/0AbCdEf-gh_IJ"
    assert not (env["root"] / SEAT / "GMAIL_CODE").exists()
    with pytest.raises(ss.SecretError):
        ss.read(SEAT, "GMAIL_CODE")
    ss.submit(_form(env, name="GMAIL_CODE2"), {"value": "XyZ-123"}, store=env["store"], resume=False)
    with pytest.raises(ss.SecretError) as e:
        ss.read(SEAT, "GMAIL_CODE2", now=time.time() + ss.OTP_TTL_S + 5)
    assert e.value.status == 410 and not (env["root"] / SEAT / "GMAIL_CODE2").exists()


def test_sweep_deletes_a_stale_code(env):
    ss.submit(_form(env, name="STALE_CODE"), {"value": "AbC"}, store=env["store"], resume=False)
    p = env["root"] / SEAT / "STALE_CODE"
    t = time.time() - ss.OTP_TTL_S - 5
    os.utime(p, (t, t))
    assert ss.sweep(store=env["store"])["deleted"] == [f"{SEAT}/STALE_CODE"] and not p.exists()


def test_a_new_code_keeps_no_copy_of_the_old(env):
    ss.submit(_form(env, name="CODE"), {"value": "AAA"}, store=env["store"], resume=False)
    ss.submit(_form(env, name="CODE"), {"value": "BBB"}, store=env["store"], resume=False)
    assert sorted(p.name for p in (env["root"] / SEAT).iterdir()) == ["CODE"]


def test_secret_read_cli_reads_a_code_once(env, monkeypatch, capsys):
    import secret_read
    import approval
    ss.submit(_form(env), {"value": "AbC-9"}, store=env["store"], resume=False)
    monkeypatch.setattr(approval, "_caller_identities", lambda: {SEAT})
    monkeypatch.setattr(sys.stdout, "isatty", lambda: False)
    assert secret_read.main(["GMAIL_CODE", "--seat", SEAT]) == 0
    assert capsys.readouterr().out == "AbC-9"
    assert secret_read.main(["GMAIL_CODE", "--seat", SEAT]) == 2


def test_a_code_value_is_alphanumeric_and_pasted_as_is(env):
    ss.submit(_form(env), {"value": "  4/0Ab-Cd_eF  "}, store=env["store"], resume=False)
    assert ss.read(SEAT, "GMAIL_CODE") == "  4/0Ab-Cd_eF  "


# ---- L3/L4 through the gateway ---------------------------------------------------------------------------

def _gw_call(monkeypatch, env, method, path, headers=None):
    import scripts.watch_gateway as G
    from aiohttp.test_utils import TestClient, TestServer
    monkeypatch.setattr(G, "resolve_principal", lambda request: {"id": "legacy", "label": "fleet", "scopes": ["*"]})
    monkeypatch.setattr(G, "_perm_pseudo_rows", lambda: [])

    async def go():
        async with TestClient(TestServer(G.build_app())) as c:
            r = await c.request(method, path, headers={"Authorization": "Bearer t", **(headers or {})})
            return r.status, await r.json()
    return asyncio.run(go())


CAN = {"X-Client-Capabilities": "hydrates-multipart, secret_form"}


def test_the_gateway_serves_a_cards_link_top_level_in_list_and_detail(env, monkeypatch):
    rid = env["store"].create(from_agent=SEAT, question="Connect?", worker_kind="pane",
                              evidence={"link": {"url": LONG, "label": "Open Google sign-in"}})
    plain = env["store"].create(from_agent=SEAT, question="Ship it?", worker_kind="pane")
    st, body = _gw_call(monkeypatch, env, "GET", "/pending-approvals")
    rows = {r["id"]: r for r in body["pending"]}
    assert rows[rid]["link"] == {"url": LONG, "label": "Open Google sign-in"}
    assert "link" not in rows[plain]            # absent = null: the list stays byte-identical for a card with none
    st, body = _gw_call(monkeypatch, env, "GET", f"/approvals/{rid}")
    assert st == 200 and body["approval"]["link"] == {"url": LONG, "label": "Open Google sign-in"}


def test_the_gateway_serves_a_forms_link_and_digits_in_menu_secret(env, monkeypatch):
    rid = _form(env, link={"url": LONG, "label": "Open Google sign-in"})
    otp = _form(env, name="SMS_CODE", kind="otp")
    st, body = _gw_call(monkeypatch, env, "GET", "/pending-approvals", CAN)
    rows = {r["id"]: r for r in body["pending"]}
    assert rows[rid]["menu"]["secret"]["link"] == {"url": LONG, "label": "Open Google sign-in"}
    assert rows[rid]["menu"]["secret"]["digits"] is False and "link" not in rows[rid]
    assert rows[otp]["menu"]["secret"]["digits"] is True and "link" not in rows[otp]["menu"]["secret"]
    st, body = _gw_call(monkeypatch, env, "GET", f"/approvals/{rid}", CAN)
    assert body["approval"]["menu"]["secret"]["link"]["url"] == LONG and body["approval"]["link"] is None


@pytest.mark.parametrize("bad", [{"url": "javascript:alert(1)", "label": "x"}, {"url": LONG, "label": 5}, "x"])
def test_the_gateway_drops_a_bad_stored_link_and_still_serves_the_card(env, monkeypatch, bad):
    rid = _form(env)
    card = env["store"].create(from_agent=SEAT, question="Connect?", worker_kind="pane", evidence={"link": bad})
    menu = json.loads(env["store"].get(rid)["menu"])
    menu["secret"]["link"] = bad
    menu["secret"]["digits"] = "yes"
    con = sqlite3.connect(env["db"])
    con.execute("UPDATE approval_requests SET menu=? WHERE id=?", (json.dumps(menu), rid))
    con.commit()
    con.close()
    st, body = _gw_call(monkeypatch, env, "GET", "/pending-approvals", CAN)
    rows = {r["id"]: r for r in body["pending"]}
    assert "link" not in rows[rid]["menu"]["secret"] and "digits" not in rows[rid]["menu"]["secret"]
    assert "link" not in rows[card]
    assert "link" not in (rows[card]["evidence"] or {})   # the raw stored link never rides out in evidence


# ---- r2: review round 1 fixes ------------------------------------------------------------------------------

def test_an_international_host_in_its_xn_form_passes():
    assert card_link.validate("https://xn--mnchen-3ya.example/x")["url"] == "https://xn--mnchen-3ya.example/x"


def test_a_markdown_link_whose_words_are_the_url_loses_the_words():
    texts, link = card_link.guard_text({"summary": f"Sign in: [{LONG}]({LONG}) then paste the code"}, None)
    assert link == {"url": LONG, "label": card_link.DEFAULT_LABEL}
    assert texts["summary"] == "Sign in: (link below) then paste the code"
    assert not card_link.has_long_url(texts["summary"])


def test_a_second_long_url_in_markdown_words_is_refused():
    with pytest.raises(card_link.LinkError, match="2 long URLs"):
        card_link.guard_text({"summary": f"[{OTHER_LONG}]({LONG})"}, None)
    with pytest.raises(card_link.LinkError, match="not the card's link"):
        card_link.guard_text({"summary": f"[{OTHER_LONG}]({LONG})"}, {"url": LONG, "label": "Open"})


def test_a_long_url_as_the_words_of_a_short_link_is_still_taken_out():
    texts, link = card_link.guard_text({"summary": f"see [{LONG}]({SHORT})"}, None)
    assert link["url"] == LONG and not card_link.has_long_url(texts["summary"])


def test_has_long_url_does_not_count_trailing_punctuation():
    url = "https://example.com/" + "x" * (card_link.LONG_URL - len("https://example.com/"))
    assert len(url) == card_link.LONG_URL
    assert not card_link.has_long_url(f"open {url}.")
    assert card_link.has_long_url(f"open {url}x.")


def test_strip_evidence_keeps_the_shape_and_drops_only_link():
    link = {"url": LONG, "label": "Open"}
    assert card_link.strip_evidence({"send": "x", "link": link}) == {"send": "x"}
    assert json.loads(card_link.strip_evidence(json.dumps({"send": "x", "link": link}))) == {"send": "x"}
    assert card_link.strip_evidence({"link": link}) is None
    assert card_link.strip_evidence('{"send": "x"}') == '{"send": "x"}'
    assert card_link.strip_evidence(None) is None and card_link.strip_evidence("not json") == "not json"


def test_the_feeds_never_serve_the_raw_link_inside_evidence(env, monkeypatch):
    import approval as A
    rid = env["store"].create(from_agent=SEAT, question="Connect?", worker_kind="pane",
                              evidence={"send": "hello", "link": {"url": LONG, "label": "Open Google sign-in"}})
    feed = A._feed_row(env["store"].get(rid))
    assert json.loads(feed["evidence"]) == {"send": "hello"} and feed["link"]["url"] == LONG
    st, body = _gw_call(monkeypatch, env, "GET", "/pending-approvals")
    row = next(r for r in body["pending"] if r["id"] == rid)
    assert row["evidence"] == {"send": "hello"} and row["link"]["url"] == LONG
    st, body = _gw_call(monkeypatch, env, "GET", f"/approvals/{rid}")
    assert body["approval"]["evidence"] == {"send": "hello"}


def test_a_hand_written_digits_true_is_served_only_on_an_otp_form(env, monkeypatch):
    import approval as A
    rid = _form(env)                                        # kind code
    menu = json.loads(env["store"].get(rid)["menu"])
    menu["secret"]["digits"] = True
    con = sqlite3.connect(env["db"])
    con.execute("UPDATE approval_requests SET menu=? WHERE id=?", (json.dumps(menu), rid))
    con.commit()
    con.close()
    assert A._feed_row(env["store"].get(rid))["menu"]["secret"]["digits"] is False
    st, body = _gw_call(monkeypatch, env, "GET", "/pending-approvals", CAN)
    assert next(r for r in body["pending"] if r["id"] == rid)["menu"]["secret"]["digits"] is False
    otp = _form(env, name="SMS_CODE", kind="otp")
    assert A._feed_row(env["store"].get(otp))["menu"]["secret"]["digits"] is True


def test_the_same_edge_cases_as_the_api_validator():
    """api/src/lib/cardLink.test.ts holds the same vectors: the two validators must agree on them."""
    emoji = "\U0001F511"
    assert card_link.validate(LONG, emoji * 60)
    with pytest.raises(card_link.LinkError):
        card_link.validate(LONG, emoji * 61)
    assert card_link.validate("https://example.com/" + emoji * (4096 - 20), "x")
    for url in ("https://[1.2.3.4]/", "https://[1:2]/", "https://[:::]/", "https://[v1.x]/"):
        with pytest.raises(card_link.LinkError):
            card_link.validate(url, "x")
    assert card_link.validate("https://[2001:db8::1]:8443/x", "x")
    assert card_link.validate("https://example.com:000443/x", "x")
