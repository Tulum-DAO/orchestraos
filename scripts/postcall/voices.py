"""Which voice is Shaw (SPEC_which-voice-recovery.md).

Shaw is a speaker in every recording, so the question is always WHICH label is his, never whether he
is there. A label is only ruled out as Shaw when that speaker introduces themself by name in their own
turn. A Pocket name alone is not proof: Pocket can put a real attendee's name, or the name of someone
only talked ABOUT, on Shaw's voice. Everything else is asked: one menu question per call, with the
voices shown neutrally, batched into one questionnaire per sweep."""
import json
import re

from . import extract

QUOTE_MAX = 140
MAX_SHOWN = 6
# The label decides the input kind on the questionnaire surface (watch_gateway._classify_input_kind):
# it must start with "Other" for the option to open a text box.
WRITE_IN = "Other: more than one voice, or a correction"


def _letters(s):
    return re.sub(r"[^a-z]", "", extract.norm_name(s))


def _distance(a, b):
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


def near_shaw(name):
    """True when `name` is one of Shaw's configured names, or within edit distance 2 of one of them or
    of its first word (Sean, Shawn, Shaun, Shon): a recorder's mishearing of him."""
    words = extract.norm_name(name).split()
    for n in extract._shaw_names():
        parts = n.split()
        targets = {_letters(n)} | ({_letters(parts[0])} if parts else set())
        for cand in {_letters(name)} | ({_letters(words[0])} if words else set()):
            if cand and any(t and _distance(cand, t) <= 2 for t in targets):
                return True
    return False


def _intro_pattern(name):
    words = extract.norm_name(name).split()
    forms = [re.escape(" ".join(words))] + ([re.escape(words[0])] if len(words) > 1 else [])
    alt = "|".join(forms)
    return re.compile(rf"\b(?:this is|i am|i'm|im|my name is|it's|its)\s+(?:{alt})\b|\b(?:{alt})\s+here\b")


def self_introduced(label, call_turns, transcript):
    """True when `label` names a person and, in one of that label's OWN turns, the speaker introduces
    themself by that name. Being addressed by name never counts (who answers next proves nothing)."""
    from . import participants
    if not participants._pocket_named(label):
        return False
    pat = _intro_pattern(label)
    for lab, start, end in call_turns:
        if lab == label and pat.search(extract.norm_name(transcript[start:end]).replace("’", "'")):
            return True
    return False


def bound_elimination(label, call_turns, transcript):
    """Shaw by elimination: `label` is the only label not bound to another person, and every other label
    is a named person, not Shaw or a near-name of him, who introduces themself in their own turn."""
    from . import participants
    if not extract._shaw_names() or not label:
        return False
    labels = list(dict.fromkeys(lab for lab, _, _ in call_turns))
    if label not in labels or participants._pocket_named(label):
        return False
    others = [lab for lab in labels if lab != label]

    def other_person(lab):
        return (participants._pocket_named(lab) and not near_shaw(lab)
                and self_introduced(lab, call_turns, transcript))

    return bool(others) and all(other_person(lab) for lab in others)


# --- the question ---------------------------------------------------------------------------------

def _cut(text, n=QUOTE_MAX):
    text = " ".join(text.split())
    if len(text) <= n:
        return text
    return text[:n].rsplit(" ", 1)[0].rstrip(",;:") + "…"


def _turn_text(transcript, start, end):
    return " ".join(transcript[start:end].split())


def voice_profile(transcript):
    """[(label, share 0..1, [quotes])] ordered by share of words (characters of the label's turns)."""
    call_turns = extract.turns(transcript)
    chars, bodies = {}, {}
    for lab, start, end in call_turns:
        body = _turn_text(transcript, start, end)
        chars[lab] = chars.get(lab, 0) + len(body)
        bodies.setdefault(lab, []).append(body)
    total = sum(chars.values()) or 1
    out = []
    for lab in sorted(chars, key=lambda l: (-chars[l], l)):
        distinct = list(dict.fromkeys(b for b in bodies[lab] if b))
        quotes = [_cut(b) for b in sorted(distinct, key=len, reverse=True)[:2]]
        out.append((lab, chars[lab] / total, quotes))
    return out


def display(label, generic_index):
    """How a voice is shown: generic labels as Voice A, B, ...; a Pocket name as a guess, neutrally, never
    as the likely one (Shaw 2026-12-13: a name is true only when he filled the labels in himself)."""
    from . import participants
    if participants._pocket_named(label):
        return f'Pocket guessed "{label.strip()}"'
    return f"Voice {chr(ord('A') + generic_index)}"


