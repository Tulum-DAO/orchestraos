"""menu_structured — a menu card built from the agent's real question, not from the screen (gm msg_58acf8fd, 12-15).

A Claude Code AskUserQuestion card was the pane's scrape: a preview box glued onto every option label, the question cut
at the pane's width, option descriptions lost, previews never seen (card apr_5504545f). The agent's own tool_use input
(menu_answer_evidence.pending_ask, found by the card's proven instance) has all of it. overlay() lays that onto the
scraped payload, per question/part:

  question    the full text; the pane's text stays as question_visible (every live-pane check reads that)
  label       the agent's label, "(Recommended)" taken out of it and kept as `recommended: true`
  detail      the option's description
  preview     the option's preview (shown folded on phone and watch)
  tab_label   the question's header
  notes       true on an option with a preview of a single-question menu: a pick on it may carry a one-line note

What never changes: each option's `n` (the digit the replay presses), the CLI's own rows after the agent's options
("Type something.", "Chat about this"), input_kind, select, op_key (computed from the capture before this runs). The
pane's label is kept as `screen_label`.

Fail-safe: the overlay applies to a part only when the screen's first options ARE the agent's options, in order (each
screen label the head of the agent's label, digits 1..k); otherwise that part keeps the scrape. A question whose pane
text is not inside the full text keeps the pane text (the answer path checks containment, watch_gateway._menu_matches).
"""
import re

_RECOMMENDED = re.compile(r"\s*\(recommended\)\s*$", re.I)


def _norm(text):
    t = re.sub(r"[☐☑☒✔✓]", "", str(text or ""))
    t = _RECOMMENDED.sub("", t.replace("…", ""))
    return re.sub(r"\s+", " ", t).strip().lower()


def _q_norm(text):
    """The gateway's own normaliser (menu_parse.q_norm, behind _menu_matches and the bridge's fill guard): a full
    question replaces the pane's text only when the answer path will still find the pane's text inside it."""
    from menu_parse import q_norm
    return q_norm(str(text or ""))


def _options(screen, asked):
    """The screen options with the agent's words laid on, or None when they are not the same options."""
    if not isinstance(screen, list) or not isinstance(asked, list) or not asked or len(asked) > len(screen):
        return None
    for j, (so, qo) in enumerate(zip(screen, asked)):
        if not isinstance(so, dict) or not isinstance(qo, dict) or str(so.get("n")) != str(j + 1):
            return None
        shown, own = _norm(so.get("label")), _norm(qo.get("label"))
        if not shown or not own or not (own == shown or own.startswith(shown)):
            return None
    out = []
    for j, so in enumerate(screen):
        o = dict(so)
        if j < len(asked):
            qo = asked[j]
            label = str(qo.get("label") or "").strip()
            detail = str(so.get("detail") or "").strip()
            recommended = bool(_RECOMMENDED.search(label)) or detail.lower().startswith("(recommended)")
            o["screen_label"] = so.get("label")
            o["label"] = _RECOMMENDED.sub("", label).strip() or label
            desc = qo.get("description")
            if isinstance(desc, str) and desc.strip():
                o["detail"] = desc.strip()
            elif recommended and _RECOMMENDED.fullmatch(detail or "x"):
                o.pop("detail", None)        # the scrape's "(Recommended)" line is the flag now
            preview = qo.get("preview")
            if isinstance(preview, str) and preview.strip():
                o["preview"] = preview
            if recommended:
                o["recommended"] = True
        out.append(o)
    return out


def _question(holder, full):
    """Put the full question on `holder` when its pane text sits inside it; keep the pane text as question_visible."""
    if not isinstance(full, str) or not full.strip():
        return
    shown = holder.get("question")
    if not _q_norm(shown) or _q_norm(shown) not in _q_norm(full):
        return
    if shown != full:
        holder.setdefault("question_visible", shown)
        holder["question"] = full
        holder.pop("question_partial", None)


def overlay(payload, questions):
    """Lay the AskUserQuestion's `questions` onto a menu `payload` in place. True when any part took it."""
    if not isinstance(payload, dict) or not isinstance(questions, list) or not questions:
        return False
    took = False
    parts = payload.get("parts") if isinstance(payload.get("parts"), list) else []
    for i, part in enumerate(parts):
        if not isinstance(part, dict) or i >= len(questions) or not isinstance(questions[i], dict):
            continue
        q = questions[i]
        opts = _options(part.get("options"), q.get("options"))
        if opts is None:
            continue
        part["options"] = opts
        _question(part, q.get("question"))
        if isinstance(q.get("header"), str) and q["header"].strip():
            part["tab_label"] = q["header"].strip()
        took = True
    # The card's own question/options mirror the part on screen (part_index; a single question is part 0).
    idx = payload.get("part_index") or 0
    if isinstance(idx, int) and 0 <= idx < len(questions) and isinstance(questions[idx], dict):
        q = questions[idx]
        opts = _options(payload.get("options"), q.get("options"))
        if opts is not None:
            payload["options"] = opts
            _question(payload, q.get("question"))
            took = True
    if took:
        payload["structured"] = True     # the card's words came from the agent's question, not the scrape
        # Claude Code offers a notes field only on an option that carries a preview (measured on a single-choice
        # question), and a card answers it only on a single-question menu (a multi-part menu is answered as a batch,
        # which types no notes; a multi-select one is not proven): such an option is
        # stamped notes:true, and a pick on it may carry one line of note (watch_gateway.menu_resume_note).
        if len(questions) == 1 and len(parts) <= 1 and not questions[0].get("multiSelect"):
            for holder in [payload] + parts:
                for o in (holder.get("options") or []) if isinstance(holder, dict) else []:
                    if isinstance(o, dict) and o.get("preview"):
                        o["notes"] = True
    return took


def overlay_from_log(session, menu):
    """overlay() with the questions read from the seat's own log: by the card's proven instance, else (a multi-part
    card made from a walk has none) the waiting ask whose questions are the card's parts. Any error: False."""
    try:
        import card_provenance
        import menu_answer_evidence as E
        sid = card_provenance.source_identity(session).get("provider_session_id")
        qs = E.pending_ask(sid, menu.get("instance")) if menu.get("instance") else None
        if not qs and isinstance(menu.get("parts"), list) and len(menu["parts"]) > 1:
            qs = E.pending_ask_for_parts(sid, [p.get("question_visible") or p.get("question")
                                              for p in menu["parts"] if isinstance(p, dict)])
        return overlay(menu, qs) if qs else False
    except Exception:  # noqa: BLE001 -- optional: the walk's words stay
        return False
