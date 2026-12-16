"""The spending tool group on the RELAY path (arturo-proxy's _bound_tools / execute_tool + spending_tools.py), against
a stub tracker on an ephemeral local port serving the captured tools.json. Never the live tracker or its token file."""
import json
import logging
import os
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from services.arturo import spending_tools as st
from services.arturo.test_text_turn_brain import P  # noqa: F401 — the shared proxy fixture

FIXTURE = json.loads((Path(__file__).parent / "fixtures" / "spending_tools.json").read_text())
LIVE_TOKEN = os.path.expanduser("~/apps/spending-tracker/data/agent-token")   # the real tracker's token: never touched
CID = "00000000-0000-4000-8000-0000000000sp"


# ---- a stub spending tracker on an ephemeral local port (never the live :8760) -------------------------------------
class StubTracker:
    """Serves the captured tools.json (mutable: a test can add a tool) and the tool endpoints with the tracker's own
    guards: bearer = the CURRENT token file, >$5,000 needs confirm (400), same amount+merchant within the window is
    duplicate:true unless allow_duplicate, unknown args 400."""

    def __init__(self, token_path, tools=None):
        self.token_path = token_path
        self.tools = json.loads(json.dumps(tools if tools is not None else FIXTURE))
        self.requests = []           # (method, path, headers dict, body dict)
        self.saved = []
        self.down = False
        self.rate_limited = False
        stub = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, code, obj):
                b = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                self.wfile.write(b)

            def do_GET(self):
                stub.requests.append(("GET", self.path, dict(self.headers), None))
                if self.path == "/api/agent/tools.json":
                    return self._send(200, stub.tools)
                return self._send(404, {"error": "not found"})

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n) or b"{}")
                stub.requests.append(("POST", self.path, dict(self.headers), body))
                code, obj = stub.handle(self.path, self.headers, body)
                return self._send(code, obj)

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()

    def handle(self, path, headers, body):
        tok = open(self.token_path).read().strip()
        got = headers.get("Authorization") or ""
        if got != "Bearer " + tok:
            return 401, {"error": "missing or wrong agent token"}
        name = path.rsplit("/", 1)[-1]
        if self.rate_limited and name in ("add_transaction", "save_recurring", "mark_paid", "undo_last_action"):
            return 429, {"error": "too many changes in a minute; try again shortly"}
        spec = {t["function"]["name"]: t["function"] for t in self.tools}.get(name)
        if spec is None:
            return 404, {"error": "not found"}
        unknown = set(body) - set(spec["parameters"].get("properties", {}))
        if unknown:
            return 400, {"error": "unknown argument(s): " + ", ".join(sorted(unknown))}
        if name == "add_transaction":
            amt = float(body["amount"])
            if amt > 5000 and body.get("confirm") is not True:
                return 400, {"error": f"${amt:,.2f} is unusually large. Repeat the amount back to the user and call "
                                      f"again with confirm=true."}
            m = str(body.get("merchant"))
            if not body.get("allow_duplicate"):
                for s in self.saved:
                    if s["amount"] == amt and s["description"].lower() == m.lower():
                        return 200, {"ok": True, "duplicate": True, "transaction": s,
                                     "message": "This looks like a repeat of a transaction just added, so nothing "
                                                "new was saved. Pass allow_duplicate=true if it really happened twice."}
            tx = {"id": len(self.saved) + 1, "date": "2026-11-19", "amount": -amt, "description": m,
                  "category": "Dining", "source": headers.get("X-Agent-Source")}
            self.saved.append(dict(tx, amount=amt))
            return 200, {"ok": True, "action_id": 40 + len(self.saved), "transaction": tx,
                         "message": f"Spent ${amt:,.2f} at {m} on Nov 19 (Dining)"}
        if name == "month_summary":
            return 200, {"month": "2026-11", "income": 5200.0, "spending": 3187.45, "net": 2012.55,
                         "by_category": [{"category": "Housing", "amount": 1800.0, "count": 1},
                                         {"category": "Dining", "amount": 412.3, "count": 17}],
                         "top_merchants": [{"merchant": f"Merchant {i}", "amount": 10.0 * i, "count": i}
                                           for i in range(1, 80)],
                         "current_balance": 9120.11, "has_accounts": True}
        if name == "list_upcoming":
            return 200, {"days": 14, "today": "2026-11-19", "items": [
                {"recurring_id": 1, "name": "Rent", "kind": "bill", "date": "2026-11-20", "amount": -1800.0,
                 "paid": False, "overdue": False},
                {"recurring_id": 2, "name": "Phone", "kind": "bill", "date": "2026-11-15", "amount": -65.0,
                 "paid": False, "overdue": True}], "unpaid_bills_total": 1865.0, "expected_income_total": 0.0}
        if name == "search_transactions":
            return 200, {"count": 2, "more": False, "total": -57.5, "transactions": [
                {"id": 7, "date": "2026-11-18", "amount": -42.5, "description": "Uber"},
                {"id": 6, "date": "2026-11-17", "amount": -15.0, "description": "Uber"}]}
        return 200, {"ok": True, "message": f"{name} ran", "action_id": 99}

    def posts(self, name=None):
        return [r for r in self.requests if r[0] == "POST" and (name is None or r[1].endswith("/" + name))]


