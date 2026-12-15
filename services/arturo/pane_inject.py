# pane_inject.py — pure helpers for the THREE-RUNTIME pane-inject invariant (Bug 1).
#
# Kept pure (no I/O) so the two-phase submit + landed-classification logic is unit-testable against
# real captured pane shapes. The live handler (arturo-proxy.py inject_message / spawn task-inject)
# composes these into: paste(literal) -> settle -> submit(C-m); verify landed; on unverified send
# ANOTHER C-m only (never a re-paste). See test_pane_inject.py / test_inject_invariant.py.
#
# Why two-phase (gemini-gm dx msg_d30b98a6/msg_4fbc8aee, the operator-ratified): a single
# `send-keys '{text}' Enter` submits inconsistently across runtimes — on Gemini/AGY the paste never
# fires onSubmit (bracketed-paste/autocomplete) and on Claude/Codex the trailing Enter is absorbed
# into the paste buffer, stranding the text. Sending the literal text FIRST, letting the composer
# settle, then a STANDALONE carriage return, fires onSubmit reliably on all three.

import re

MAC_PREFIX = "PATH=/opt/homebrew/bin:$PATH "

# Time to let the composer settle after the literal paste before the carriage return: covers
# bracketed-paste flush and autocomplete popups that would otherwise eat the C-m.
SUBMIT_SETTLE_S = 0.35

# How far up from the bottom the composer input can be — enough to clear border + status lines
# without reaching into the transcript above.
_COMPOSER_TAIL_LINES = 8

# Prompt markers that begin the composer input line across the three runtimes.
_PROMPT_MARKERS = ("❯", "›", ">", "|")

# Placeholder input == an EMPTY composer (nothing typed yet).
_PLACEHOLDERS = ("ask codex to do anything", "type your message", "send a message")

# An active turn/spinner: Claude's elapsed+token status line, or an explicit interrupt hint on any
# runtime. Presence of either means the submit fired (a turn is running) => landed.
_ACTIVE_SUBSTR = ("to interrupt", "to cancel", "esc to stop", "ctrl+c to interrupt")
# Claude's spinner reads "(12s · ↓ 205 tokens)" under a minute and "(3m 33s · ↓ 9.6k tokens)" after; newer
# builds print no interrupt hint, so the seconds-only form must count too. A finished turn ("Brewed for 15s")
# carries no token count and stays inactive.
_ACTIVE_RE = re.compile(r"\d+\s*m\s*\d+\s*s.*tokens|\(\s*\d+\s*s\s*[·.].*tokens", re.IGNORECASE)

# The composer hint Claude Code shows while submitted messages wait for the running turn: the submit fired
# and the message is in the seat's queue (it reads it at its next step), so it is delivered, not stranded.
_QUEUED_HINTS = ("press up to edit queued messages",)


def _shell_squote(text):
    """Escape a body for embedding inside single quotes in a POSIX shell command."""
    return text.replace("'", "'\\''")


def strip_trailing_submit(text):
    """Drop trailing CR/LF so the literal paste ends at the text and cannot self-submit."""
    return (text or "").rstrip("\r\n")


def paste_command(session, text, mac=False):
    """Phase 1: send the message as LITERAL keystrokes (send-keys -l), NO Enter/C-m.
    `--` guards a body that starts with '-'."""
    body = _shell_squote(strip_trailing_submit(text))
    prefix = MAC_PREFIX if mac else ""
    return f"{prefix}tmux send-keys -t {session} -l -- '{body}'"


def submit_command(session, mac=False):
    """Phase 2 (and the ONLY thing a retry ever sends): a standalone carriage return that fires
    onSubmit. C-m, not the 'Enter' keyword — 'Enter' can be swallowed by a bracketed paste."""
    prefix = MAC_PREFIX if mac else ""
    return f"{prefix}tmux send-keys -t {session} C-m"


def _norm(s):
    return re.sub(r"\s+", " ", (s or "")).strip().lower()


def turn_active(pane_text):
    """True if a turn/spinner is running (=> the submit fired)."""
    low = (pane_text or "").lower()
    if any(m in low for m in _ACTIVE_SUBSTR):
        return True
    return bool(_ACTIVE_RE.search(pane_text or ""))


