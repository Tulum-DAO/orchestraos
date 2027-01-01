"""scripts/scan_real_names.py: a pushed range whose added lines or commit messages name a real person
is refused; names come only from local private sources (here: fictional fixtures).

Every test runs the real scanner against a scratch repo with every live source turned off, HOME and
ORCHESTRA_DIR in tmp, and no global git config, so nothing here reads this machine's people."""
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCANNER = ROOT / "scripts" / "scan_real_names.py"
HOOK = ROOT / ".git-hooks" / "pre-push"
ZERO = "0" * 40
NAMES = ["Harper Lindqvist", "Rowan Thornbury", "Sloane Pemberton", "Hollis Fairbanks"]


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def env(tmp_path):
    names = tmp_path / "names.txt"
    names.write_text("\n".join(NAMES) + "\n")
    e = {k: v for k, v in os.environ.items()
         if k not in ("ORCHESTRA_OWNER_NAMES", "OWNER_NAMES", "POSTCALL_SHAW_NAMES", "NAME_SCAN_LOCAL_ALLOW",
                      "ACCOUNTABILITY_DB", "ARTURO_MESSAGES_STORE", "ARTURO_PEOPLE_URL")}
    e.update({"HOME": str(tmp_path / "home"), "ORCHESTRA_DIR": str(tmp_path / "orch"),
              "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
              "NAME_SCAN_REGISTER_DB": "off", "NAME_SCAN_CONTACTS_DB": "off", "NAME_SCAN_PEOPLE_URL": "off",
              "NAME_SCAN_NAMES_FILE": str(names), "ORCHESTRA_GATE_LOCK": str(tmp_path / "gate.lock")})
    (tmp_path / "home").mkdir()
    return e


@pytest.fixture
def repo(tmp_path, env):
    r = tmp_path / "repo"
    r.mkdir()
    git(r, "init", "-q", "-b", "main")
    git(r, "config", "user.email", "t@example.com")
    git(r, "config", "user.name", "t")
    (r / "a.py").write_text("x = 1\n")
    git(r, "add", "-A")
    git(r, "commit", "-qm", "base")
    git(r, "update-ref", "refs/remotes/origin/main", "HEAD")
    return r


def commit(repo, path, text, msg="change"):
    p = repo / path
    p.write_text((p.read_text() if p.exists() else "") + text)
    git(repo, "add", path)
    git(repo, "commit", "-qm", msg)
    return git(repo, "rev-parse", "HEAD")


def scan(repo, env, *args, stdin="", baseline=None):
    bl = ["--baseline", str(baseline)] if baseline else ["--baseline", str(repo.parent / "none.txt")]
    p = subprocess.run([sys.executable, str(SCANNER), *args, *bl], cwd=repo, env=env, input=stdin,
                       capture_output=True, text=True, timeout=60)
    return p.returncode, p.stderr


def test_a_name_in_an_added_line_blocks_with_file_line_and_token(repo, env):
    base = git(repo, "rev-parse", "HEAD")
    head = commit(repo, "b.py", "ok = True\ncall('harper lindqvist')\n")
    rc, err = scan(repo, env, "--range", base, head)
    assert rc == 1, err
    assert "b.py:2: harper lindqvist" in err


def test_a_surname_or_first_name_alone_blocks(repo, env):
    base = git(repo, "rev-parse", "HEAD")
    head = commit(repo, "b.py", "# ask Thornbury\n# ping Sloane\n")
    rc, err = scan(repo, env, "--range", base, head)
    assert rc == 1 and "b.py:1: thornbury" in err and "b.py:2: sloane" in err, err


def test_a_name_in_a_commit_message_blocks(repo, env):
    base = git(repo, "rev-parse", "HEAD")
    head = commit(repo, "a.py", "y = 2\n", msg="fix: the card for Hollis Fairbanks")
    rc, err = scan(repo, env, "--range", base, head)
    assert rc == 1 and f"commit {head[:8]} message line 1: hollis fairbanks" in err, err


def test_slug_email_and_accent_variants_match(repo, env):
    (Path(env["NAME_SCAN_NAMES_FILE"])).write_text("Renée Ashworth\nHollis Fairbanks\n")
    base = git(repo, "rev-parse", "HEAD")
    head = commit(repo, "b.py", "K = 'person:hollis-fairbanks'\nM = 'hollis.fairbanks@example.com'\nN = 'RENEE_ASHWORTH'\n")
    rc, err = scan(repo, env, "--range", base, head)
    assert rc == 1, err
    assert "b.py:1: hollis fairbanks" in err and "b.py:2: hollis fairbanks" in err and "b.py:3: renee ashworth" in err


