# RED-first tests for the THREE-RUNTIME PANE-INJECT INVARIANT (Bug 1).
#
# The live bug (gemini-gm dx msg_d30b98a6/msg_4fbc8aee, the operator-ratified): inject_message sent
# text+Enter in ONE `send-keys '{text}' Enter`, then decided "landed" by whether the message text
# was VISIBLE anywhere in the pane, and on doubt RE-RAN the whole paste. Three failures:
#   - Gemini/AGY: paste doesn't submit, _landed races/fails, retry re-pastes -> DUPLICATE.
#   - Claude/Codex: Enter absorbed into paste buffer -> text strands unexecuted, yet the stranded
#     text makes the visibility check say "landed" -> false-positive, never retried.
#
# The invariant under test:
#   1. Two-phase submit: strip trailing CR/LF; send text LITERALLY (send-keys -l), no Enter; settle;
#      then a STANDALONE carriage return (send-keys C-m) fires onSubmit.
#   2. _landed verifies the COMPOSER cleared or a turn is active -- NOT that text is visible.
#      Stranded composer text reads as NOT landed.
#   3. Retry sends C-m ONLY, never a re-paste.
#
# Pane fixtures below are REAL captures (2026-09-07) of live Claude/Codex/Gemini panes on this VPS.

from services.arturo import pane_inject as pi


# ---- REAL captured composer shapes (tmux capture-pane -p, live panes) -----------------------

CLAUDE_ACTIVE = """\
* Determining... (running stop hooks... 9/11 . 9m 25s . down 36.0k tokens)

------------------------------------------------------------------------------
>
------------------------------------------------------------------------------
  up /gsd:update | Opus 4.8 (1M context) | agent-orchestra #####..... 57%
  bypass permissions on (shift+tab to cycle) . for agents
"""

CLAUDE_IDLE = """\
  Done (3 tool uses . 1m 4s)

------------------------------------------------------------------------------
>
------------------------------------------------------------------------------
  up /gsd:update | Opus 4.8 (1M context) | agent-orchestra #.........14%
  bypass permissions on (shift+tab to cycle) . for agents
"""

CODEX_IDLE = """\
+--------------------------------------------------------------------+
|                                                                    |
+--------------------------------------------------------------------+


> Ask Codex to do anything

  gpt-5.6-terra medium fast . ~/scripts/agent-orchestra/.claude/worktrees/codex-provider
"""

GEMINI_IDLE = """\
------------------------------------------------------------------------------
>
------------------------------------------------------------------------------
? for shortcuts                                                Gemini 3.7 Flash . low
"""

# The FAILURE shape (Bug 1 stranded case): the injected message sits in the composer, unexecuted.
# Modeled by placing the real message on the real prompt line of each real idle capture.
MSG = "please post the P6 gate summary to the operator and confirm the flag state"


def _strand(idle_capture, prompt_char):
    # replace the empty prompt line with one carrying the stranded message
    lines = idle_capture.splitlines()
    for i, ln in enumerate(lines):
        s = ln.strip()
        if s == prompt_char or s == f"{prompt_char} Ask Codex to do anything".strip():
            lines[i] = f"{prompt_char} {MSG}"
            break
    return "\n".join(lines) + "\n"


CLAUDE_STRANDED = _strand(CLAUDE_IDLE, ">")
CODEX_STRANDED = _strand(CODEX_IDLE, ">")
GEMINI_STRANDED = _strand(GEMINI_IDLE, ">")


# ---- 1. two-phase submit: paste is LITERAL and carries NO Enter -----------------------------

def test_paste_command_is_literal_and_has_no_enter():
    cmd = pi.paste_command("gm", "hello there", mac=False)
    assert "send-keys" in cmd
    assert " -l " in f" {cmd} "            # literal-key mode
    assert "hello there" in cmd
    # the whole point: the paste must NOT submit
    assert "Enter" not in cmd
    assert "C-m" not in cmd


def test_paste_strips_trailing_crlf_so_it_cannot_autosubmit():
    cmd = pi.paste_command("gm", "do the thing\r\n", mac=False)
    assert "do the thing" in cmd
    # trailing newline stripped -> the literal paste ends at the text, no embedded submit
    assert "\\r" not in cmd and "\r" not in cmd
    assert not cmd.rstrip("'\" ").endswith("\n")


def test_paste_escapes_single_quotes_for_shell():
    cmd = pi.paste_command("gm", "the operator's call", mac=False)
    # single quote in the body must be shell-escaped, not left to break the quoting
    assert "'\\''" in cmd


