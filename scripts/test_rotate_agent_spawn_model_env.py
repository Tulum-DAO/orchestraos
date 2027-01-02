

def test_spawn_successor_runs_spawn_agent_from_the_checkout_not_the_data_dir(monkeypatch, tmp_path):
    """Tier 0 item 2: under a real install ORCHESTRA_DIR is the DATA dir (no spawn-agent.sh there)."""
    import rotate_agent as RA
    seen = {}
    monkeypatch.setattr(RA, "run_cmd", lambda cmd, env=None, **k: seen.update(cmd=cmd), raising=False)
    monkeypatch.setattr(RA, "ORCHESTRA_DIR", tmp_path / "data", raising=False)
    RA._spawn_successor("seat-g2", "m", "claude")
    assert seen["cmd"][0] == str(RA.CODE_ROOT / "spawn-agent.sh")
    assert str(tmp_path) not in seen["cmd"][0]


def test_a_rotation_with_no_model_anywhere_launches_the_current_default():
    """A predecessor row with no model and no override: codex gets gpt-6-astra (the 0.180 login's
    default), claude the current [1m] model, never a retired id."""
    import rotate_agent as RA
    assert RA.default_model_for("codex") == "gpt-6-astra"
    assert RA.default_model_for("claude") == "claude-opus-5-5[1m]"
    assert RA.default_model_for(None) == "claude-opus-5-5[1m]"
    assert RA.default_model_for("gemini") == "gemini-3.7-flash"
