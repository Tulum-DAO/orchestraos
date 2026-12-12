"""provision_claude_account.sh: links the fleet entries, leaves the login alone, never overwrites.
Scratch HOME and FLEET_SRC only; never a real ~/.claude."""
import hashlib
import os
import subprocess

import scripts.profile_switcher as PS

SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "provision_claude_account.sh")


def _setup(tmp_path):
    fleet = tmp_path / "fleet"
    for d in ("hooks", "skills", "agents", "commands", "plugins"):
        (fleet / d).mkdir(parents=True)
    (fleet / "settings.json").write_text("{}")
    (fleet / "CLAUDE.md").write_text("# fleet")
    (fleet / ".credentials.json").write_text("FLEET-LOGIN-FIXTURE")
    acct = tmp_path / ".claude-acct2"
    acct.mkdir(mode=0o700)
    (acct / ".credentials.json").write_text("ACCT2-LOGIN-FIXTURE")
    (acct / ".claude.json").write_text('{"oauthAccount": {"emailAddress": "two@example.invalid"}}')
    return fleet, acct


def _run(tmp_path, fleet, *args):
    return subprocess.run(["sh", SCRIPT, *args], capture_output=True, text=True, timeout=30,
                          env={"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "FLEET_SRC": str(fleet)})


def _md5(p):
    return hashlib.md5(open(p, "rb").read()).hexdigest()


def test_links_every_required_entry_and_leaves_the_login_alone(tmp_path):
    fleet, acct = _setup(tmp_path)
    before = (_md5(acct / ".credentials.json"), _md5(acct / ".claude.json"))
    assert PS.provision_gaps(str(acct), str(fleet)) == list(PS.FLEET_REQUIRED)
    r = _run(tmp_path, fleet, "acct2", "--dry-run")
    assert r.returncode == 0 and "would  ln -s" in r.stdout
    assert not (acct / "settings.json").exists()                     # a dry run changes nothing
    r = _run(tmp_path, fleet, "acct2")
    assert r.returncode == 0, r.stderr
    assert PS.provision_gaps(str(acct), str(fleet)) == []
    assert (acct / "plugins").is_symlink()
    assert not (acct / ".credentials.json").is_symlink() and not (acct / ".claude.json").is_symlink()
    assert (_md5(acct / ".credentials.json"), _md5(acct / ".claude.json")) == before
    assert "FIXTURE" not in r.stdout                                  # never prints a login file
    assert _run(tmp_path, fleet, "acct2").returncode == 0             # idempotent


def test_never_overwrites_an_existing_entry(tmp_path):
    fleet, acct = _setup(tmp_path)
    (acct / "settings.json").write_text('{"mine": true}')
    r = _run(tmp_path, fleet, "acct2")
    assert r.returncode == 3 and "EXISTS settings.json" in r.stdout
    assert (acct / "settings.json").read_text() == '{"mine": true}'
    assert PS.provision_gaps(str(acct), str(fleet)) == ["settings.json"]


def test_refuses_a_bad_label_a_missing_dir_and_the_fleet_dir_itself(tmp_path):
    fleet, _acct = _setup(tmp_path)
    assert _run(tmp_path, fleet, "../x").returncode == 2
    assert _run(tmp_path, fleet, "nobody").returncode == 2
    os.symlink(fleet, tmp_path / ".claude-same")
    assert _run(tmp_path, fleet, "same").returncode == 2
