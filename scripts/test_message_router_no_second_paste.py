"""IDEMPOTENT delivery: the router never pastes a message a second time (gm msg_81045b30, 2026-12-01).

Live: msg_a658d998 (orchestraos-builder -> macos-dev, 15:18:14Z) reached the seat as ONE turn carrying the
banner TWICE. On a slow host the first paste reached the composer after its 0.7 s receipt read, the router
logged "paste attempt 1 not in input line" and pasted again. Fake pane, no real tmux."""
import importlib.util
import sys
import types
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

TEXT = "[MSG from orchestraos-builder | high] (sent 0m ago) #763 live: send-signing public key path"


def _router():
    spec = importlib.util.spec_from_file_location("message_router_nsp", HERE / "message-router.py")
    R = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(R)
    return R


class LatePane:
    """A paste reaches the composer only after `late` screen reads (a slow host)."""

    def __init__(self, late):
        self.late, self.pending = late, []
        self.composer, self.scroll, self.buffer = "", ["  earlier output"], ""
        self.pastes = 0

    def split(self, session, runtime=None):
        for p in self.pending:
            p[0] -= 1
        while self.pending and self.pending[0][0] < 0:
            self.composer += self.pending.pop(0)[1]
        return list(self.scroll), f"❯ {self.composer}", True

    def tmux(self, *args, **kw):
        if args[0] == "set-buffer":
            self.buffer = args[-1]
        elif args[0] == "paste-buffer":
            self.pastes += 1
            self.pending.append([self.late, self.buffer])
        elif args[0] == "send-keys" and args[-1] == "Enter" and self.composer:
            self.scroll.append(f"> {self.composer}")
            self.composer = ""
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")


def _rig(monkeypatch, tmp_path, pane):
    monkeypatch.setenv("WATCH_GATEWAY_INJECT_JOURNAL_DIR", str(tmp_path / "journal"))
    R = _router()
    monkeypatch.setattr(R, "tmux", pane.tmux)
    monkeypatch.setattr(R, "pane_split", pane.split)
    monkeypatch.setattr(R, "fence_check", lambda *a, **k: None, raising=False)
    monkeypatch.setattr(R, "exit_copy_mode", lambda s: None)
    monkeypatch.setattr(R, "composer_is_ghost", lambda s, rt=None: False)
    monkeypatch.setattr(R, "_input_line_typed", lambda s, rt=None: False)
    monkeypatch.setattr(R.time, "sleep", lambda s: None)
    return R


def test_a_paste_that_lands_late_is_delivered_once(monkeypatch, tmp_path):
    pane = LatePane(late=1)
    R = _rig(monkeypatch, tmp_path, pane)
    assert R._inject_unlocked("macos-dev", TEXT, journal=[]) == "submitted"
    assert pane.pastes == 1, pane.pastes
    assert sum(l.count("[MSG from orchestraos-builder") for l in pane.scroll) == 1   # the banner once
    assert pane.composer == ""


def test_a_paste_that_lands_at_once_is_unchanged(monkeypatch, tmp_path):
    pane = LatePane(late=0)
    R = _rig(monkeypatch, tmp_path, pane)
    assert R._inject_unlocked("macos-dev", TEXT, journal=[]) == "submitted"
    assert pane.pastes == 1


def test_a_paste_that_never_lands_is_still_retried_once_then_failed(monkeypatch, tmp_path):
    pane = LatePane(late=10 ** 6)
    R = _rig(monkeypatch, tmp_path, pane)
    assert R._inject_unlocked("macos-dev", TEXT, journal=[]) == "failed"
    assert pane.pastes == 2
