"""Arturo's native voice service under `orchestra up`, and the down alarm for every service (2027-01-01).

After the 12-29 box crash the native voice service (:5076) stayed down three days: it ran in a hand-made tmux pane,
so nothing restarted it, and nothing noticed. It is now an optional `orchestra up` service ([arturo] native_enabled,
default off), and the service_watch beat mails the alarm seat and files one card when a service is down 10+ min."""
from pathlib import Path

from orchestra_cli import process_table as PT
from orchestra_cli import settings as S


def _settings(tmp_path, extra=""):
    root = tmp_path / "repo"
    root.mkdir(exist_ok=True)
    data = tmp_path / "data"
    (root / "orchestra.toml").write_text(
        f'[data]\ndir = "{data}"\n'
        '[gateway]\nhost = "127.0.0.1"\nport = 8890\n'
        '[dashboard]\nhost = "127.0.0.1"\nport = 8891\n'
        '[notify]\nchannel = "none"\n[runtimes]\nenabled = ["claude"]\n' + extra)
    return S.load_settings(repo_root=root)


def _table(st):
    return {e.name: e for e in PT.build_process_table(st)}


def test_a_stock_install_neither_runs_native_nor_watches(tmp_path):
    t = _table(_settings(tmp_path))
    assert t["arturo_native"].enabled is False and t["service_watch"].enabled is False


def test_native_enabled_runs_its_run_sh_switched_on_from_the_configured_dir(tmp_path):
    wt = tmp_path / "native-wt"
    st = _settings(tmp_path, f'[arturo]\nnative_enabled = true\nnative_dir = "{wt}"\nnative_port = 5099\n')
    e = _table(st)["arturo_native"]
    assert e.enabled and e.kind == "service" and e.port == 5099
    assert e.argv == ["bash", str(wt / "services" / "arturo" / "native" / "run.sh")] and e.cwd == str(wt)
    assert e.env == {"ARTURO_NATIVE_GPTLIVE": "1", "ARTURO_NATIVE_PORT": "5099"}
    assert e.env_file == str(Path(st.data_dir) / "config" / "arturo-native.env")


def test_native_defaults_to_the_repo_and_5076_and_stays_off_when_arturo_is_off(tmp_path):
    st = _settings(tmp_path, '[arturo]\nnative_enabled = true\n')
    e = _table(st)["arturo_native"]
    assert e.cwd == str(st.repo_root) and e.port == 5076 and e.enabled
    assert _table(_settings(tmp_path, '[arturo]\nenabled = false\nnative_enabled = true\n'))["arturo_native"].enabled is False


def test_the_watch_covers_every_enabled_service_with_a_port(tmp_path):
    st = _settings(tmp_path, '[arturo]\nnative_enabled = true\n'
                             '[service_watch]\nenabled = true\nalarm_to = "gm"\ndown_after_seconds = 600\n')
    t = _table(st)
    w = t["service_watch"]
    assert w.enabled and w.kind == "beat" and w.interval == 60
    argv = w.argv
    svcs = [argv[i + 1] for i, a in enumerate(argv) if a == "--svc"]
    assert svcs == [f"{n}=127.0.0.1:{t[n].port}" for n in ("gateway", "api", "dashboard", "arturo", "arturo_native")]
    assert argv[argv.index("--alarm-to") + 1] == "gm" and argv[argv.index("--down-after") + 1] == "600"
    st2 = _settings(tmp_path, '[service_watch]\nenabled = true\n')
    svcs2 = [a for a in _table(st2)["service_watch"].argv if "=" in a]
    assert not any(a.startswith("arturo_native=") for a in svcs2)          # a disabled service is not watched


def test_a_wildcard_bind_is_checked_on_loopback(tmp_path):
    st = _settings(tmp_path, '[api]\nhost = "0.0.0.0"\nport = 8888\n[service_watch]\nenabled = true\n')
    assert "api=127.0.0.1:8888" in _table(st)["service_watch"].argv