# ---- capture EVERY log line (root + any logger that does not propagate), and the dollar forms of a result ---------------
class _AllLogs(logging.Handler):
    def __init__(self):
        super().__init__(logging.DEBUG)
        self.lines = []

    def emit(self, record):
        try:
            self.lines.append(record.getMessage())
        except Exception:  # noqa: BLE001
            self.lines.append(str(record.msg))


@pytest.fixture()
def all_logs():
    h = _AllLogs()
    targets = [logging.getLogger()] + [lg for lg in logging.Logger.manager.loggerDict.values()
                                        if isinstance(lg, logging.Logger) and not lg.propagate]
    saved = [(lg, lg.level) for lg in targets]
    for lg in targets:
        lg.addHandler(h)
        lg.setLevel(logging.DEBUG)
    yield h
    for lg, lvl in saved:
        lg.removeHandler(h)
        lg.setLevel(lvl)


def _amount_forms(*texts):
    """Every way a dollar amount that appears in a spending RESULT could be written: $1,500.00 1,500.00 1500.00 1500."""
    import re as _re
    forms = set()
    for t in texts:
        for m in _re.findall(r"\$([\d,]+(?:\.\d+)?)", str(t)):
            plain = m.replace(",", "")
            v = float(plain)
            forms |= {"$" + m, m, plain, f"{v:.2f}", f"{v:,.2f}", str(int(v)) if v == int(v) else plain}
    return {f for f in forms if len(f.replace(",", "").replace(".", "").replace("$", "")) >= 3}


class Clock:
    def __init__(self):
        self.t = 1_000_000.0

    def __call__(self):
        return self.t


@pytest.fixture()
def tracker(tmp_path, monkeypatch):
    tok = tmp_path / "agent-token"
    tok.write_text("tok-AAAA-first-secret-value\n")
    os.chmod(tok, 0o600)
    stub = StubTracker(str(tok))
    monkeypatch.setenv(st.TOKEN_FILE_ENV, str(tok))
    monkeypatch.setenv(st.URL_ENV, stub.url)
    monkeypatch.delenv(st.ENABLE_ENV, raising=False)
    stub.tok = tok
    assert str(tok) != LIVE_TOKEN and ":8760" not in stub.url
    yield stub
    stub.close()


@pytest.fixture()
def SP(P, tracker, monkeypatch):
    """The proxy with its spending group armed against the stub (the proxy's own is unarmed on import)."""
    sp = st.SpendingTools(clock=Clock()).arm(background=False)
    monkeypatch.setattr(P, "_SPENDING", sp)
    return P