def test_a_name_inside_a_longer_word_does_not_match(repo, env):
    base = git(repo, "rev-parse", "HEAD")
    head = commit(repo, "b.py", "hollisworth = 'harperlindqvist'\nsloaned = 1\n")
    rc, err = scan(repo, env, "--range", base, head)
    assert rc == 0, err


def test_a_clean_range_passes(repo, env):
    base = git(repo, "rev-parse", "HEAD")
    head = commit(repo, "b.py", "print('Morgan Ellis at Example Corp')\n")
    rc, err = scan(repo, env, "--range", base, head)
    assert rc == 0 and "clean" in err, err


def test_a_baselined_hit_passes_and_a_new_file_with_it_blocks(repo, env, tmp_path):
    commit(repo, "a.py", "# Rowan Thornbury's old fixture\n")
    bl = tmp_path / "baseline.txt"
    rc, err = scan(repo, env, "--all-files", "--write-baseline", baseline=bl)
    assert rc == 0, err
    keys = [l for l in bl.read_text().splitlines() if not l.startswith("#")]
    assert hashlib.sha256(b"a.py\0rowan thornbury").hexdigest() in keys
    assert "rowan" not in bl.read_text().lower() and "thornbury" not in bl.read_text().lower()   # never a name
    assert scan(repo, env, "--all-files", baseline=bl)[0] == 0
    base = git(repo, "rev-parse", "HEAD")
    head = commit(repo, "a.py", "# Rowan Thornbury again\n")
    assert scan(repo, env, "--range", base, head, baseline=bl)[0] == 0     # same file + token: accepted
    head2 = commit(repo, "c.py", "# Rowan Thornbury\n")
    rc, err = scan(repo, env, "--range", head, head2, baseline=bl)
    assert rc == 1 and "c.py:1: rowan thornbury" in err, err               # a new file: blocks
    head3 = commit(repo, "a.py", "# Sloane Pemberton\n")
    rc, err = scan(repo, env, "--range", head2, head3, baseline=bl)
    assert rc == 1 and "sloane pemberton" in err, err                      # a new token: blocks


def test_the_owner_passes_from_env_file_or_git_config(repo, env, tmp_path):
    base = git(repo, "rev-parse", "HEAD")
    head = commit(repo, "b.py", "# Rowan Thornbury approved it; ask Rowan\n")
    assert scan(repo, env, "--range", base, head)[0] == 1
    assert scan(repo, {**env, "ORCHESTRA_OWNER_NAMES": "Rowan Thornbury"}, "--range", base, head)[0] == 0
    cfg = tmp_path / "orch" / "config"
    cfg.mkdir(parents=True)
    (cfg / "owner-names").write_text("Rowan Thornbury\n")
    assert scan(repo, env, "--range", base, head)[0] == 0
    (cfg / "owner-names").unlink()
    git(repo, "config", "orchestra.ownerName", "Rowan Thornbury")
    assert scan(repo, env, "--range", base, head)[0] == 0


def test_the_owner_allowance_does_not_cover_another_person(repo, env):
    base = git(repo, "rev-parse", "HEAD")
    head = commit(repo, "b.py", "# Rowan Thornbury and Sloane Pemberton\n")
    rc, err = scan(repo, {**env, "ORCHESTRA_OWNER_NAMES": "Rowan Thornbury"}, "--range", base, head)
    assert rc == 1 and "sloane pemberton" in err and "rowan" not in err.lower(), err


def test_a_local_allow_file_skips_a_token(repo, env, tmp_path):
    base = git(repo, "rev-parse", "HEAD")
    head = commit(repo, "b.py", "# ping Sloane\n")
    allow = tmp_path / "allow"
    allow.write_text("# local\nsloane\n")
    assert scan(repo, env, "--range", base, head)[0] == 1
    assert scan(repo, {**env, "NAME_SCAN_LOCAL_ALLOW": str(allow)}, "--range", base, head)[0] == 0


def test_no_source_passes_with_a_note(repo, env):
    e = {k: v for k, v in env.items() if k != "NAME_SCAN_NAMES_FILE"}
    base = git(repo, "rev-parse", "HEAD")
    head = commit(repo, "b.py", "# Harper Lindqvist\n")
    rc, err = scan(repo, e, "--range", base, head)
    assert rc == 0 and "no private name source readable" in err, err


