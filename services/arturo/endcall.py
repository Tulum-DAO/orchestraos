# endcall.py — finalize + sanitized summary + frozen marker + gm injection + drop-watchdog.
import re
import json as _json
import os as _os
import time as _time
from pathlib import Path as _Path

from services.arturo.call_journal import _atomic_write
from services.arturo import assistant_name as _assistant_name

VC_RE = re.compile(r"^vc_[A-Za-z0-9_-]{4,64}\Z")

# Control/format classes stripped (B2): C0+DEL, C1 (U+0080-9F), bidi overrides/isolates
# (U+202A-202E, U+2066-2069), zero-width + directional marks (U+200B-200F), line/para
# separators (U+2028/2029), BOM (U+FEFF). This text crosses into the LIVE gm composer +
# is rendered in the shared chat grammar, so visual-spoofing of the frozen marker matters.
# NB \t (\x09) IS stripped (AGY): a tab into the tmux composer can trigger tab-completion.
_CTRL_RE = re.compile(
    "[\x00-\x1f\x7f-\x9f\u200b-\u200f\u2028\u2029\u202a-\u202e\u2066-\u2069\ufeff]")


def sanitize_summary(raw: str) -> str:
    # Model text derived from USER speech → treat like an attachment filename (spec §7.2.2):
    # allow a SINGLE \n between the two lines; strip all other control/format chars; cap ~300.
    raw = (raw or "").replace("\r\n", "\n").replace("\r", "\n")
    parts = raw.split("\n")
    lines = [_CTRL_RE.sub("", p).strip() for p in parts if p.strip()]
    s = "\n".join(lines[:2])
    return s[:300]


def build_full_transcript(turns, max_chars=6000):
    """the operator REQUIREMENT (2026-08-10): gm receives the call IN ENTIRETY, never fragments — the
    end-of-call injection must carry the FULL chronological transcript (not a 2-line summary),
    so gm can mine it for the operator's commissions/feedback. Each turn is sanitized like the summary
    (control/bidi-safe, §7.2 class) since it's model+user speech entering gm's composer; capped
    to keep the injection bounded (the frozen [voice-call:] marker + JSON path still carry the
    canonical complete record for anything truncated)."""
    lines = []
    for t in turns:
        role = t.get("role")
        if role == "tool":
            lines.append(f"[tool: {t.get('tool', '?')}]")
        elif role in ("user", "arturo"):
            who = "Operator" if role == "user" else _assistant_name.name()
            txt = sanitize_summary(t.get("text", "")).replace("\n", " ")
            if txt:
                lines.append(f"{who}: {txt}")
    if unanswered_tail(turns)[1]:
        lines.append(NO_REPLY_LINE)          # a reader never pairs the last words with an earlier reply
    body = "\n".join(lines)
    if len(body) > max_chars:
        body = body[:max_chars] + "\n…(truncated — full transcript in the linked JSON)"
    return body


# a hesitation sound, hyphens dropped: uh, uhh ("Uh-h"), uh-huh, um, er(m), oh, ah, hmm, mm-hm, mhm
SOUND = r"(u+h+(h*u*h+)?|u+m+|e+r+m*|o+h+|a+h+|h*m+(h*m+)?)"


def bare_sound(text):
    """True when `text` has words and every one is a hesitation sound: no reply at all ("Uh-h", "uh.": the start of a
    reply the live model dropped when the caller went on)."""
    # every word counts, in any script, digits included ("Um, 42." and "Uh, 你好" are replies); only punctuation and
    # spaces may sit between the sounds
    words = re.findall(r"\w+", (text or "").lower().replace("-", ""))
    return bool(words) and all(re.fullmatch(SOUND, w) for w in words)


NO_REPLY_LINE = "(no reply to the operator's last words before the call ended)"
# A closing word is no ask: "thanks", "okay, bye!", "that's all".
_CLOSER = re.compile(r"^(?:(?:ok(?:ay)?|alright|all right|cool|great|perfect|awesome|nice|got it|good|sounds good|"
                     r"thanks?|thank you|bye|goodbye|see you|later|that's (?:all|it))[\s,.!]*)+$", re.I)