def test_mac_paste_carries_homebrew_path_prefix():
    assert pi.paste_command("gm", "x", mac=True).startswith("PATH=/opt/homebrew/bin:$PATH ")
    assert not pi.paste_command("gm", "x", mac=False).startswith("PATH=")


# ---- 2. submit is a STANDALONE carriage return that carries no text -------------------------

def test_submit_command_is_standalone_cr_with_no_text():
    cmd = pi.submit_command("gm", mac=False)
    assert cmd.rstrip().endswith("C-m")
    assert "-l" not in cmd
    assert "Enter" not in cmd            # C-m, not the Enter keyword that can be paste-absorbed


# ---- 3. _landed: turn active OR composer cleared == landed; STRANDED text == NOT landed ------

def test_active_turn_reads_as_landed():
    assert pi.is_landed(CLAUDE_ACTIVE, MSG) is True


def test_cleared_composer_reads_as_landed():
    # empty prompt, no spinner -> submitted (or idle) -> landed
    assert pi.is_landed(CLAUDE_IDLE, MSG) is True
    assert pi.is_landed(CODEX_IDLE, MSG) is True     # placeholder == empty
    assert pi.is_landed(GEMINI_IDLE, MSG) is True


def test_stranded_text_reads_as_NOT_landed_all_runtimes():
    # THE crux: the message sitting in the composer must NOT be mistaken for "landed"
    assert pi.is_landed(CLAUDE_STRANDED, MSG) is False
    assert pi.is_landed(CODEX_STRANDED, MSG) is False
    assert pi.is_landed(GEMINI_STRANDED, MSG) is False


def test_message_present_as_completed_turn_but_composer_clear_is_landed():
    # message echoed up in the transcript, composer clear below -> landed (old code false-negatived
    # nothing here, but the point is we key off the COMPOSER, not whole-pane visibility)
    pane = "> " + MSG + "\n\n  Done (1 tool use . 3s)\n\n---\n> \n---\n  model . 10%\n"
    assert pi.is_landed(pane, MSG) is True


# ---- 4. a busy Claude seat QUEUES the message: that is delivered, not unverified ----------------
# Real capture (Claude Code 2.1, 80 cols), a message submitted while the seat was 12 s into a turn: the
# message sits in the queue above the spinner, the composer shows the queued-messages hint, and the
# spinner has no minutes yet. The old classifier read this as "COULD NOT VERIFY" while the seat's
# transcript already held the message (queue-operation enqueue at the submit).

QUEUED_MSG = ("[Arturo Voice]: Second note from the owner: please group every question by theme and put "
              "the newest ones first on the review page, and keep the old order in a collapsed list below.")

CLAUDE_QUEUED = """\
❯ Use the Bash tool to run exactly this one command: python3 -c 'import time;
  time.sleep(45)' and then reply done.

  Bash(python3 -c 'import time; time.sleep(45)')
  ⎿  Running… (10s)
     (ctrl+b ctrl+b (twice) to run in background)

❯ [Arturo Voice]: Second note from the owner: please group every question by
  theme and put the newest ones first on the review page, and keep the old
  order in a collapsed list below.
  ctrl+x ctrl+s to send now

✶ Gusting… (12s · ↓ 205 tokens)

────────────────────────────────────────────────────────────────────────────────
❯ Press up to edit queued messages
────────────────────────────────────────────────────────────────────────────────
  ⬆ /gsd:update │ Haiku 4.5 │ demo ██░░░░░░░░ 25%
  ⏵⏵ bypass permissions on (shift+tab to cycle) · ← for agents
"""


def test_queued_on_a_busy_claude_seat_reads_as_queued_and_landed():
    assert pi.landed_state(CLAUDE_QUEUED, QUEUED_MSG) == "queued"
    assert pi.is_landed(CLAUDE_QUEUED, QUEUED_MSG) is True


def test_spinner_under_a_minute_is_an_active_turn():
    assert pi.turn_active("✶ Gusting… (12s · ↓ 205 tokens)") is True
    assert pi.turn_active("✽ Infusing… (3m 33s · ↓ 9.6k tokens)") is True
    assert pi.turn_active("✻ Brewed for 15s · done 10:19 AM") is False      # a finished turn is not active


def test_landed_state_names_each_case():
    assert pi.landed_state(CLAUDE_ACTIVE, MSG) == "landed"
    assert pi.landed_state(CLAUDE_IDLE, MSG) == "landed"
    assert pi.landed_state(CLAUDE_STRANDED, MSG) == "stranded"
    assert pi.landed_state("no composer here", MSG) == "unknown"


