"""codex_menu_contract: which Codex menus a person may answer from a device, and the keys that answer them.

PURE: no tmux, no I/O. Every Codex menu is a card (menu_bridge). A card is answerable from a device only when its
screen is one of SCREENS below, which is the case only when:
  - the screen has a real capture (scripts/fixtures/codex/<fixture>_0.153.4.pane.*),
  - its key contract was measured on the real CLI (codex-cli 0.153.4, a lab pane, 2026-12-09):
      * a digit for an option OTHER than the highlighted one selects it AND confirms it at once;
      * a digit for the highlighted option does nothing;
      * Enter confirms the highlighted option;
  - and the option is in that screen's `answerable` set.
Every other Codex menu, and every other option, stays answer-in-the-terminal (fail closed). Callers check by effect
after the keys: the question must leave the pane.

A screen matches on its question's opening words AND its exact option labels, in order: a changed CLI that renames
or reorders an option no longer matches, so it falls back to the terminal instead of taking a stale key.
"""

SCREENS = {
    # Startup "Hooks need review" (fixtures/codex/hooks_review_0.153.4). Option 1 opens a review screen whose
    # contract was never measured, so it is terminal-only.
    "hooks_review": {
        "question_starts": "Hooks need review",
        "labels": ("Review hooks", "Trust all and continue", "Continue without trusting (hooks won't run)"),
        "answerable": ("2", "3"),
        "details": {"1": "Only in the terminal: it opens a review screen.",
                    "2": "Lets this agent's hooks run outside the sandbox.",
                    "3": "Starts without running the new or changed hooks."},
    },
    # First start in an untrusted directory (fixtures/codex/trust_prompt_0.153.4).
    "dir_trust": {
        "question_starts": "Do you trust the contents of this directory?",
        "labels": ("Yes, continue", "No, quit"),
        "answerable": ("1", "2"),
        "details": {"1": "Trusts the folder: its project config and hooks load.",
                    "2": "Closes this agent's Codex session (it stops, nothing is saved)."},
    },
    # The startup update prompt is NEVER answerable from a device: its option 1 runs `npm install -g`.
}


def _labels(menu):
    return tuple(str(o.get("label") or "") for o in (menu.get("options") or []) if isinstance(o, dict))


def screen_of(menu):
    """The SCREENS id this Codex menu is, else None. Only single-part Codex menus are considered."""
    if not isinstance(menu, dict) or menu.get("menu_family") != "codex":
        return None
    if (menu.get("part_count") or 1) > 1:
        return None
    q = " ".join(str(menu.get("question") or "").split())
    labels = _labels(menu)
    for sid, s in SCREENS.items():
        if q.startswith(s["question_starts"]) and labels == s["labels"]:
            return sid
    return None


def annotate(menu):
    """Stamp a detector capture of a Codex menu in place, and return it. A known screen gets `codex_screen` and a
    per-option `detail` (what the option does, or that it is terminal-only); any other Codex menu gets
    answer_in_terminal. Called by the detector for every Codex menu."""
    sid = screen_of(menu)
    if sid is None:
        menu["answer_in_terminal"] = True
        return menu
    menu["codex_screen"] = sid
    menu.pop("answer_in_terminal", None)
    details = SCREENS[sid]["details"]
    for o in menu.get("options") or []:
        if isinstance(o, dict) and str(o.get("n")) in details:
            o["detail"] = details[str(o.get("n"))]
    return menu


def answerable(menu, n) -> bool:
    """Whether option `n` of this Codex menu may be answered from a device."""
    sid = screen_of(menu)
    return sid is not None and str(n) in SCREENS[sid]["answerable"]


def keys_for(live_menu, n, card_menu=None):
    """The tmux keys that answer option `n` on the menu the pane shows NOW, or None (send nothing).

    None unless: the live menu is a known screen, `n` is answerable on it, its highlighted option is readable, and
    (given the card's own capture) the live screen is the same screen with the same question as the card."""
    sid = screen_of(live_menu)
    if sid is None or str(n) not in SCREENS[sid]["answerable"]:
        return None
    if card_menu is not None:
        if screen_of(card_menu) != sid:
            return None
        norm = lambda m: " ".join(str(m.get("question") or "").replace("…", " ").split())  # noqa: E731
        if norm(card_menu) != norm(live_menu):
            return None
    sel = str(live_menu.get("selected_n") or "")
    if sel not in {str(o.get("n")) for o in live_menu.get("options") or [] if isinstance(o, dict)}:
        return None                       # the highlight is unreadable: a digit could be a no-op or a confirm
    return ["Enter"] if str(n) == sel else [str(n)]