def unanswered_tail(turns):
    """(the turns before it, the ask) when the operator's last words in the call got no reply after them, else (turns,
    None). A hesitation sound is no reply and a closing word is no ask. A real call (2027-01-02): the journal ended on
    "What approval am I looking at?" and its tool run, and the summary paired that ask with the reply before it."""
    for i in range(len(turns) - 1, -1, -1):
        t = turns[i]
        text = " ".join(str(t.get("text") or "").split())
        if t.get("role") == "arturo" and text and not bare_sound(text):
            return turns, None
        if t.get("role") == "user" and text:
            return (turns, None) if _CLOSER.match(text) else (turns[:i], text)
    return turns, None


def spoken_turns(turns):
    """The call's turns without Arturo turns that are only a hesitation sound."""
    return [t for t in turns if not (t.get("role") == "arturo" and bare_sound(t.get("text", "")))]


def short_call_literal(turns):
    """Return the only permitted GM digest for fewer than two non-empty user turns, or for a call
    where Arturo never answered (a hesitation sound is no answer).

    A short call does not carry enough evidence for an interpretive summary, and a call with no reply
    leaves nothing to report but what was said: a model would read a fragment ("it can") as a request.
    This string is composed solely from the literal user turns and literal Arturo reply, so it cannot
    invent a person, time, decision, or follow-up.
    """
    turns = spoken_turns(turns)
    users = [sanitize_summary(t.get("text", "")).replace("\n", " ") for t in turns
             if t.get("role") == "user" and sanitize_summary(t.get("text", ""))]
    replies = [sanitize_summary(t.get("text", "")).replace("\n", " ") for t in turns
               if t.get("role") == "arturo" and sanitize_summary(t.get("text", ""))]
    if len(users) >= 2:
        if replies:
            return None
        return f"{len(users)} turns: " + " / ".join(repr(u) for u in users[-3:]) + "; no reply"
    if not users:
        return "0 turns; no reply" if not replies else f"0 turns; reply: {replies[-1]!r}"
    noun = "turn" if len(users) == 1 else "turns"
    reply = "no reply" if not replies else f"reply: {replies[-1]!r}"
    return f"{len(users)} {noun}: {users[-1]!r}; {reply}"


# The non-claim words a call digest may use beyond the transcript: the label, the reporting verbs and
# the closing line the digest prompt asks for. Deliberately no names, times, places, numbers, decisions
# or actions -- those must come from the call itself. The digest prompt lists these same words. The
# owner's own name (the caller) is added by the caller of digest_is_grounded, never written here.
DIGEST_FRAME_WORDS = ("FYI", "handled", "by", "the", "asked", "said", "wanted", "about",
                      "and", "that", "Nothing", "left", "open")


def digest_is_grounded(digest, turns, wrapper_words=()):
    """True only when every meaningful digest token appears in the call transcript.

    The optional wrapper words cover the non-claim label (for example, "FYI, handled by
    Arturo").  A model-introduced person, time, decision, or status word makes this fail closed.
    """
    source = set(re.findall(r"[a-z0-9]+", " ".join(
        sanitize_summary(t.get("text", "")).lower() for t in turns
        if t.get("role") in ("user", "arturo"))))
    allowed = {str(w).lower() for w in wrapper_words}
    words = re.findall(r"[a-z0-9]+", sanitize_summary(digest).lower())
    # a short token is exempt ("a", "to", "it") unless it carries a digit: a number must come from the call
    return bool(words) and all((len(w) < 3 and not any(c.isdigit() for c in w)) or w in source or w in allowed
                               for w in words)


def build_marker(call_id: str, abs_path: str) -> str:
    if not VC_RE.match(call_id):
        raise ValueError("bad call_id")
    # abs_path is server-constructed, but validate defensively (AGY): absolute, no control
    # chars, and the basename must be this exact call_id's file — no smuggling into the marker.
    if not (abs_path.startswith("/") and abs_path.endswith(f"/{call_id}.json")
            and not re.search(r"[\x00-\x1f\x7f]", abs_path)):
        raise ValueError("bad abs_path")
    return f"[voice-call: {call_id} {abs_path}]"


