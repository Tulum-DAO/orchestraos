"""menu_bridge_core — schema-independent, PURE core of the decision-menu bridge.

Turns a detector `parse_pending_menu` capture into a stored menu payload that
the watch / iOS surfaces consume, plus the pure gating and reconciliation
helpers around it.

STRICT PURITY: no tmux, no subprocess, no sqlite, no ApprovalStore, no notify,
no cron, no network. Every function here is side-effect-free. The live
ApprovalStore wiring is a separate later step handled by the parent operator.
"""

import hashlib
import re

# pending_menu PRESENCE is the authoritative signal — the detector only emits it
# when real native-menu chrome is on screen. The coarse `state` label is NOT
# reliable: a real parked AskUserQuestion reports state='working' (hook-confirmed
# "Active turn (AskUserQuestion)") — verified LIVE on a real agent, 2026-08-12.
# It is NOT 'idle' (first guess) and NOT 'waiting_permission' (synthetic-pane
# guess; that only appears when there's no hook event). So we gate on menu
# presence + debounce and do NOT filter on state, except to exclude states where
# a live composer means the human is mid-typing (belt-and-suspenders; the detector
# won't emit a menu there anyway).
_NON_BRIDGE_STATES = frozenset({"stranded_input"})


def menu_identity(question: str, context: str = "") -> str:
    """The text a menu's identity is keyed on: its question plus, when the detector captured
    one, its CONTEXT (what the prompt is about: a permission prompt's command, a menu's
    preamble). Without the context, two "Do you want to proceed?" prompts for different
    commands share one identity, so a stale tap meant for one could answer the other. With
    no context the identity is exactly the old question-only one.

    ALL whitespace is removed from the context before it keys anything: the TUI re-wraps a long
    command when the pane width changes (a phone or a Mac attaching), breaking paths and URLs
    mid-token, and the same prompt must keep the same identity."""
    context = re.sub(r"\s+", "", context or "")
    return question if not context else question + "\n\u00a7context\u00a7\n" + context


def menu_op_key(source_session: str, question: str, context: str = "") -> str:
    """Deterministic dedup key for a menu: session + question + context (menu_identity)."""
    digest = hashlib.sha256(
        (source_session + "|" + menu_identity(question, context)).encode()
    ).hexdigest()[:16]
    return f"menu:{source_session}:{digest}"


def build_menu_payload(capture: dict, source_session: str) -> dict:
    """Build a NEW stored menu payload from a detector capture.

    Does not mutate `capture`. Options carry {n, label, detail?(only when
    truthy)}. input_kind is NOT stamped here: it is the single responsibility
    of watch_gateway.stamp_input_kinds (the one classifier), delegated to in the
    bridge layer (menu_bridge.bridge_one) where that live import lives. Keeping
    this pure core free of that import preserves its strict no-import purity.
    """
    options = []
    for o in capture["options"]:
        opt = {"n": o["n"], "label": o["label"]}
        if o.get("detail"):
            opt["detail"] = o["detail"]
        # Multi-select checkbox state : carry per-option
        # `checked` so the surface renders the toggle set. Additive — absent on
        # single-select/permission captures, so those payloads are unchanged.
        if o.get("checked") is not None:
            opt["checked"] = o["checked"]
        options.append(opt)

    payload = {
        "question": capture["question"],
        "options": options,
        "selected_n": capture.get("selected_n"),
        "source_session": source_session,
        "captured_at": capture.get("captured_at"),
    }
    # Answer-in-terminal (every codex menu): the card shows the question and its options but no device may
    # answer it. The surfaces read menu.answer_in_terminal (+ its reason, stamped by the bridge layer) and
    # draw no answer buttons. Additive: absent on every other menu, so those payloads are unchanged.
    if capture.get("answer_in_terminal") is True:
        payload["answer_in_terminal"] = True
        if capture.get("menu_family"):
            payload["menu_family"] = capture["menu_family"]
    elif capture.get("codex_screen"):
        # A codex screen with a proven key contract (codex_menu_contract): its card takes an answer, which the
        # gateway checks against the live screen. Its options carry a `detail` saying what each one does.
        payload["menu_family"] = "codex"
        payload["codex_screen"] = capture["codex_screen"]
    # Menu-level multi-select structure : a checkbox/multi-tab
    # AskUserQuestion carries these so the app knows to render toggles + Submit
    # (and the gateway knows the submit-tab nav). All additive — a single-select
    # or permission menu has none of them, so its stored payload is untouched.
    #
    # multipart/part_count/part_index/walk_complete/parts are REQUIRED by the
    # client to render the multi-part pager (P1 field regression 2026-08-16: they
    # were dropped here, so a bridged multi-part card had no parts[] and the
    # client fail-safed to the raw view = the old broken thing).
    # perm_shaped (perm-card lane, a prior decision Q1): a permission-shaped AUQ
    # ("Do you want to proceed?" + enter_select) carries this hint so the card
    # renders Approve-styled verbs (relabel the affirmative to "Approve", keep the
    # raw option labels as secondary). Additive — absent on ordinary menus.
    # question_partial: the detector saw only part of a long question (menu_bridge fills
    # the full one from the agent's log when it can). Absent on a whole question.
    for k in ("checkbox", "has_submit", "tabs", "submit_tab_index",
              "multipart", "part_count", "part_index", "walk_complete", "parts",
              "perm_shaped", "question_partial"):
        if capture.get(k) is not None:
            payload[k] = capture[k]
    return payload