def question(call, candidates, when_label):
    """One menu question for a call: (question dict, options {n: {label, display}}, all labels)."""
    from . import participants
    profile = voice_profile(call.transcript)
    shown = profile if len(profile) <= MAX_SHOWN else profile[:MAX_SHOWN - 1]
    options, menu, g = {}, [], 0
    for n, (lab, share, quotes) in enumerate(shown, 1):
        shown_as = display(lab, g)
        if not participants._pocket_named(lab):
            g += 1
        detail = " / ".join(f'"{q}"' for q in quotes) + f" · {round(share * 100)}% of words"
        options[str(n)] = {"label": lab, "display": shown_as}
        menu.append({"n": str(n), "label": f"{n}. {shown_as}", "detail": detail, "input_kind": "direct"})
    rest = len(profile) - len(shown)
    menu.append({"n": str(len(shown) + 1), "label": WRITE_IN, "input_kind": "free_text",
                 **({"detail": f"{rest} more voice(s) not shown: name them here"} if rest else {})})
    items = f"{candidates} possible item" + ("" if candidates == 1 else "s")
    q = {"prompt": f"{call.title}, {when_label} · {items}", "kind": "menu", "required": True,
         "menu": {"options": menu}}
    return q, options, [lab for lab, _, _ in profile]


def batch_payload(rows, *, decide_by):
    """The one questionnaire for every voice question still due: title, summary, questions in order."""
    total = sum(r["candidates"] or 0 for r in rows)
    if len(rows) == 1:
        title = f"Which voice is you? {rows[0]['title']}"
    else:
        title = f"{len(rows)} calls need you to pick your voice"
    summary = (f"Decide by: {decide_by} · If no answer: nothing from "
               f"{'this call' if len(rows) == 1 else 'these calls'} reaches your list · Cost of waiting: "
               f"{total} possible item{'' if total == 1 else 's'} stay untracked\n\n"
               "The recorder could not tell which voice is you. Pick yours on each call; the quotes are what "
               "that voice said. If you are more than one voice, write the numbers (\"1 and 3\").")
    from . import sources
    links = [f"{n}. {r['title']}: {sources.recording_url(r['call_id'])}"
             for n, r in enumerate(rows, 1) if sources.recording_url(r["call_id"])]
    if links:
        summary += "\n\nOpen each recording in Pocket:\n" + "\n".join(links)
    return {"title": title, "summary": summary, "questions": [json.loads(r["question_json"]) for r in rows]}


# Shaw's answers that are not a voice (gm msg_8119f1c0). A dismissal is the WHOLE answer; "labelled it in
# Pocket" needs him as the one who did it (I / already / just ...), so "the labeled one is me: A" stays a pick.
_DISMISS = re.compile(r"^\s*(?:disregard|dismiss|ignore|never\s*mind|skip)(?:\s+(?:it|this|that|these|them|all))?"
                      r"\s*[.!]*\s*$", re.I)
_POCKET = re.compile(r"^\s*(?:diari[sz]ed|labell?ed)(?:\s+(?:now|it|them|all|these|those|done|in|on|pocket|the|"
                     r"speakers?|recordings?))*\s*[.!]*\s*$"
                     r"|\b(?:i|i'?ve|i\s+have|already|just)\b[^.]*?\b(?:diari[sz]ed|labell?ed)\b", re.I)


def answer_intent(answer_text):
    """'dismiss' for "disregard" and the like, 'pocket' for "I (already) diarized / labelled it in Pocket",
    else None (read the answer as a voice pick)."""
    text = (answer_text if isinstance(answer_text, str) else "").strip()
    if _DISMISS.match(text):
        return "dismiss"
    if _POCKET.search(text):
        return "pocket"
    return None


_SPLIT = re.compile(r"\s*(?:,|&|\+|/|\band\b)\s*", re.I)


def parse_answer(option_n, answer_text, options, all_labels):
    """Shaw's labels from one answer, or None when it does not map unambiguously.

    option_n is the chosen option number (or "1,3"); the write-in's own number means "read the text".
    The text may name shown numbers, shown names ("Voice A", "A") or any exact transcript label."""
    write_in = str(len(options) + 1)
    picked, text = [], answer_text if isinstance(answer_text, str) else ""
    parts = [p.strip() for p in str(option_n or "").split(",") if p.strip()]
    for p in parts:
        if p == write_in:
            continue
        if p not in options:
            return None
        picked.append(options[p]["label"])
    if write_in in parts or (not parts and text.strip()):
        by_label = {extract.norm_name(l): l for l in all_labels}
        whole = extract.norm_name(text.strip().rstrip("."))
        if whole in by_label:                       # an exact label first: "Reyes, Dana" is one label
            return list(dict.fromkeys(picked + [by_label[whole]]))
        tokens = [t for t in _SPLIT.split(text.strip().rstrip(".")) if t]
        if not tokens:
            return None
        by_display = {}
        for o in options.values():
            d = extract.norm_name(o["display"])
            by_display[d] = o["label"]
            if d.startswith("voice "):
                by_display[d[len("voice "):]] = o["label"]
        for t in tokens:
            t = t.strip()
            if extract.norm_name(t) not in by_label:   # "Noah" stays Noah; "No. 2" / "voice 2" lose the prefix
                t = re.sub(r"^(?:voice\b|number\b|no\.|#)\s*", "", t, flags=re.I)
            key = extract.norm_name(t)
            if t.isdigit() and t in options:
                picked.append(options[t]["label"])
            elif key in by_display:
                picked.append(by_display[key])
            elif key in by_label:
                picked.append(by_label[key])
            else:
                return None
    picked = list(dict.fromkeys(picked))
    return picked or None
