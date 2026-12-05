"""list_agents says RUNNING only when the status detector sees an agent CLI, the same truth the
dashboard reads. Found in a new-user test: Arturo said gm was alive while the Agents page showed a
red dot, because list_agents counted any tmux session as RUNNING (a session can hold a shell or a
nested tmux client and no agent)."""
import importlib.util
import pathlib

from services.arturo.conftest import as_fleet


def _load_proxy():
    spec = importlib.util.spec_from_file_location("arturo_proxy_list_agents",
                                                  pathlib.Path("services/arturo/arturo-proxy.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return as_fleet(mod)


H = [{"agent_id": "gm", "role": "manager", "project": "fleet", "always_on": True},
     {"agent_id": "pm-x", "role": "pm", "project": "x"},
     {"agent_id": "dev-x", "role": "dev", "project": "x"}]


def test_a_session_without_an_agent_is_not_running():
    mod = _load_proxy()
    states = {"gm": "stopped", "pm-x": "idle"}
    out = mod._list_agents_text(H, {"gm", "pm-x"}, set(), detect=states.get)
    gm = next(l for l in out.splitlines() if l.strip().startswith("gm:"))
    assert "RUNNING" not in gm and "no agent" in gm
    pm = next(l for l in out.splitlines() if l.strip().startswith("pm-x:"))
    assert "RUNNING" in pm
    assert not any(l.strip().startswith("dev-x:") for l in out.splitlines())   # no session: counted, not listed
    assert "1 more registered with no session (not listed)" in out


def test_a_detector_that_cannot_answer_is_could_not_tell_never_running():
    mod = _load_proxy()
    out = mod._list_agents_text(H[:1], {"gm"}, set(), detect=lambda n: "unknown")
    assert "RUNNING" not in out and "could not tell" in out


def test_the_running_count_counts_agents_not_sessions():
    mod = _load_proxy()
    states = {"gm": "stopped", "pm-x": "working"}
    out = mod._list_agents_text(H, {"gm", "pm-x", "scratch"}, set(), detect=states.get)
    assert out.startswith("Agents (3 registered, 1 running)")
    assert "Unregistered sessions: scratch" in out


def test_the_list_is_bounded_to_live_seats_and_a_cap():
    # a call (12-04) got 912 lines: every registered row, retired generations included, for "is intake running?"
    mod = _load_proxy()
    rows = [{"agent_id": f"seat-{i}", "role": "dev", "project": "x"} for i in range(60)]
    rows += [{"agent_id": f"gm-gen{i}", "role": "manager", "project": "fleet"} for i in range(40)]
    live = {f"seat-{i}" for i in range(60)}
    out = mod._list_agents_text(rows, live, set(), detect=lambda n: "idle")
    lines = [l for l in out.splitlines() if l.strip()]
    assert len(lines) <= mod.LIST_AGENTS_MAX_LINES + 3, len(lines)
    assert "gm-gen" not in out.split("(not listed)")[0].split("\n", 1)[1]   # no retired generation row is listed
    assert f"...and {60 - mod.LIST_AGENTS_MAX_LINES} more running" in out
    assert out.startswith("Agents (100 registered, 60 running)")


def test_a_slow_detector_cannot_hold_the_answer():
    import time
    mod = _load_proxy()
    mod.LIST_AGENTS_BUDGET_S = 0.3

    def slow(name):
        time.sleep(2 if name == "pm-x" else 0)
        return "idle"
    t0 = time.monotonic()
    out = mod._list_agents_text(H, {"gm", "pm-x"}, set(), detect=slow)
    assert time.monotonic() - t0 < 1.5, "list_agents waited on a slow detector"
    pm = next(l for l in out.splitlines() if l.strip().startswith("pm-x:"))
    assert "could not tell" in pm
    assert out.startswith("Agents (3 registered, 1 running, 1 not checked in time)"), out   # never a silent undercount


def test_the_description_sends_status_questions_elsewhere():
    mod = _load_proxy()
    spec = next(t["function"] for t in mod.TOOLS if t["function"]["name"] == "list_agents")
    assert "who is working on what" in spec["description"].lower() and "pipeline_status" in spec["description"]


def test_no_registry_still_answers_in_a_capped_line(monkeypatch):
    # follow-up review of the bounded list (12-04): with an empty hierarchy AND an empty registry the raw
    # fallback joined every live session into one line, uncapped
    import sys
    import types
    mod = _load_proxy()
    sessions = "\n".join(f"seat-{i}" for i in range(80))
    monkeypatch.setattr(mod, "run_local", lambda cmd, timeout=15, **k: (True, sessions))
    monkeypatch.setattr(mod, "_registry_hierarchy", lambda registry=None: [])
    fake = types.ModuleType("msg_store")
    fake.MessageStore = lambda: types.SimpleNamespace(hierarchy_list=lambda tenant_id=None: [])
    monkeypatch.setitem(sys.modules, "msg_store", fake)
    out = mod.execute_tool("list_agents", {})
    named = [s for s in out.replace(",", " ").split() if s.startswith("seat-")]
    assert len(named) <= mod.LIST_AGENTS_MAX_LINES, len(named)
    assert out.startswith("No registered agents found. 80 tmux sessions"), out
    assert f"+{80 - mod.LIST_AGENTS_MAX_LINES} more" in out
    assert "RUNNING" not in out and "not checked for a running agent" in out
