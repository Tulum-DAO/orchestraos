"""SWAPPING WITH NO OUTCOME (gm msg_aa07b749, 2026-12-01; review fixes): no state without an exit path.

Live: gm sat SWAPPING from 08:31Z to 15:27Z. The beat is cut at 600 s; a cut between write_state("SWAPPING")
and the swap outcome left SWAPPING, and no beat ever left it. It was reset to READY by hand four times.
Now a SWAPPING whose writer process is dead (or, with no pid recorded, older than the cut plus a margin) is
stale: it goes DEGRADED ("swapping-no-outcome", so the fire watcher pages) and the next beat goes back to the
state the swap started from, then dispatches. A death is rescued on the same beat. A swap still running in
another process is never touched. If the identity moved, it stays DEGRADED and pages: no guessed completion.
Drives the REAL BgArm + BgStateStore; only seams are faked."""
import sys

import pytest

sys.path.insert(0, "scripts")
from lineage_daemon.wal.bg_state import BgStateStore  # noqa: E402
from lineage_daemon.wal.bg_arm import BgArm, SWAPPING_STALE_S  # noqa: E402

ROOT = "gm"


class _Cut(BaseException):
    """The beat's 600 s cut (SIGTERM/timeout): not an Exception, so nothing in the swap catches it."""


class _Seams:
    def __init__(self):
        self.calls = []
        self.cut_hydrate = False

    def spawn(self, root, green_alias):
        self.calls.append("spawn")
        return {"alias": green_alias, "pid": 4242, "detached": True}

    def register_provisional(self, root, green_alias, generation=None, model=None):
        self.calls.append("register_provisional")

    def project_now(self, root):
        self.calls.append("project_now")

    def verify(self, root, green_alias):
        self.calls.append("verify")
        return True

    def hydrate(self, root, green_alias, since_seq):
        self.calls.append("hydrate")
        if self.cut_hydrate:
            raise _Cut()

    def produce(self, root, green_alias):
        self.calls.append("produce")

    def swap(self, root, green, blue_generation_id):
        self.calls.append("swap")
        return type("O", (), {"status": "complete"})()

    def reap(self, root, blue):
        self.calls.append("reap")


def _arm(tmp_path, seams, pid_alive=lambda pid: False):
    (tmp_path / f"{ROOT}.bg_enabled").write_text("")
    return BgArm(str(tmp_path), ROOT, seams=seams, blue_wal_event_count_fn=lambda: 1,
                 cutover_active=lambda: True, blue_pane_pid_fn=lambda root: 4242,
                 swap_pid_alive_fn=pid_alive)


def _obs(ctx_pct=0.85, blue_gen=2190, death=None):
    return {"root": ROOT, "runtime": "claude", "ctx_pct": ctx_pct, "death": death,
            "ceiling_calibrated": True, "blue_generation_id": blue_gen,
            "green": {"generation": 151, "model": "claude-opus-5-5[1m]"}}


def _doc(tmp_path):
    return BgStateStore(str(tmp_path), ROOT).read()


def _state(tmp_path):
    d = _doc(tmp_path)
    return d["state"], (d.get("history") or [{}])[-1].get("reason")


def _stuck(tmp_path, **kw):
    """READY green, then a swap beat cut mid final-cut hydrate: SWAPPING with no outcome."""
    seams = _Seams()
    arm = _arm(tmp_path, seams, **kw)
    arm.beat(_obs(ctx_pct=0.72))
    arm.beat(_obs(ctx_pct=0.75))
    assert _state(tmp_path)[0] == "READY"
    seams.cut_hydrate = True
    with pytest.raises(_Cut):
        arm.beat(_obs())
    assert _state(tmp_path)[0] == "SWAPPING"
    seams.cut_hydrate = False
    return seams, arm


def _meta(tmp_path, k, v):
    BgStateStore(str(tmp_path), ROOT).write_meta(k, v)


def test_a_cut_swap_goes_degraded_then_is_re_driven_from_ready(tmp_path):
    seams, arm = _stuck(tmp_path)
    _meta(tmp_path, "swapping_pid", 999_999)            # the cut beat's process: gone
    arm.beat(_obs())
    assert _state(tmp_path) == ("DEGRADED", "swapping-no-outcome")
    n = seams.calls.count("swap")
    arm.beat(_obs())                                     # identity unchanged: back to READY, swap re-driven
    reasons = [h["reason"] for h in _doc(tmp_path)["history"]]
    assert "re-decide:swapping-no-outcome" in reasons
    assert seams.calls.count("swap") == n + 1
    assert _state(tmp_path)[0] == "DRAINED"