def _turn(P, principal="fleet", surface=None, fenced=False, cid=CID):
    t = P._voice_turn(cid, principal, surface)
    t["fenced"] = fenced
    return t


def _names(tools):
    return {t["function"]["name"] for t in tools}


def _call(P, name, args, said, turn=None):
    """One tool call in an operator turn whose recent words are `said` (oldest first; the last is this turn's)."""
    return P._as_turn(turn or _turn(P), P.execute_tool, name, args, user_turns=list(said))


SPENDING = {"spending_" + x["function"]["name"] for x in FIXTURE}
READS = {"spending_list_upcoming", "spending_month_summary", "spending_search_transactions", "spending_list_options"}


# ---- offered tools ----------------------------------------------------------------------------------------------------
def test_the_proxy_never_reaches_a_tracker_on_import_and_offers_nothing_unarmed(P, tracker):
    assert not P._SPENDING.armed
    assert _names(P._bound_tools(_turn(P), use_current=False)) == _names(P.TOOLS)
    assert tracker.requests == []


def test_a_fleet_turn_is_offered_the_generated_group(SP):
    offered = _names(SP._bound_tools(_turn(SP), use_current=False))
    assert offered == _names(SP.TOOLS) | SPENDING
    web = _names(SP._bound_tools(_turn(SP, surface="web"), use_current=False))
    assert SPENDING <= web
    owner = _names(SP._bound_tools(_turn(SP, principal="owner:dev1"), use_current=False))
    assert SPENDING <= owner
    for t in SP._bound_tools(_turn(SP), use_current=False):
        if t["function"]["name"] in SPENDING:
            assert f"namespaced as {t['function']['name']}" in t["function"]["description"]


def test_non_fleet_and_deep_turns_are_never_offered_it_and_calling_it_runs_nothing(SP, tracker):
    for turn in (_turn(SP, principal="device:abc"), None, SP._deep_turn(CID, "fleet")):
        assert not _names(SP._bound_tools(turn, use_current=False)) & SPENDING
        if turn is not None:
            out = _call(SP, "spending_month_summary", {}, ["how much did I spend"], turn)
            assert out.startswith("NOT RUN")
    assert tracker.posts() == []


def test_a_fenced_voice_turn_keeps_the_lookups_but_not_the_writes(SP, tracker):
    turn = _turn(SP, fenced=True)
    offered = _names(SP._bound_tools(turn, use_current=False)) & SPENDING
    assert offered == READS
    assert not _call(SP, "spending_month_summary", {}, ["and this month?"], turn).startswith(("NOT RUN", "ERROR"))
    w = _call(SP, "spending_add_transaction", {"amount": 12, "merchant": "Chipotle"}, ["log it"], turn)
    assert w.startswith("NOT RUN") and tracker.saved == []


def test_a_tool_the_tracker_adds_is_offered_after_a_refresh_without_a_code_change(SP, tracker):
    tracker.tools.append({"type": "function", "function": {
        "name": "set_budget", "description": "Set a monthly budget.",
        "parameters": {"type": "object", "properties": {"category": {"type": "string"}}}}})
    assert "spending_set_budget" not in _names(SP._bound_tools(_turn(SP), use_current=False))
    assert SP._SPENDING.refresh()
    assert "spending_set_budget" in _names(SP._bound_tools(_turn(SP), use_current=False))
    assert "spending_set_budget" not in _names(SP._bound_tools(_turn(SP, fenced=True), use_current=False))  # a write