def test_live_sources_register_contacts_and_people_are_read(repo, env, tmp_path):
    e = {k: v for k, v in env.items() if k != "NAME_SCAN_NAMES_FILE"}
    reg = tmp_path / "obligations.db"
    con = sqlite3.connect(reg)
    con.execute("CREATE TABLE obligations (person TEXT, person_key TEXT)")
    con.execute("INSERT INTO obligations VALUES ('Harper Lindqvist', 'harper lindqvist')")
    con.commit()
    con.close()
    contacts = tmp_path / "intake-store.db"
    con = sqlite3.connect(contacts)
    con.execute("CREATE TABLE contacts (handle_key TEXT, handle TEXT, name TEXT, aliases TEXT)")
    con.execute("INSERT INTO contacts VALUES ('k', 'h', 'Sloane Pemberton', ?)", (json.dumps(["Slo Pemberton"]),))
    con.commit()
    con.close()
    people = tmp_path / "people.json"
    people.write_text(json.dumps({"people": [{"name": "Hollis Fairbanks", "aliases": ["Holly Fairbanks"]}]}))
    base = git(repo, "rev-parse", "HEAD")
    head = commit(repo, "b.py", "# Lindqvist\n# Slo Pemberton\n# Holly Fairbanks\n")
    for var, path, line in (("NAME_SCAN_REGISTER_DB", reg, "b.py:1: lindqvist"),
                            ("NAME_SCAN_CONTACTS_DB", contacts, "b.py:2: slo pemberton"),
                            ("NAME_SCAN_PEOPLE_URL", people.as_uri(), "b.py:3: holly fairbanks")):
        rc, err = scan(repo, {**e, var: str(path)}, "--range", base, head)
        assert rc == 1 and line in err, (var, err)


# --- pre-push refs on stdin --------------------------------------------------------------------------

def test_pre_push_scans_only_the_pushed_range(repo, env):
    old = commit(repo, "a.py", "# Harper Lindqvist\n", msg="old")             # already on the remote
    head = commit(repo, "a.py", "y = 3\n", msg="new")
    rc, err = scan(repo, env, "--pre-push", stdin=f"refs/heads/x {head} refs/heads/x {old}\n")
    assert rc == 0, err


def test_pre_push_new_branch_is_compared_with_origin_main(repo, env):
    git(repo, "switch", "-qc", "feature")
    head = commit(repo, "b.py", "# Sloane Pemberton\n")
    rc, err = scan(repo, env, "--pre-push", stdin=f"refs/heads/feature {head} refs/heads/feature {ZERO}\n")
    assert rc == 1 and "b.py:1: sloane pemberton" in err, err
    git(repo, "update-ref", "refs/remotes/origin/main", head)                  # main already carries it
    head2 = commit(repo, "c.py", "z = 1\n")
    rc, err = scan(repo, env, "--pre-push", stdin=f"refs/heads/feature {head2} refs/heads/feature {ZERO}\n")
    assert rc == 0, err


def test_pre_push_a_deleted_ref_is_skipped(repo, env):
    head = commit(repo, "b.py", "# Sloane Pemberton\n")
    rc, err = scan(repo, env, "--pre-push", stdin=f"(delete) {ZERO} refs/heads/x {head}\n")
    assert rc == 0, err


# --- the shared hook runs it ------------------------------------------------------------------------

def _hook(repo, env, local, remote, name="origin"):
    e = {**env, "PATH": "/usr/bin:/bin"}                                        # no detect-secrets
    return subprocess.run(["bash", str(HOOK), name, "url"], cwd=repo, env=e, capture_output=True, text=True,
                          input=f"refs/heads/x {local} refs/heads/x {remote}\n", timeout=60)


def test_the_pre_push_hook_runs_the_name_scan_even_without_detect_secrets(repo, env):
    (repo / "scripts").mkdir()
    shutil.copy(SCANNER, repo / "scripts" / "scan_real_names.py")
    git(repo, "add", "scripts")
    git(repo, "commit", "-qm", "scanner")
    base = git(repo, "rev-parse", "HEAD")
    head = commit(repo, "b.py", "# Sloane Pemberton\n")
    p = _hook(repo, env, head, base)
    assert p.returncode == 1 and "b.py:1: sloane pemberton" in p.stderr, p.stderr
    git(repo, "reset", "-q", "--hard", base)
    clean = commit(repo, "b.py", "# Morgan Ellis\n")
    p = _hook(repo, env, clean, base)
    assert p.returncode == 0, p.stderr