def test_a_swap_still_running_in_another_process_is_never_touched(tmp_path):
    seams, arm = _stuck(tmp_path, pid_alive=lambda pid: True)
    _meta(tmp_path, "swapping_pid", 999_999)            # e.g. a hand-run beat, mid final-cut hydrate
    for _ in range(5):
        arm.beat(_obs())
        arm.beat(_obs(death="oom"))
    assert _state(tmp_path)[0] == "SWAPPING"
    assert "swap" not in seams.calls


def test_legacy_swapping_without_a_pid_waits_out_the_beat_cut(tmp_path):
    seams, arm = _stuck(tmp_path, pid_alive=lambda pid: True)
    _meta(tmp_path, "swapping_pid", None)
    _meta(tmp_path, "swapping_at", 1_000.0)
    arm._now = lambda: 1_000.0 + SWAPPING_STALE_S - 60
    arm.beat(_obs())
    assert _state(tmp_path)[0] == "SWAPPING"            # younger than the cut + margin: may still run
    arm._now = lambda: 1_000.0 + SWAPPING_STALE_S + 60
    arm.beat(_obs())
    assert _state(tmp_path) == ("DEGRADED", "swapping-no-outcome")


def test_a_swapping_older_than_this_code_is_aged_from_the_first_beat_that_sees_it(tmp_path):
    seams, arm = _stuck(tmp_path, pid_alive=lambda pid: True)
    for k in ("swapping_pid", "swapping_at"):
        _meta(tmp_path, k, None)
    arm._now = lambda: 5_000.0
    arm.beat(_obs())
    assert _state(tmp_path)[0] == "SWAPPING"
    arm._now = lambda: 5_000.0 + SWAPPING_STALE_S + 1
    arm.beat(_obs())
    assert _state(tmp_path) == ("DEGRADED", "swapping-no-outcome")


def test_a_dead_blue_is_rescued_on_the_same_beat(tmp_path):
    seams, arm = _stuck(tmp_path)
    _meta(tmp_path, "swapping_pid", 999_999)
    arm.beat(_obs(ctx_pct=0.05, death="oom"))
    assert seams.calls.count("swap") == 1               # never held behind the DEGRADED step
    assert _state(tmp_path)[0] == "DRAINED"


def test_identity_moved_stays_degraded_and_never_guesses_a_completion(tmp_path):
    seams, arm = _stuck(tmp_path)
    _meta(tmp_path, "swapping_pid", 999_999)
    for _ in range(4):
        arm.beat(_obs(blue_gen=2215))                    # canonical now names another generation
    assert _state(tmp_path) == ("DEGRADED", "swapping-no-outcome")
    assert "swap" not in seams.calls and "reap" not in seams.calls


def test_a_swap_cut_from_prewarming_never_comes_back_as_ready(tmp_path):
    seams = _Seams()
    arm = _arm(tmp_path, seams)
    st = BgStateStore(str(tmp_path), ROOT)
    st.write_state("PREWARMING", reason="ctx:prewarm")
    for k, v in (("swapping_from_state", "PREWARMING"), ("swapping_blue_generation_id", 2190),
                 ("swapping_pid", 999_999)):
        st.write_meta(k, v)
    st.write_state("SWAPPING", reason="death")
    arm.beat(_obs())
    assert _state(tmp_path) == ("DEGRADED", "swapping-no-outcome")
    arm.beat(_obs())
    hist = _doc(tmp_path)["history"]
    k = [h["reason"] for h in hist].index("re-decide:swapping-no-outcome")
    assert hist[k]["state"] == "PREWARMING"              # an unverified green is never written READY


def test_a_completed_swap_never_counts_as_stale(tmp_path):
    seams = _Seams()
    arm = _arm(tmp_path, seams)
    arm.beat(_obs(ctx_pct=0.72))
    arm.beat(_obs(ctx_pct=0.75))
    arm.beat(_obs())
    assert _state(tmp_path)[0] == "DRAINED"
    arm.beat(_obs())
    assert "swapping-no-outcome" not in [h["reason"] for h in _doc(tmp_path)["history"]]
