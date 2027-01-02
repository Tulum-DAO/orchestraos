"""read_agent_conversation reads the agent's CHAT, the thread the dashboard shows (Shaw 2026-11-25: "you can't read
what the GM is saying"). It used to read only pending msg_store inbox rows, so in a call it answered "Inbox for gm:
0 pending messages" while gm had been talking to Shaw all morning.

The chat goes only to a verified fleet/owner caller (fenced or not: the fence is about what a turn may DO); anyone
else keeps the inbox summary. An unreadable API falls back to the inbox, never to an error.
"""
import sys
import types

import pytest

from services.arturo.test_text_turn_brain import P  # noqa: F401 — the shared fixture (ARTURO_STATE in tmp)

ITEMS = [
    {"kind": "text", "role": "user", "text": "is the dream fix in?", "ts": "2026-11-25T17:10:00Z", "audience": "user"},
    {"kind": "text", "role": "assistant", "text": "Yes, merged at 06:09.", "ts": "2026-11-25T17:10:30Z",
     "audience": "user"},
    {"kind": "text", "role": "user", "text": "[mail]", "ts": "2026-11-25T17:11:00Z", "audience": "agent",
     "machine": "relay"},
]


@pytest.fixture()
def store(monkeypatch):
    class _Store:
        def inbox(self, agent, tenant_id=None):
            return [{"status": "pending", "priority": "high", "from_agent": "dev-x", "subject": "a task"}]
    monkeypatch.setitem(sys.modules, "msg_store", types.SimpleNamespace(MessageStore=_Store))


def _run(P, principal, fetch, monkeypatch, fenced=False):
    monkeypatch.setattr(P._thread_ctx, "fetch_transcript", fetch)
    turn = {"principal": principal, "voice": True, "fenced": fenced}
    return P._as_turn(turn, P.execute_tool, "read_agent_conversation", {"agent_id": "gm"})


def test_a_fleet_call_reads_the_agents_chat_stamped(P, store, monkeypatch):
    asked = []
    out = _run(P, "fleet", lambda agent, limit: asked.append(agent) or ITEMS, monkeypatch)
    assert asked == ["gm"]
    assert "is the dream fix in?" in out and "Yes, merged at 06:09." in out
    assert "[2026-11-25T17:10:00Z" in out                     # every line stamped
    assert "[mail]" not in out                                # machine turns are not the chat
    assert "1 pending" in out                                 # the inbox count still rides along


def test_a_fenced_fleet_turn_still_reads_the_chat(P, store, monkeypatch):
    out = _run(P, "fleet", lambda agent, limit: ITEMS, monkeypatch, fenced=True)
    assert "Yes, merged at 06:09." in out


def test_an_unverified_caller_gets_the_inbox_not_the_chat(P, store, monkeypatch):
    asked = []
    out = _run(P, "device:dev_voice", lambda agent, limit: asked.append(agent) or ITEMS, monkeypatch)
    assert asked == []                                        # not fetched at all
    assert "Inbox for gm: 1 pending" in out and "dream fix" not in out and "could not be read" not in out


def test_an_unreadable_api_falls_back_to_the_inbox(P, store, monkeypatch):
    def down(agent, limit):
        raise OSError("connection refused")
    out = _run(P, "fleet", down, monkeypatch)
    assert "Inbox for gm: 1 pending" in out and not out.startswith("Failed")
    assert "chat could not be read" in out


# ---- gm's answers to arturo's own questions are msg_store replies, not chat lines (call native-769adde9596d,
# 2027-01-02: the chat read showed gm's last operator-facing line, 46 min old, and the call said "no reply" three
# times while two replies to arturo sat in msg_store). The read names them, with their ids and times. --------------

REPLIES = [{"id": "msg_7d38cc41_90440988", "from_agent": "gm", "to_agent": "arturo", "type": "reply",
            "status": "pending", "created_at": "2027-01-02T11:47:21+00:00",
            "subject": "re: [voice call native-769adde9596d] Please search the agent registry",
            "body": "No PM seat for Morgan Ellis is registered. Closest: pm-mcbjj (no session)."}]


@pytest.fixture()
def replies_store(monkeypatch):
    class _Store:
        def inbox(self, agent, tenant_id=None):
            return []

        def query(self, to_agent=None, from_agent=None, type=None, limit=100, since=None, **kw):
            return [r for r in REPLIES if r["to_agent"] == to_agent and r["from_agent"] == from_agent]
    monkeypatch.setitem(sys.modules, "msg_store", types.SimpleNamespace(MessageStore=_Store))


def test_a_fleet_read_of_gm_names_gms_replies_to_arturo(P, replies_store, monkeypatch):
    out = _run(P, "fleet", lambda agent, limit: ITEMS, monkeypatch)
    assert "msg_7d38cc41_90440988" in out and "No PM seat for Morgan Ellis" in out
    assert "2027-01-02T11:47:21" in out


def test_an_unverified_caller_never_sees_gms_replies_to_arturo(P, replies_store, monkeypatch):
    out = _run(P, "device:dev_voice", lambda agent, limit: ITEMS, monkeypatch)
    assert "Morgan" not in out and "msg_7d38cc41" not in out


def test_gms_replies_are_read_only_from_this_installs_tenants_and_subjects_are_redacted(P, monkeypatch):
    # codex r3 on #1092: no tenant scope (another tenant's reply could show) and the subject went out unredacted
    key = "sk-ant-api03-" + "a" * 40
    rows = [dict(REPLIES[0], tenant_id="shaw", subject=f"re: [voice call native-769adde9596d] key {key}"),
            dict(REPLIES[0], id="msg_other_tenant", tenant_id="someone-else", body="Another tenant's answer.")]
    asked = []

    class _Store:
        def inbox(self, agent, tenant_id=None):
            return []

        def read_tenants(self):
            return ["shaw"]

        def query(self, to_agent=None, from_agent=None, type=None, limit=100, tenant_id=None, **kw):
            asked.append(tenant_id)
            return [r for r in rows if tenant_id is not None and r["tenant_id"] == tenant_id]
    monkeypatch.setitem(sys.modules, "msg_store", types.SimpleNamespace(MessageStore=_Store))
    out = _run(P, "fleet", lambda agent, limit: ITEMS, monkeypatch)
    assert asked == ["shaw"] and "msg_other_tenant" not in out and "Another tenant" not in out
    assert "sk-ant-api03" not in out and "msg_7d38cc41_90440988" in out     # not even the cut-off head


def test_the_replies_section_itself_redacts_subjects(P):
    # the tool result is redacted again downstream; this section must not rely on that
    key = "sk-ant-api03-" + "b" * 40

    class _Store:
        def read_tenants(self):
            return ["shaw"]

        def query(self, tenant_id=None, **kw):
            return [dict(REPLIES[0], tenant_id="shaw", subject=f"re: [voice call native-769adde9596d] key {key}")]
    tok = P._TEAM_TURN.set({"principal": "fleet"})
    try:
        out = P._replies_to_arturo(_Store(), "gm")
    finally:
        P._TEAM_TURN.reset(tok)
    assert "msg_7d38cc41_90440988" in out and "sk-ant-api03" not in out