def test_the_pre_push_hook_says_so_when_the_scanner_is_absent(repo, env):
    base = git(repo, "rev-parse", "HEAD")
    head = commit(repo, "b.py", "# Sloane Pemberton\n")
    p = _hook(repo, env, head, base)
    assert p.returncode == 0 and "skipping the real-name scan" in p.stderr, p.stderr


def test_a_name_added_then_removed_inside_one_push_still_blocks(repo, env):
    """grok #1050 r1: the tip no longer carries it, but the commit that added it is still sent."""
    base = git(repo, "rev-parse", "HEAD")
    commit(repo, "b.py", "# call Hollis Fairbanks\n", msg="add")
    p = repo / "b.py"
    p.write_text("# call someone\n")
    git(repo, "add", "b.py")
    git(repo, "commit", "-qm", "remove")
    head = git(repo, "rev-parse", "HEAD")
    rc, err = scan(repo, env, "--range", base, head)
    assert rc == 1 and "hollis fairbanks" in err, err
    rc, err = scan(repo, env, "--pre-push", stdin=f"refs/heads/x {head} refs/heads/x {base}\n")
    assert rc == 1, err


def test_a_merge_of_the_base_brings_no_false_hit(repo, env):
    """A line already on the base (merged in from main) is never a hit of the push."""
    git(repo, "switch", "-qc", "feature")
    old = commit(repo, "c.py", "z = 1\n")                                     # the branch as the remote has it
    git(repo, "switch", "-q", "main")
    commit(repo, "a.py", "# Harper Lindqvist\n", msg="main carries it: Rowan Thornbury")
    git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    git(repo, "switch", "-q", "feature")
    git(repo, "merge", "-q", "--no-edit", "main")
    head = commit(repo, "c.py", "w = 2\n")
    rc, err = scan(repo, env, "--pre-push", stdin=f"refs/heads/feature {head} refs/heads/feature {ZERO}\n")
    assert rc == 0, err
    # an existing branch: main's commit (its message names someone) comes in through the merge, but is on a remote
    rc, err = scan(repo, env, "--pre-push", stdin=f"refs/heads/feature {head} refs/heads/feature {old}\n")
    assert rc == 0, err