def test_a_tracker_down_at_startup_starts_without_the_group_and_recovers_lazily(P, tmp_path, monkeypatch, caplog):
    tok = tmp_path / "agent-token"
    tok.write_text("tok-down\n")
    monkeypatch.setenv(st.TOKEN_FILE_ENV, str(tok))
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    dead = s.getsockname()[1]
    s.close()
    monkeypatch.setenv(st.URL_ENV, f"http://127.0.0.1:{dead}")
    caplog.set_level(logging.INFO, logger="arturo.spending")
    clock = Clock()
    sp = st.SpendingTools(clock=clock, retry_s=(30.0,))
    monkeypatch.setattr(P, "_SPENDING", sp)
    t0 = time.monotonic()
    P._SPENDING.arm()                                     # what __main__ does
    assert time.monotonic() - t0 < 0.5
    for _ in range(100):
        if not sp._refreshing:
            break
        time.sleep(0.02)
    assert _names(P._bound_tools(_turn(P), use_current=False)) == _names(P.TOOLS)
    assert sum("unavailable" in r.getMessage() for r in caplog.records) == 1
    stub = StubTracker(str(tok))
    try:
        monkeypatch.setenv(st.URL_ENV, stub.url)
        clock.t += 31
        P._bound_tools(_turn(P), use_current=False)        # lazy: a background refresh, this turn never waits
        for _ in range(200):
            if sp.names():
                break
            time.sleep(0.02)
        assert SPENDING <= _names(P._bound_tools(_turn(P), use_current=False))
    finally:
        stub.close()


def test_the_main_block_arms_the_group(P):
    src = Path(P.__file__).read_text()
    main = src[src.index('if __name__ == "__main__":'):]
    assert "_SPENDING.arm()" in main and main.index("_SPENDING.arm()") < main.index("app.run(")


# ---- calls ---------------------------------------------------------------------------------------------------------------
def test_results_are_spoken_sentences_with_numbers_and_the_token_rotates_per_call(SP, tracker, caplog):
    caplog.set_level(logging.DEBUG)
    a = _call(SP, "spending_month_summary", {}, ["how much this month"])
    assert a.startswith("For 2026-11 you've spent $3,187.45 and taken in $5,200.00, net +$2,012.55.")
    assert '"spending":3187.45' in a and "...(truncated)" in a and len(a) < 2000
    tracker.tok.write_text("tok-BBBB-rotated-secret\n")
    b = _call(SP, "spending_add_transaction", {"amount": 12, "merchant": "Chipotle"}, ["log 12 at chipotle"])
    assert b.startswith("Spent $12.00 at Chipotle on Nov 19 (Dining).") and '"action_id":41' in b
    assert [r[2]["Authorization"] for r in tracker.posts()] == ["Bearer tok-AAAA-first-secret-value",
                                                                 "Bearer tok-BBBB-rotated-secret"]
    assert {r[2]["X-Agent-Source"] for r in tracker.posts()} == {"arturo"}
    blob = a + b + caplog.text
    assert "tok-AAAA" not in blob and "tok-BBBB" not in blob


def test_a_duplicate_is_a_question_and_allow_duplicate_needs_a_later_yes(SP, tracker):
    said = ["log 12 at chipotle"]
    _call(SP, "spending_add_transaction", {"amount": 12, "merchant": "Chipotle"}, said)
    said = said + ["log 12 at chipotle again"]
    q = _call(SP, "spending_add_transaction", {"amount": 12, "merchant": "Chipotle", "allow_duplicate": True}, said)
    assert q.startswith("ASK FIRST:") and "already logged" in q and "log it again anyway?" in q
    assert "saved" not in q and len(tracker.saved) == 1
    assert "allow_duplicate" not in tracker.posts("add_transaction")[-1][3]
    # same turn, the model tries again with the flag: stripped, asked again
    q2 = _call(SP, "spending_add_transaction", {"amount": 12, "merchant": "Chipotle", "allow_duplicate": True}, said)
    assert q2.startswith("ASK FIRST:") and len(tracker.saved) == 1
    said = said + ["yes, I bought two"]
    ok = _call(SP, "spending_add_transaction", {"amount": 12, "merchant": "Chipotle", "allow_duplicate": True}, said)
    assert ok.startswith("Spent $12.00") and len(tracker.saved) == 2