def needs_hydration(capture) -> bool:
    """True when a passive capture is a multi-part menu that is NOT yet fully
    walked (part_count>1 / multipart AND walk_complete false). Such a capture
    holds only part-1; the bridge must run the active capture walk to hydrate the
    full parts[] before storing, else the client can't render the pager. Pure
    predicate — the actual walk (which presses keys on the live pane) is the
    bridge layer's job (menu_bridge.bridge_one), gated by this."""
    if not isinstance(capture, dict):
        return False
    is_multi = bool(capture.get("multipart")) or (capture.get("part_count") or 1) > 1
    return is_multi and not capture.get("walk_complete", False)


def should_bridge(
    state: str,
    pending_menu,
    first_seen_ts,
    now,
    debounce_s: float = 5.0,
) -> bool:
    """Gate: bridge whenever a native menu is present and has settled.

    True when a pending_menu is present (the authoritative signal — the detector
    only emits it on real menu chrome), the state is not an explicit non-bridge
    state (a live composer mid-type), and the debounce window has elapsed. The
    coarse `state` label is otherwise ignored on purpose: a real parked
    AskUserQuestion reports state='working', not 'idle'/'waiting_permission'.
    """
    if pending_menu is None:
        return False
    # PERMISSION-FILTER (spec: permission-filter-durable-bridge-spec.md,
    # incident <card-id>): a capture the D1 classifier stamped
    # kind='permission' is NEVER durably bridged — its sole surface is the D3
    # read-time pseudo-row (perm: id, /agent-key live-pane transport), which is
    # structurally immune to stale answers. Strictly KIND-keyed: a perm_shaped
    # AUQ is kind='options' and keeps bridging .
    if isinstance(pending_menu, dict) and pending_menu.get("kind") == "permission":
        return False
    # A codex menu (the detector stamps menu_family='codex' + answer_in_terminal) DOES bridge: every
    # in-agent menu is a card. Its card carries answer_in_terminal (build_menu_payload), so the surfaces
    # draw no answer buttons, and every gateway answer path still refuses keys for it (fail-closed for
    # keys until a codex screen has a real fixture and a proven answer contract).
    if state in _NON_BRIDGE_STATES:
        return False
    return (now - first_seen_ts) >= debounce_s


def orphans(previously_bridged: set, currently_present: set) -> set:
    """op_keys bridged last cycle but absent this cycle (to mark resolved)."""
    return previously_bridged - currently_present