def test_a_name_in_a_binary_or_nul_file_still_blocks(repo, env):
    """r1 M1: git would print "Binary files differ"; the scan diffs it as text."""
    base = git(repo, "rev-parse", "HEAD")
    (repo / "blob.dat").write_bytes(b"\x00\x01header\ncall sloane pemberton\n")
    (repo / ".gitattributes").write_text("*.txt -diff\n")
    (repo / "notes.txt").write_text("ask hollis fairbanks\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "blobs")
    rc, err = scan(repo, env, "--range", base, git(repo, "rev-parse", "HEAD"))
    assert rc == 1 and "blob.dat" in err and "notes.txt" in err, err


def test_an_added_line_that_looks_like_a_header_is_still_scanned(repo, env):
    """r1 M2: content "++ x" shows as "+++ x" in the diff; it is a line, not a file header."""
    base = git(repo, "rev-parse", "HEAD")
    head = commit(repo, "b.md", "++ /dev/null\nharper lindqvist\n++ b/other.md\nrowan thornbury\n")
    rc, err = scan(repo, env, "--range", base, head)
    assert rc == 1 and "b.md:2: harper lindqvist" in err and "b.md:4: rowan thornbury" in err, err


def test_a_present_but_unreadable_source_refuses_and_an_absent_one_passes(repo, env, tmp_path):
    """r1 M3: absent (a public clone) passes with a note; present but unreadable refuses, naming the source."""
    e = dict(env)
    e.pop("NAME_SCAN_NAMES_FILE")
    base = git(repo, "rev-parse", "HEAD")
    head = commit(repo, "b.py", "x = 2\n")
    rc, err = scan(repo, e, "--range", base, head)
    assert rc == 0 and "no private name source" in err, err
    bad = tmp_path / "corrupt.db"
    bad.write_bytes(b"this is not a sqlite database at all" * 100)
    rc, err = scan(repo, dict(e, NAME_SCAN_REGISTER_DB=str(bad)), "--range", base, head)
    assert rc == 1 and "register" in err and "could not be read" in err, err


def test_the_people_api_answering_an_error_refuses_and_a_dead_port_passes(repo, env):
    import http.server
    import threading
    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(500)
            self.end_headers()
        def log_message(self, *a):
            pass
    srv = http.server.HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        e = dict(env)
        e.pop("NAME_SCAN_NAMES_FILE")
        base = git(repo, "rev-parse", "HEAD")
        head = commit(repo, "b.py", "x = 2\n")
        rc, err = scan(repo, dict(e, NAME_SCAN_PEOPLE_URL=f"http://127.0.0.1:{srv.server_port}/api/people"),
                       "--range", base, head)
        assert rc == 1 and "people API (HTTP 500)" in err, err
    finally:
        srv.shutdown()
        srv.server_close()
    rc, err = scan(repo, dict(e, NAME_SCAN_PEOPLE_URL=f"http://127.0.0.1:{srv.server_port}/api/people"),
                   "--range", base, head)
    assert rc == 0, err


def test_the_baseline_is_local_and_written_private(repo, env, tmp_path):
    """r1 H1: never in the repo; the default lives under ORCHESTRA_DIR/config, mode 0600."""
    commit(repo, "a.py", "# Harper Lindqvist\n")
    bl = Path(env["ORCHESTRA_DIR"]) / "config" / "name-scan.baseline"
    p = subprocess.run([sys.executable, str(SCANNER), "--all-files", "--write-baseline"], cwd=repo, env=env,
                       capture_output=True, text=True, timeout=60)
    assert p.returncode == 0 and bl.exists(), p.stderr
    assert oct(bl.stat().st_mode & 0o777) == "0o600"
    assert "harper" not in bl.read_text().lower()
    p = subprocess.run([sys.executable, str(SCANNER), "--all-files"], cwd=repo, env=env,
                       capture_output=True, text=True, timeout=60)
    assert p.returncode == 0, p.stderr
    assert not (ROOT / "scripts" / "real_names_baseline.txt").exists()



def test_a_name_after_a_carriage_return_or_form_feed_in_a_line_still_blocks(repo, env):
    """review r2 MED-1: a text-mode read splits a line at CR/FF/U+2028; the fragment had no "+" and was dropped."""
    base = git(repo, "rev-parse", "HEAD")
    (repo / "log.txt").write_bytes(b"progress 10%\rcall harper lindqvist\nx\x0cask rowan thornbury\n"
                                   + "y\u2028sloane pemberton\n".encode())
    git(repo, "add", "log.txt")
    git(repo, "commit", "-qm", "log")
    rc, err = scan(repo, env, "--range", base, git(repo, "rev-parse", "HEAD"))
    assert rc == 1 and "harper lindqvist" in err and "rowan thornbury" in err and "sloane pemberton" in err, err


def test_a_commit_on_another_remote_is_still_scanned_when_pushed_here(repo, env):
    """review r2 MED-3: --remotes excluded every remote's commits; only the target remote's count as published."""
    base = git(repo, "rev-parse", "HEAD")
    head = commit(repo, "b.py", "# Hollis Fairbanks\n", msg="wip")
    git(repo, "update-ref", "refs/remotes/private/wip", head)                 # on a PRIVATE remote already
    rc, err = scan(repo, env, "--pre-push", "--remote", "origin", stdin=f"refs/heads/x {head} refs/heads/x {base}\n")
    assert rc == 1 and "hollis fairbanks" in err, err
    rc, err = scan(repo, env, "--pre-push", "--remote", "private", stdin=f"refs/heads/x {head} refs/heads/x {ZERO}\n")
    assert rc == 0, err                                                       # going back where it already is


def test_an_evil_merges_own_lines_still_block(repo, env):
    """review r2 MED-5: a merge that resolves a conflict with a new line carries that line; it is scanned."""
    git(repo, "switch", "-qc", "feature")
    old = commit(repo, "a.py", "feature = 1\n")
    git(repo, "switch", "-q", "main")
    commit(repo, "a.py", "main = 1\n")
    git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    git(repo, "switch", "-q", "feature")
    subprocess.run(["git", "-C", str(repo), "merge", "-q", "main"], capture_output=True)   # conflicts
    (repo / "a.py").write_text("x = 1\nresolved = 'rowan thornbury'\n")
    git(repo, "add", "a.py")
    git(repo, "commit", "-qm", "merge main")
    head = git(repo, "rev-parse", "HEAD")
    rc, err = scan(repo, env, "--pre-push", stdin=f"refs/heads/feature {head} refs/heads/feature {old}\n")
    assert rc == 1 and "rowan thornbury" in err, err


def test_an_error_on_the_default_port_refuses_only_on_an_orchestra_install(monkeypatch, tmp_path):
    """review r2 MED-2: Jupyter also answers on 8888; an error there is absent unless this is an orchestra install."""
    import importlib.util
    import urllib.error
    spec = importlib.util.spec_from_file_location("srn_mod", SCANNER)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    def boom(*a, **k):
        raise urllib.error.HTTPError("http://127.0.0.1:8888/api/people", 404, "nope", {}, None)
    monkeypatch.setattr(m.urllib.request, "urlopen", boom)
    for k in ("NAME_SCAN_PEOPLE_URL", "ARTURO_PEOPLE_URL", "ORCHESTRA_API_PORT", "ACCOUNTABILITY_DB",
              "ARTURO_MESSAGES_STORE"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("NAME_SCAN_REGISTER_DB", "off")
    monkeypatch.setenv("NAME_SCAN_CONTACTS_DB", "off")
    monkeypatch.setenv("ORCHESTRA_DIR", str(tmp_path / "no-install"))
    assert m.live_names() == (set(), [])                                      # a plain clone: absent, passes
    (tmp_path / "install").mkdir()
    monkeypatch.setenv("ORCHESTRA_DIR", str(tmp_path / "install"))
    with pytest.raises(m.SourceError):
        m.live_names()



def test_a_file_of_hashed_names_is_refused_whatever_it_is_called(repo, env):
    """gm msg_f959930a: the #1050 leak was a baseline of sha256(path + NUL + token); any digest of a name is refused."""
    import hashlib
    base = git(repo, "rev-parse", "HEAD")
    (repo / "data").mkdir()
    (repo / "data" / "fixture_digest.txt").write_text(
        "# digests\n"
        + hashlib.sha256(b"a.py\0harper lindqvist").hexdigest() + "\n"
        + "x = '" + hashlib.md5(b"Rowan Thornbury").hexdigest() + "'\n"
        + hashlib.sha1(b"sloane_pemberton").hexdigest() + "\n"
        + hashlib.sha256(b"an ordinary string").hexdigest() + "\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "digests")
    rc, err = scan(repo, env, "--range", base, git(repo, "rev-parse", "HEAD"))
    assert rc == 1, err
    assert "fixture_digest.txt:2: a hash of a real name" in err
    assert "fixture_digest.txt:3: a hash of a real name" in err
    assert "fixture_digest.txt:4: a hash of a real name" in err
    assert "fixture_digest.txt:5" not in err                                   # a hash of something else passes


def test_the_hook_passes_its_remote_to_the_scan(repo, env):
    """review r3 LOW-6: a push to a remote the commit already sits on passes; to another remote it is scanned."""
    (repo / "scripts").mkdir()
    shutil.copy(SCANNER, repo / "scripts" / "scan_real_names.py")
    git(repo, "add", "scripts")
    git(repo, "commit", "-qm", "scanner")
    git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    git(repo, "update-ref", "refs/remotes/private/main", "HEAD")
    base = git(repo, "rev-parse", "HEAD")
    head = commit(repo, "b.py", "# Hollis Fairbanks\n", msg="wip")
    git(repo, "update-ref", "refs/remotes/private/wip", head)
    assert _hook(repo, env, head, ZERO, name="private").returncode == 0
    assert _hook(repo, env, head, base, name="origin").returncode == 1


def test_an_existing_0644_baseline_becomes_0600(repo, env):
    bl = Path(env["ORCHESTRA_DIR"]) / "config" / "name-scan.baseline"
    bl.parent.mkdir(parents=True)
    bl.write_text("")
    bl.chmod(0o644)
    p = subprocess.run([sys.executable, str(SCANNER), "--all-files", "--write-baseline"], cwd=repo, env=env,
                       capture_output=True, text=True, timeout=60)
    assert p.returncode == 0, p.stderr
    assert oct(bl.stat().st_mode & 0o777) == "0o600"


def test_a_new_branch_is_compared_with_the_target_remotes_main(repo, env):
    """review r3 LOW-1: origin private, the public repo a second remote: origin/main's commits are not public."""
    git(repo, "update-ref", "refs/remotes/public/main", "HEAD")
    head = commit(repo, "b.py", "# Harper Lindqvist\n", msg="private work")
    git(repo, "update-ref", "refs/remotes/origin/main", head)                 # on the PRIVATE origin only
    git(repo, "switch", "-qc", "feature")
    tip = commit(repo, "c.py", "z = 1\n")
    rc, err = scan(repo, env, "--pre-push", "--remote", "public", stdin=f"refs/heads/feature {tip} refs/heads/feature {ZERO}\n")
    assert rc == 1 and "harper lindqvist" in err, err