def test_over_5000_asks_strips_a_model_confirm_and_takes_the_operators_next_yes(SP, tracker):
    said = ["yes I spent 6000 at Apple"]
    q = _call(SP, "spending_add_transaction", {"amount": 6000, "merchant": "Apple", "confirm": True}, said)
    assert q.startswith("ASK FIRST:") and "$6,000.00" in q and tracker.saved == []
    assert "confirm" not in tracker.posts("add_transaction")[-1][3]
    again = _call(SP, "spending_add_transaction", {"amount": 6000, "merchant": "Apple", "confirm": True}, said)
    assert again.startswith("ASK FIRST:") and tracker.saved == []
    no = said + ["no, it was 600"]
    assert _call(SP, "spending_add_transaction", {"amount": 6000, "merchant": "Apple", "confirm": True},
                 no).startswith("ASK FIRST:")
    yes = no + ["sorry, yes, six thousand is right"]
    ok = _call(SP, "spending_add_transaction", {"amount": 6000, "merchant": "Apple", "confirm": True}, yes)
    assert ok.startswith("Spent $6,000.00") and tracker.posts("add_transaction")[-1][3]["confirm"] is True


def test_a_confirmation_is_bound_to_its_conversation(SP, tracker):
    said = ["I spent 6000 at Apple"]
    _call(SP, "spending_add_transaction", {"amount": 6000, "merchant": "Apple"}, said)
    other = _turn(SP, cid="00000000-0000-4000-8000-0000000000zz")
    out = _call(SP, "spending_add_transaction", {"amount": 6000, "merchant": "Apple", "confirm": True},
                said + ["yes"], other)
    assert out.startswith("ASK FIRST:") and tracker.saved == []


def test_a_tracker_error_reads_as_a_failure(SP, tracker, monkeypatch):
    monkeypatch.setenv(st.URL_ENV, "http://127.0.0.1:9")            # discard port: nothing listens
    out = _call(SP, "spending_month_summary", {}, ["how much"])
    assert out.startswith("ERROR: spending tracker:") and not SP._tool_ok(out)


# ---- no money in logs (G6) ----------------------------------------------------------------------------------------------
def test_no_dollar_amount_from_a_result_reaches_any_log_line_or_the_call_journal(SP, tracker, all_logs):
    bucket = []
    tok = SP._TOOLS_THIS_TURN.set(bucket)
    try:
        w = _call(SP, "spending_add_transaction",
                  {"amount": 1500, "merchant": "Zanzibar Bistro", "note": "anniversary dinner", "date": "2026-11-18"},
                  ["log it"])
        r = _call(SP, "spending_month_summary", {}, ["log it", "and this month?"])
    finally:
        SP._TOOLS_THIS_TURN.reset(tok)
    assert w.startswith("Spent $1,500.00 at Zanzibar Bistro") and r.startswith("For 2026-11")   # the model gets them
    forms = _amount_forms(w, r)
    assert {"$1,500.00", "1500.00", "1500", "3187.45", "$5,200.00"} <= forms
    # what the voice/stream loops log for a result and a suppressed duplicate goes through the same helpers
    extra = [SP._log_result("spending_add_transaction", w), SP._log_result("spending_month_summary", r),
             SP._log_args("spending_add_transaction", {"amount": 1500, "merchant": "Zanzibar Bistro"})]
    logged = "\n".join(all_logs.lines + extra) + json.dumps(bucket)
    assert "EXECUTING TOOL: spending_add_transaction([spending spending_add_transaction write] arg_keys=" in logged
    for f in sorted(forms) + ["Zanzibar", "anniversary", "2026-11-18"]:
        assert f not in logged, f"{f!r} reached a log line or the call journal"
    assert SP._log_args("knowledge", {"query": "x"}) is None              # other tools log exactly as before