def _default_post(session, text):
    # POST the hardened gateway seam; returns the HTTP status code.
    # ISOLATION GUARD (gm 2026-08-11 flagged a real leak): a finalize test whose gm-inject wasn't
    # stubbed — or whose async inject thread outlived a monkeypatch teardown — reached the LIVE gm
    # inbox with a pytest temp path. Hard-block the real network POST whenever running under pytest,
    # independent of monkeypatch discipline. Returns a non-200/non-409 code → inject_to_gm treats it
    # as a structural stop (no retry, no outbox), so no test can ever hit the live gateway.
    if _os.environ.get("PYTEST_CURRENT_TEST"):
        return 599
    import urllib.request
    import urllib.error
    from services.arturo import gateway_conf as gc
    body = _json.dumps({"session": session, "text": text, "accepts": ["held"]}).encode()
    req = urllib.request.Request(gc.AGENT_MESSAGE_URL, data=body, method="POST",
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {gc.token()}"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code


# Each gateway delivery to a seat leaves an agent-inject-*.md file with the full text, under the
# gateway's CHIP_DODGE_TMP_DIR (default /tmp; watch_gateway.py reads the same variable).
INJECT_EVIDENCE_GLOB = _os.path.join(_os.environ.get("CHIP_DODGE_TMP_DIR", "/tmp"), "agent-inject-*.md")


def delivered_evidence(marker, since):
    """True if a gateway inject file newer than `since` carries `marker` (gm msg_f9106d0c: a POST
    that times out at 10 s under load has often ALREADY delivered; without this check the sweeper
    re-delivered one call's transcript to gm 9 times)."""
    import glob as _glob
    for f in _glob.glob(INJECT_EVIDENCE_GLOB):
        try:
            if _os.path.getmtime(f) < since:
                continue
            with open(f, errors="replace") as fh:
                if marker in fh.read():
                    return True
        except OSError:
            continue
    return False


def inject_to_gm(session, summary, marker, post=None, max_attempts=6, base_delay=1.0, transcript=None,
                 since=None):
    # the operator REQUIREMENT: gm receives the call IN ENTIRETY. When `transcript` (already per-turn
    # sanitized by build_full_transcript) is provided, the injected message carries the FULL
    # chronological transcript + the frozen marker (path to the canonical JSON for anything
    # truncated). Falls back to the 2-line summary when no transcript is passed. 409 = gm busy →
    # park-and-retry; on give-up the durable JSON stays on disk.
    post = post or _default_post
    summary = sanitize_summary(summary)   # defense-in-depth: last gate before gm's composer
    if transcript:
        text = (f"Voice call ended ({summary.splitlines()[0] if summary else 'complete'}). "
                f"FULL TRANSCRIPT below — mine it for the operator's requests/feedback:\n\n"
                f"{transcript}\n\n{marker}")
    else:
        text = f"Voice call ended: {summary}\n{marker}"
    # Already delivered since the call ended (an earlier "timed out" attempt landed)? Never repost.
    if since is not None and delivered_evidence(marker, since):
        return True, 0
    for attempt in range(1, max_attempts + 1):
        _t0 = _time.time()
        try:
            code = post(session, text)
        except (TimeoutError, OSError) as _te:
            # Ambiguous: the gateway may have delivered and only been slow to answer.
            _time.sleep(0.5)
            if delivered_evidence(marker, _t0 - 2):
                return True, attempt
            return False, attempt      # genuinely unconfirmed: the caller's retry/backoff applies
        if code == 200:
            return True, attempt
        if code == 409:
            if base_delay:
                _time.sleep(min(base_delay * (2 ** (attempt - 1)), 30))
            continue
        return False, attempt          # 401/404/502 → structural, don't spin
    return False, max_attempts


def sweep_dropped(dir, idle_secs=120):
    # A "live" JSON with no mtime movement in idle_secs is a dropped call (proxy crash /
    # network) → flip status→ended so no permanent ☎ badge (spec §7.3 stale-call guard).
    flipped = []
    for p in _Path(dir).glob("vc_*.json"):
        try:
            if _time.time() - _os.path.getmtime(p) < idle_secs:
                continue
            d = _json.loads(p.read_text())
            if d.get("status") == "live":
                d["status"] = "ended"
                if not d.get("summary"):
                    d["summary"] = "Call dropped (no activity)."
                _atomic_write(p, d)
                flipped.append(d.get("call_id"))
        except Exception:
            continue
    return flipped
