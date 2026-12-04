"""The relay's Mac ssh target when its env does not carry it.

`orchestra up` starts the relay with child_env (orchestra_cli/settings.py), which does not export
ORCHESTRA_MAC_TAILSCALE_IP / ORCHESTRA_MAC_SSH_USER; only scripts/orchestra-env.sh does. So on a live
install the relay had no Mac address even with [machines] filled in. It now falls back to orchestra.toml.
"""
import importlib.util
import pathlib


def _load(monkeypatch, tmp_path, toml=None, env=None, config_env=True):
    monkeypatch.setenv("ORCHESTRA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("ARTURO_VOICE_CALLS_DIR", str(tmp_path / "vc"))
    for k in ("ORCHESTRA_MAC_TAILSCALE_IP", "ORCHESTRA_MAC_SSH_USER"):
        monkeypatch.delenv(k, raising=False)
    for k, v in (env or {}).items():
        monkeypatch.setenv(k, v)
    cfg = tmp_path / "orchestra.toml"
    if toml is not None:
        cfg.write_text(toml)
    if config_env:
        monkeypatch.setenv("ORCHESTRA_CONFIG", str(cfg))
    else:
        monkeypatch.delenv("ORCHESTRA_CONFIG", raising=False)
    spec = importlib.util.spec_from_file_location("arturo_proxy_mac", pathlib.Path("services/arturo/arturo-proxy.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


MACHINES = '[machines]\nmac_tailscale_ip = "100.64.0.7"\nmac_ssh_user = "someone"\n'


def test_a_blank_env_takes_the_mac_from_orchestra_toml(monkeypatch, tmp_path):
    mod = _load(monkeypatch, tmp_path, MACHINES)
    assert (mod.MAC_IP, mod.MAC_USER) == ("100.64.0.7", "someone")


def test_the_env_still_wins_when_it_is_set(monkeypatch, tmp_path):
    mod = _load(monkeypatch, tmp_path, MACHINES,
                {"ORCHESTRA_MAC_TAILSCALE_IP": "100.64.0.9", "ORCHESTRA_MAC_SSH_USER": "other"})
    assert (mod.MAC_IP, mod.MAC_USER) == ("100.64.0.9", "other")


def test_no_config_a_broken_one_or_blank_keys_leave_it_unset(monkeypatch, tmp_path):
    assert _load(monkeypatch, tmp_path, None).MAC_IP == ""
    assert _load(monkeypatch, tmp_path, "not = [toml").MAC_IP == ""
    blank = _load(monkeypatch, tmp_path, '[machines]\nmac_tailscale_ip = ""\nmac_ssh_user = ""\n')
    assert (blank.MAC_IP, blank.MAC_USER) == ("", "")


def test_without_orchestra_config_no_toml_is_read(monkeypatch, tmp_path):
    # Not even a checkout's own orchestra.toml: a test run in a configured tree must never load a real Mac.
    mod = _load(monkeypatch, tmp_path, MACHINES, config_env=False)
    assert (mod.MAC_IP, mod.MAC_USER) == ("", "")
