"""Names the caller spells out. A voice transcript hears a name wrong ("Dana Marrow") and the caller then spells it
("M O R R O W"): the spelling wins wherever Arturo writes the name down (call native-0471b8d5e301, 2026-12-08).

fixes(text) finds each run of three or more single letters that follows a word close to it in sound, and maps the heard
word to the spelled one; apply(text, fixes) rewrites the heard word as a whole word. A run with no near word before it
(an acronym, a code read out) changes nothing.
"""
import difflib
import re

_TOKEN_RE = re.compile(r"[^\W\d_]+", re.UNICODE)
MIN_LETTERS = 3
MIN_RATIO = 0.5          # "marrow" vs "morrow" is 0.83; "meeting" vs "morrow" is 0.15


def fixes(text):
    """{heard word: spelled word} for every name in `text` the caller spelled right after saying it."""
    toks = [(m.group(0), m.start()) for m in _TOKEN_RE.finditer(text or "")]
    out, i = {}, 0
    while i < len(toks):
        j = i
        while j < len(toks) and len(toks[j][0]) == 1:
            j += 1
        if j - i >= MIN_LETTERS and i > 0 and len(toks[i - 1][0]) > 1:
            heard = toks[i - 1][0]
            spelled = "".join(t for t, _ in toks[i:j]).lower().capitalize()
            if heard.lower() != spelled.lower() and \
                    difflib.SequenceMatcher(None, heard.lower(), spelled.lower()).ratio() >= MIN_RATIO:
                out[heard] = spelled
        i = max(j, i + 1)
    return out


_EDGE = "\"'()[]{},.;:!?\u201c\u201d\u2018\u2019"


def apply(text, found):
    """`text` with every heard word in `found` replaced by its spelling, only where the word stands alone between
    spaces (sentence punctuation and a possessive "'s" around it are fine). A word inside a URL, a path, an email or a
    dotted name ("https://marrow.example", "/srv/marrow/x.json", "marrow@x.io") is never touched (codex review)."""
    if not text or not found:
        return text
    low = {h.lower(): s for h, s in found.items()}

    def one(m):
        chunk = m.group(0)
        core = chunk.strip(_EDGE)
        if not core:
            return chunk
        start = chunk.index(core)
        tail = ""
        for poss in ("'s", "\u2019s"):
            if core.lower().endswith(poss):
                core, tail = core[:-len(poss)], core[-len(poss):]
                break
        spelled = low.get(core.lower())
        if spelled is None:
            return chunk
        return chunk[:start] + spelled + tail + chunk[start + len(core) + len(tail):]
    return re.sub(r"\S+", one, text)


# Only words meant for people are rewritten; identifiers never are (codex review: a seat id "marrow" must not become
# "Morrow" and reach a different seat). Keys outside this set pass through untouched, nested ones included.
PROSE_KEYS = frozenset({"note", "prompt", "message", "body", "subject", "task", "query", "text", "content", "title",
                        "summary", "description", "question", "details", "reason"})


def _prose(value, found):
    if isinstance(value, str):
        return apply(value, found)
    if isinstance(value, list):
        return [_prose(v, found) for v in value]
    return value                                  # a dict under a prose key is structure, not prose


def apply_args(args, found):
    """A tool's arguments with the spelled names in their prose fields (PROSE_KEYS, top level) only."""
    if not found or not isinstance(args, dict):
        return args
    return {k: _prose(v, found) if k in PROSE_KEYS else v for k, v in args.items()}


def apply_turns(turns):
    """A call's turns with every name a user turn spelled rewritten in all turns (user and Arturo)."""
    found = {}
    for t in turns:
        if t.get("role") == "user":
            found.update(fixes(t.get("text", "")))
    if not found:
        return turns
    return [dict(t, text=apply(t.get("text", ""), found)) if isinstance(t.get("text"), str) else t for t in turns]
