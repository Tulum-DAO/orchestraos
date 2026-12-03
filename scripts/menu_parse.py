"""menu_parse.py — parse an approval row's stored `menu` column (the bridge's pane-menu capture).

Its own module, with nothing but json, so a reader that only needs the parse (approval.py pending, which
the dashboard runs on every notifications poll) does not import watch_gateway: that import loads the whole
gateway and, through it, the voice bridge and Arturo, on every call. watch_gateway re-exports it as _menu,
so both transports parse a menu row identically.
"""
import json


def parse_menu(r):
    """Parse the menu JSON col (app-watch-decision-surface §1) — the bridge's
    stored pane-menu capture, passed verbatim. None for non-menu rows."""
    m = r.get("menu")
    if isinstance(m, str) and m:
        try:
            m = json.loads(m)
        except ValueError:
            return None
    if isinstance(m, dict):
        if "options" in m and isinstance(m["options"], list):
            cleaned = []
            for i, opt in enumerate(m["options"]):
                if isinstance(opt, dict):
                    opt_c = dict(opt)
                    if "n" in opt_c:
                        opt_c["n"] = str(opt_c["n"])
                    else:
                        opt_c["n"] = str(i + 1)
                    if "input_kind" not in opt_c:
                        opt_c["input_kind"] = "direct"
                    cleaned.append(opt_c)
                elif isinstance(opt, str):
                    cleaned.append({"n": str(i + 1), "label": opt, "input_kind": "direct"})
            m["options"] = cleaned
        return m
    return None


def q_norm(s):
    """A menu question for identity: whitespace collapsed, the visible truncation ellipsis dropped. The one
    normaliser behind watch_gateway's containment checks (_menu_matches) and the bridge's fill guard."""
    return " ".join((s or "").replace("\u2026", " ").split())


def pane_question(menu):
    """The question a stored menu (or one of its parts) showed ON THE PANE, for checking the pane before an answer:
    `question_visible` when the bridge filled the full question from the agent's log (menu_bridge._fill_full_question),
    else `question`. The pane checks match by containment, so the full text would let a stale card's tap land on a
    shorter later question its words happen to contain."""
    if not isinstance(menu, dict):
        return None
    return menu.get("question_visible") or menu.get("question")