def test_our_text_still_in_the_composer_is_stranded_even_while_a_turn_runs():
    # a failed submit during a running turn must not read as delivered (codex r1)
    for spin in ("✶ Gusting… (12s · ↓ 205 tokens)", "✽ Infusing… (3m 33s · ↓ 9.6k tokens)"):
        pane = f"{spin}\n\n────\n❯ {MSG}\n────\n  model . 10%\n"
        assert pi.landed_state(pane, MSG) == "stranded"
        assert pi.is_landed(pane, MSG) is False


def test_every_spinner_form_main_knew_is_still_active_without_a_composer():
    # main read these as active (landed) even when the composer is outside the capture (codex r1)
    assert pi.turn_active("* Thinking... (9m 25s . down 36.0k tokens)") is True
    assert pi.landed_state("* Thinking... (9m 25s . down 36.0k tokens)\n", MSG) == "landed"


def test_the_prefixed_message_stranded_under_a_spinner_is_stranded():
    # the proxy always prefixes "[Arturo Voice]: "; punctuation must not hide our text in the composer (codex r2)
    for msg in ("[Arturo Voice]: check status",
                "[Arturo Voice]: Additional context from the owner: he is calling the client shortly to "
                "reschedule and does not want to arrive empty-handed, so please have the page ready."):
        first = msg[:76]                              # an 80-col composer shows only the first wrapped line
        pane = f"✶ Gusting… (12s · ↓ 205 tokens)\n\n────\n❯ {first}\n  more\n────\n  model . 10%\n"
        assert pi.landed_state(pane, msg) == "stranded", msg


def test_short_unrelated_composer_text_under_a_spinner_is_not_called_ours():
    # a stray "ok" in the composer is not our message: a running turn still reads as landed, as on main
    pane = "✽ Infusing… (3m 33s · ↓ 9.6k tokens)\n────\n❯ ok\n────\n  model . 10%\n"
    assert pi.landed_state(pane, "[Arturo Voice]: ok, send the summary to the client now") == "landed"


LONG_MSG = ("[Arturo Voice]: Second note from the owner: please group every question by theme and put the newest ones "
            "first on the review page, keep the old order in a collapsed list below, add a filter for unanswered ones, "
            "link each question to the call it came from, and send me the page link when it is deployed so I can check "
            "it on my phone tonight before the client meeting tomorrow morning. Also make the header sticky.")

LONG_STRANDED = """\
✶ Gusting… (12s · ↓ 205 tokens)

────────────────────────────────────────────────────────────────────────────────
❯ [Arturo Voice]: Second note from the owner: please group every question by
  theme and put the newest ones first on the review page, keep the old order in
  a collapsed list below, add a filter for unanswered ones, link each question
  to the call it came from, and send me the page link when it is deployed so I
  can check it on my phone tonight before the client meeting tomorrow morning.
  Also make the header sticky.
────────────────────────────────────────────────────────────────────────────────
  ⬆ /gsd:update │ Haiku 4.5 │ demo ██░░░░░░░░ 25%
  ⏵⏵ bypass permissions on (shift+tab to cycle) · ← for agents
"""


def test_a_long_message_stranded_past_the_composer_window_is_stranded():
    # the prompt line is above the 8-line window; the whole composer block is read (final gate)
    assert pi.landed_state(LONG_STRANDED, LONG_MSG) == "stranded"
    assert pi.is_landed(LONG_STRANDED, LONG_MSG) is False


def test_an_empty_composer_placeholder_is_landed_even_when_the_message_says_it():
    # "Send a message to ..." contains the placeholder; an empty composer is still empty (final gate)
    msg = "[Arturo Voice]: Send a message to the client about the invoice"
    for spin in ("", "✶ Gusting… (12s · ↓ 205 tokens)\n"):
        assert pi.landed_state(f"{spin}────\n› Send a message\n────\n", msg) == "landed"
    assert pi.landed_state(CODEX_IDLE, "[Arturo Voice]: Ask Codex to do anything about the build") == "landed"


def test_our_words_quoted_in_the_transcript_between_dashes_are_not_the_composer():
    # a borderless composer (Codex): two dashed lines above the prompt are transcript, not the input (final gate r2)
    msg = "[Arturo Voice]: please rerun the billing tests and report back"
    pane = ("• Ran cat note.txt\n  └ received:\n    ----------------------------------------\n"
            f"    {msg}\n    ----------------------------------------\n\n"
            "• Working (12s • esc to interrupt)\n\n>\n\n  gpt-5.6-terra medium fast . ~/repo\n")
    assert pi.landed_state(pane, msg) == "landed"