def composer_input(pane_text):
    """Return the current composer input text (what's typed after the prompt marker), or None if a
    composer prompt line can't be located in the bottom region. Scans upward from the bottom."""
    lines = [ln for ln in (pane_text or "").splitlines()]
    tail = lines[-_COMPOSER_TAIL_LINES:] if len(lines) > _COMPOSER_TAIL_LINES else lines
    for ln in reversed(tail):
        stripped = ln.strip()
        if not stripped:
            continue
        for mk in _PROMPT_MARKERS:
            if stripped.startswith(mk):
                rest = stripped[len(mk):].strip()
                # a pure border line ("|---|" / "----") isn't a prompt
                if rest and set(rest) <= set("-─|│ "):
                    continue
                return rest
    return None


def _is_rule(line):
    """A composer border: a long run of box-drawing or dash characters (Claude and Gemini draw one above and
    below the input)."""
    st = line.strip()
    return len(st) >= 10 and set(st) <= set("─━═-+") and (st.count("─") + st.count("-") + st.count("━")) >= 10


def composer_block(pane_text):
    """The whole text between the last two border lines, prompt marker dropped, or None if there are not two.
    A long message wraps past composer_input's bottom window; this still sees it."""
    lines = (pane_text or "").splitlines()
    rules = [i for i, ln in enumerate(lines) if _is_rule(ln)]
    if len(rules) < 2:
        return None
    if composer_input("\n".join(lines[rules[-1] + 1:])) is not None:
        return None                       # the prompt sits below the last border: that pair is transcript
    body = " ".join(ln.strip() for ln in lines[rules[-2] + 1:rules[-1]]).strip()
    for mk in _PROMPT_MARKERS:
        if body.startswith(mk):
            return body[len(mk):].strip()
    return body


def _alnum(text):
    """Lowercase letters, digits and single spaces only: how both the message and the composer are compared."""
    s = re.sub(r"[^a-z0-9 ]", "", re.sub(r"\s+", " ", (text or "").lower()))
    return re.sub(r"\s+", " ", s).strip()


def _snippet(message):
    """A distinctive normalized run of the message, matching how the handler probes."""
    s = _alnum(message)
    return s[:60] if len(s) <= 60 else s[10:70]


# A composer line this long that is part of our message is our message (an 80-col composer shows only the first
# wrapped line); shorter text could be a coincidence like "ok", which must not outrank a running turn.
_OURS_MIN_CHARS = 12


def _ours_in_composer(composer_text, message):
    cn = _alnum(composer_text)
    if not cn:
        return False
    return _snippet(message) in cn or (len(cn) >= _OURS_MIN_CHARS and cn in _alnum(message))


def landed_state(pane_text, message):
    """Where did the injected message go? Keyed off the composer state, never whole-pane visibility (the
    old false-positive):
      "queued"   - a busy seat took it into its queue (composer shows the queued hint); delivered.
      "landed"   - a turn is running, or the composer is cleared; submitted.
      "stranded" - the message still sits in the composer; NOT submitted.
      "unknown"  - no composer found, or unexpected composer text (caller retries a harmless C-m)."""
    ci = composer_input(pane_text)
    ci_norm = _norm(ci) if ci is not None else None
    if ci_norm in _QUEUED_HINTS:
        return "queued"
    if ci_norm in _PLACEHOLDERS:
        return "landed"                   # an empty composer, even when the message quotes the placeholder
    if any(t and _ours_in_composer(t, message) for t in (ci, composer_block(pane_text))):
        return "stranded"                 # still in the composer -> NOT landed, even while a turn runs
    if turn_active(pane_text):
        return "landed"
    if ci_norm is None:
        return "unknown"
    if not ci_norm or ci_norm in _PLACEHOLDERS:
        return "landed"                   # composer cleared -> submitted (or idle)
    return "unknown"                      # some other unexpected composer text -> unverified


def is_landed(pane_text, message):
    """Did the injected message actually SUBMIT? Landed or queued => True; stranded or unknown => False."""
    return landed_state(pane_text, message) in ("landed", "queued")
