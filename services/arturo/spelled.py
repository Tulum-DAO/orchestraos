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


def apply(text, found):
    """`text` with every heard word in `found` replaced, as a whole word, by its spelling."""
    if not text or not found:
        return text
    for heard, spelled in found.items():
        text = re.sub(rf"(?<![\w-]){re.escape(heard)}(?![\w-])", spelled, text, flags=re.IGNORECASE)
    return text


def apply_args(args, found):
    """A tool's arguments with every string value (nested too) carrying the spelled names."""
    if not found:
        return args
    if isinstance(args, str):
        return apply(args, found)
    if isinstance(args, dict):
        return {k: apply_args(v, found) for k, v in args.items()}
    if isinstance(args, list):
        return [apply_args(v, found) for v in args]
    return args


def apply_turns(turns):
    """A call's turns with every name a user turn spelled rewritten in all turns (user and Arturo)."""
    found = {}
    for t in turns:
        if t.get("role") == "user":
            found.update(fixes(t.get("text", "")))
    if not found:
        return turns
    return [dict(t, text=apply(t.get("text", ""), found)) if isinstance(t.get("text"), str) else t for t in turns]