# ---- tracker quirks (docs/MCP.md) ----------------------------------------------------------------------------------------
def test_a_rate_limit_is_said_plainly_and_not_retried(SP, tracker):
    tracker.rate_limited = True
    out = _call(SP, "spending_add_transaction", {"amount": 12, "merchant": "X"}, ["log it"])
    assert out == "ERROR: spending tracker: Too many changes in a minute; try again shortly."
    assert len(tracker.posts("add_transaction")) == 1


def test_month_and_search_summaries_say_they_may_include_pending_charges(SP, tracker):
    for n in ("spending_month_summary", "spending_search_transactions"):
        out = _call(SP, n, {}, ["how much"])
        assert "These figures may include pending charges." in out.split(" Numbers:")[0]


def test_a_spending_tool_wrapped_in_async_task_never_runs_and_leaks_nothing(SP, tracker, all_logs):
    # review of the port: async_task(tool_name="spending_...") logged and journaled the nested amount, merchant,
    # note and date, and would have run a write outside the spending guard
    bucket = []
    tok = SP._TOOLS_THIS_TURN.set(bucket)
    try:
        out = _call(SP, "async_task", {"tool_name": "spending_add_transaction", "summary": "log $1,500 at Zanzibar Bistro",
                                       "tool_args": {"amount": 1500, "merchant": "Zanzibar Bistro",
                                                     "note": "anniversary dinner", "date": "2026-11-18"}}, ["log it"])
    finally:
        SP._TOOLS_THIS_TURN.reset(tok)
    assert out.startswith("NOT RUN:") and "spending_add_transaction" in out
    assert tracker.saved == []                                   # nothing was written
    logged = "\n".join(all_logs.lines) + json.dumps(bucket)
    for f in ("1500", "1,500", "Zanzibar", "anniversary", "2026-11-18"):
        assert f not in logged, f"{f!r} reached a log line or the call journal"


def test_a_spending_tool_nested_in_two_async_tasks_leaks_nothing(SP, tracker, all_logs):
    # final gate: the redaction looked one async_task deep; a nested one logged the amount and merchant
    bucket = []
    tok = SP._TOOLS_THIS_TURN.set(bucket)
    try:
        out = _call(SP, "async_task", {"tool_name": "async_task", "summary": "s", "tool_args": {
            "tool_name": "spending_add_transaction", "tool_args": {"amount": 1500, "merchant": "Zanzibar Bistro"}}},
                    ["log it"])
    finally:
        SP._TOOLS_THIS_TURN.reset(tok)
    assert out.startswith("NOT RUN:")
    assert tracker.saved == []
    logged = "\n".join(all_logs.lines) + json.dumps(bucket)
    for f in ("1500", "Zanzibar"):
        assert f not in logged, f"{f!r} reached a log line or the call journal"


# ---- the spending group IS the finance app (a call asked about "my finance app" and Arturo handed it to gm) ------

@pytest.mark.parametrize("asked", ["finance app", "money app", "spending tracker", "balance"])
def test_every_spending_tool_says_it_is_the_finance_app_and_answers_directly(asked):
    built = st.SpendingTools._build(FIXTURE)
    assert built
    for name, t in built.items():
        d = t["description"].lower()
        assert asked in d, (name, asked)
        assert "never hand" in d and "gm" in d, name          # answered with these tools, not delegated


def test_the_finance_app_names_its_web_port_from_the_install(monkeypatch):
    monkeypatch.setenv("ARTURO_SPENDING_APP_PORT", "9123")
    d = next(iter(st.SpendingTools._build(FIXTURE).values()))["description"]
    assert "port 9123" in d
    monkeypatch.delenv("ARTURO_SPENDING_APP_PORT")
    d = next(iter(st.SpendingTools._build(FIXTURE).values()))["description"]
    assert "port 8460" in d
