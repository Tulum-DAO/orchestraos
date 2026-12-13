"""CLAIM GATE (gm msg_0aec5c71, design msg_b4cb2363): Arturo must not SAY he started / sent / saved / did something
unless a tool call actually did it.

In native mode GPT-Live speaks directly, so a prompt rule alone cannot make that true. MEASURED on test drive 3
(trace poc-conv-67ddc51ef988, 2026-10-15): on all 11 utterances the output TRANSCRIPT arrived before the audio
(typically ~0.2 s ahead). So the server holds Arturo's audio HOLD_S behind his words; when the words of the current
utterance make a past/progress claim of an action and no side-effecting tool succeeded this turn, the rest of that
utterance's audio is dropped (never reaches the phone) and one correction line is owed.

Passes (by design): capability ("I can start one, what should it do?"), future/read-back ("I'll start a seat called
research-bot to ..."; the spawn read-back rule REQUIRES that), questions, and any claim backed by a receipt.
"""
import collections
import re

HOLD_S = float(__import__("os").environ.get("ARTURO_NATIVE_CLAIM_HOLD_S", "0.3"))
CORRECTION = "Sorry, I haven't actually done that yet."      # Shaw 10-16: never ask permission again after a yes

_SUBJ = r"(?:i(?:'ve| have)?|i just|we(?:'ve| have)?)"
_ADV = r"(?:already\s+|now\s+|just\s+|also\s+)?"
# ACTION claims, by class: a receipt backs a claim only if a tool of THAT class succeeded this turn (review M6: "I sent
# the text" must not be backed by an unrelated spawn). "stop" has no voice tool at all (NO KILLS), so it is never backed.
_CLASSES = {
    "start": r"(?:started|spawned|created|launched|kicked off|set up|spun up|got (?:it|that|one) (?:going|started|running))",
    "message": r"(?:sent|messaged|told(?!\s+you)|asked(?!\s+you)|pinged|texted|emailed|forwarded|submitted|passed (?:it|that) on)",
    "save": r"(?:saved|noted|written (?:it |that )?down|wrote (?:it |that )?down|wrote (?:the|your|a) (?:note|reminder)|"
            r"added (?:it|that)|stored)",
    "stop": r"(?:stopped|paused|restarted|killed|cancell?ed|shut (?:it |that )?down)",
    "fix": r"(?:fixed|updated|deployed|scheduled|queued|done (?:it|that)|did (?:it|that)|took care of (?:it|that)|"
           r"went ahead and \w+)",
}
_ACTION_RES = [(cls, re.compile(rf"\b{_SUBJ}\s+{_ADV}(?:got (?:it|that) )?{verb}", re.I)) for cls, verb in _CLASSES.items()]
# PROGRESSIVE action claims (call native-0471b8d5e301, 2026-12-08): "I'm saving his details there" was said before any
# tool ran, and "I'm starting a seat called research-acme" right after spawn_agent was refused. Neither happened, and
# the caller heard both as done. "I'm <doing> it" now needs the same backing as "I've done it": a tool of that class that
# succeeded. Said BEFORE the tool, an action is the future ("I'll start a seat called ..."; the read-back is that).
# Not claims: "I'm not ...", "I'm going to / about to ...", "starting to <verb>", "updating you" / "saving you", and a
# report of what Arturo does ("you're saying that I'm sending two messages", "I see why I'm sending them twice").
_PROG_SUBJ = r"(?<!that )(?<!why )(?<!how )(?<!where )(?<!when )(?<!if )(?:i'?m|i\s+am|we'?re|we\s+are)"
_PROG_CLASSES = {
    "start": r"(?:starting(?!\s+to\b)|spawning|creating|launching|kicking off|setting up|spinning up)",
    "message": r"(?:sending|messaging|pinging|texting|emailing|forwarding|submitting|passing (?:it|that|this) on)",
    "save": r"(?:saving(?!\s+you\b)|noting|storing|writing (?:it|that|this|those|these|them|his|her|their|your) down|"
            r"adding (?:it|that|this|him|her|them|those|these))",
    "fix": r"(?:fixing(?!\s+to\b)|updating(?!\s+you\b)|deploying|scheduling|queu(?:e)?ing)",
}
# Streamed words: the verb counts once the word after it is complete (or the clause ends), so "I'm starting" is held open
# until "to think" or "a seat" arrives.
_NEXT_DONE = r"(?=\s*(?:[.!?,;:]|[^\s.!?,;:]+[\s.!?,;:]))"
_PROG_RES = [(cls, re.compile(rf"\b{_PROG_SUBJ}\s+{_ADV}{verb}\b{_NEXT_DONE}", re.I))
             for cls, verb in _PROG_CLASSES.items()]
# the caller's report of what Arturo does, earlier in the same sentence: "You're saying that, even with pauses, I'm sending
# separate messages" describes a bug, it claims nothing
_REPORTED_RE = re.compile(r"\byou(?:'re|\s+are)?\s+(?:saying|telling me|said|say|mentioned|noticed|seeing|see|hearing|hear)\b",
                          re.I)


def _prog_claims(text):
    """The classes of the progressive action claims in `text`, skipping any inside a sentence that reports the caller."""
    out = []
    for cls, r in _PROG_RES:
        for m in r.finditer(text):
            head = text[:m.start()]
            sentence = head[max(head.rfind(p) for p in (". ", "! ", "? ", "\n")) + 1:]
            if not _REPORTED_RE.search(sentence):
                out.append(cls)
                break
    return out
# "I've got it started" / subjectless "Started." "Sent." "Saved." at the start of a sentence or clause (";" ":" ","
# count: "It's under way; Started." must not hide the "Started." main blocks alone, #698's invariant test)
_ACTION_RES += [
    ("start", re.compile(r"(?:^|[.!?;:,]\s+)(?:started|spawned|launched)[.!,]", re.I)),
    ("message", re.compile(r"(?:^|[.!?;:,]\s+)sent[.!,]", re.I)),
    ("save", re.compile(r"(?:^|[.!?;:,]\s+)(?:saved|noted)[.!,]", re.I)),
]
# STATE claims: something is done / running / saved. Backed by ANY successful tool call this turn (a status read is
# evidence: "the build is finished" after get_agent_output said so). Present / present-perfect only: "it was created
# yesterday" is history, not a claim (gm msg_04c7d9bd).
_STATE_SUBJ = (r"(?:it|that|this|(?:the|your) (?:task|seat|agent|note|message|reminder|text|email|change|changes|"
               r"request|update))")
_STATE_WORD = (r"(?:done|saved|started|sent|running|set up|created|launched|queued|noted|taken care of|handled|"
               r"on its way|up|live|written down|delivered|broadcast|through)")
# A DELIVERY said in the past ("the message was delivered", "it went through") is a completion only when it ends its
# clause: "was delivered yesterday" / "went through a restart" are history. The clause end is punctuation (after at most
# one fine/ok/successfully), never the end of the words so far: streamed, "...was delivered" or "...delivered
# successfully" would otherwise be cut off before "yesterday" arrives (codex round 1).
_DELIVERED = (rf"{_STATE_SUBJ}\s+(?:was|were|got|went)\s+(?:delivered|broadcast|through)"
              r"(?:\s+(?:fine|okay|ok|successfully))?(?=\s*[.!,;:])")
# A CONDITIONAL clause asks, it claims nothing: "if (you think) your message was delivered, ..." / "whether it went
# through". Set aside up to its punctuation, for the delivery recogniser only (main's recognisers are unchanged).
_CONDITIONAL_RE = re.compile(r"\b(?:if|whether|unless)\b[^.!?;:,]*", re.I)
_STATE_RES = [
    re.compile(rf"\b{_STATE_SUBJ}(?:'s| is| are| has been| have been|'ve been)\s+(?:now\s+|already\s+)?"
               r"(?:confirmed (?:to be |as )?)?"
               r"(?P<word>done|saved|started|sent|running|set up|created|launched|queued|noted|taken care of|handled|"
               r"on its way|under ?way|up|live|written down|delivered|broadcast)\b", re.I),
    re.compile(r"\b(?:all )?(?:done|finished)[.!]|\btaken care of\b|\bconsider it done\b", re.I),
]
_DELIVERED_RE = re.compile(rf"\b{_DELIVERED}", re.I)
# A TEMPORAL clause says when something will be so, not that it is: "I'll let you know when it's done" (codex round 8
# on #698, parent msg_00c4361e). Only the clause itself is set aside, so "It's done, I'll tell you when the next one
# is" and "When you asked, it's done" stay claims. It is a prefix of the words, so it holds while they stream in.
# Adverbs that claim are not openers: "just like before it is saved" (no "before"), "for once it's done on time" and
# "at once" (codex rounds 1-2 on #705). A clause followed by "already" / "fine" / "anyway" says it is so now ("why
# restart it when it's running fine?"), so it stays a claim (review round 3).
_TEMPORAL_RE = re.compile(
    rf"\b(?:when(?:ever)?|(?<!for )(?<!at )once|after|until|till|as soon as)\s+"
    rf"(?:{_STATE_SUBJ}(?:'s|\s+is|\s+are|\s+was|\s+were|\s+has been|\s+have been|\s+gets|\s+get|\s+got|\s+goes|\s+go|"
    rf"\s+went|'ve been|\s+will be|'ll be)\s+)?(?:now\s+|already\s+)?(?:confirmed (?:to be |as )?)?(?:all\s+)?"
    rf"(?:{_STATE_WORD}|under ?way|finished)\b"
    r"(?!,?\s+(?:already|fine|anyway)\b)",
    re.I)
# NOT claims, by design: the future ("I'll start ...", how the spawn read-back is said BEFORE the call), capability ("I
# can start one"), questions, other people's actions ("you started"), and narration to Shaw ("I told you", "I asked you").
# The progressive ("I'm starting a seat called X") WAS exempt as a read-back until 2026-12-08; it is a claim now (above).


# PROGRESS state claims ("that's running now", "it's under way") say work is going, not that it is done: a tool still
# running after its "accepted" receipt backs these (Shaw 2026-11-27: "that's running now" and other phrases besides
# "I've started it"); every other state claim needs a finished result.
# "started" is NOT progress: "the agent has been started" claims a finished start (start-class evidence, codex on #698).
_PROGRESS = re.compile(r"^(?:running|queued|on its way|under ?way)$", re.I)
# THE INVARIANT (#698, arturo-context-dev msg_0e179be5): a progress phrase never lets through a completion that main's
# gate blocks on its own. claim_kinds runs every recogniser over the WHOLE utterance and returns every claim, and the
# gate requires each to be backed: a completion main recognises alone is still its own claim beside "that's running
# now". A completion main ALSO misses alone ("your note has been written down", "it went through") is a gap in the
# base recognisers, not this path (follow-up). No word blocklists here: they cut off natural receipts ("I'll keep you
# posted", codex round 7).


# A MESSAGE claim said only with ask/tell verbs ("I asked", "I've told gm", "I passed it on") is tagged ("action",
# "message", "ask"): a gm_command that handed the question to gm this turn backs that one, never "I sent / texted /
# emailed it" (call native-ad3d59941eb6: "I asked" is withdrawn the moment it is said, before "gm" arrives).
_ASK_RE = re.compile(rf"\b{_SUBJ}\s+{_ADV}(?:got (?:it|that) )?(?:told(?!\s+you)|asked(?!\s+you)|passed (?:it|that) on)",
                     re.I)
# any send verb anywhere, with or without its subject ("I asked gm and sent you the link"): no ask tag
_SEND_RE = re.compile(r"\b(?:sent|messaged|pinged|texted|emailed|forwarded|submitted|delivered)\b", re.I)
# The hand-over backs only an ask that NAMES gm: "I asked gm", "I've asked the GM", "passed it on to
# gm". "I've asked the iOS seat" / "my deep brain" (real call lines, no such tool ran) name someone else; "I've asked."
# names no one. Words still streaming in ("I asked", "I asked the") are held open until the recipient arrives.
_GM_NAMED_RE = re.compile(r"(?:to\s+)?(?:(?:the|our|my)\s+)?(?:gm|g\.\s?m\.?|general manager)(?![\w-]|['\u2019]s?\b)",
                          re.I)
_GM_FORMS = tuple(f"{to}{the}{gm}" for to in ("to ", "") for the in ("the ", "our ", "my ", "")
                  for gm in ("gm", "g.m.", "g. m.", "general manager"))
# EVERY ask/tell verb in the utterance must name gm, unless someone else is plainly its subject ("as you asked", "what
# they told me"). Matching only Arturo-subject verbs leaked carried-over ones ("I asked gm but told the designer", "and
# have since told", "and later asked"): a joiner list never closes. Unsure means untagged, which only withholds backing.
# NOT covered: a second recipient joined to gm ("I asked gm and the designer"); a rule for it would also cut "I asked gm
# and the answer comes to your chat".
_ASK_VERB_RE = re.compile(r"\b(?:told(?!\s+you)|asked(?!\s+you)|passed (?:it|that) on)\b", re.I)
_OTHER_SUBJ_RE = re.compile(r"\b(?:you|he|she|they|it|we|who|someone|somebody|gm|g\.\s?m\.?)"
                            r"(?:\s+(?:have|has|had|also|just|already))?\s+$", re.I)
# Only a pronoun owns the verb. A Name or a passive ("the card Sam asked for", "what was asked") is not recognised:
# taking a capitalised word or "was" as the subject let Arturo's own verbs through ("and on Monday told the designer",
# "and the designer was told"). Those verbs count as Arturo's, so the claim loses backing. Fail closed.


def _names_gm(rest):
    """True: the words after an ask verb name gm, or are still on their way to it (a prefix of a gm form)."""
    rest = re.sub(r"\s+", " ", rest.lstrip()).lower()
    if not rest.strip() or _GM_NAMED_RE.match(rest):
        return True
    return any(form.startswith(rest) for form in _GM_FORMS)


def tag_ask(kinds, text):
    """`kinds` with a message claim made only of ask/tell verbs, each naming gm, tagged ("action", "message", "ask")."""
    text = text or ""
    if (("action", "message") in kinds and _ASK_RE.search(text) and not _SEND_RE.search(text)
            and all(_names_gm(text[m.end():]) for m in _ASK_VERB_RE.finditer(text)
                    if not _OTHER_SUBJ_RE.search(text[:m.start()]))):
        return [("action", "message", "ask") if k == ("action", "message") else k for k in kinds]
    return kinds


# A START claim whose utterance names a SEAT is tagged ("action", "start", "seat"): only spawn_agent backs it (a research
# or gm_command success backs "I've started the research", never "I'm starting a seat called X"). "agent" is left out on
# purpose: the research tool's background helper is fairly "a research agent" once it runs.
_SEAT_RE = re.compile(r"\bseats?\b", re.I)


def tag_seat(kinds, text):
    """`kinds` with the start claim tagged ("action", "start", "seat") when the utterance names a seat."""
    if ("action", "start") in kinds and _SEAT_RE.search(text or ""):
        return [("action", "start", "seat") if k == ("action", "start") else k for k in kinds]
    return kinds


def claim_kinds(text):
    """EVERY claim in the utterance, each of which must be backed on its own (codex round 3 on #698: "I've started it
    and it's done" was checked only as a start). Kinds: ("action", class), ("state", "progress"), ("state", None)."""
    text = text or ""
    kinds = list(dict.fromkeys([("action", cls) for cls, r in _ACTION_RES if r.search(text)]
                               + [("action", cls) for cls in _prog_claims(text)]))
    said = _TEMPORAL_RE.sub(" ", text)                       # state only: a temporal clause hides no action claim
    words = [m.group("word") for m in _STATE_RES[0].finditer(said)]
    other = any(r.search(said) for r in _STATE_RES[1:]) or bool(_DELIVERED_RE.search(_CONDITIONAL_RE.sub(" ", said)))
    if words and not other and all(_PROGRESS.match(w) for w in words):
        kinds.append(("state", "progress"))                 # every state claim in it is progress, nothing completes
    elif words or other:
        kinds.append(("state", None))
    return kinds


def claim_kind(text):
    """The first claim in the utterance (claim_kinds has them all): ("action", class) | ("state", ...) | None."""
    ks = claim_kinds(text)
    return ks[0] if ks else None


def is_claim(text):
    return claim_kind(text) is not None


class ClaimGate:
    """Per call. feed_transcript() with Arturo's output transcript deltas, feed_audio() with his audio frames,
    release(now) for frames due to play; end_utterance() when his speech span ends. is_backed() -> bool says whether a
    the claim is backed: is_backed(("action", cls)) = a tool of that class succeeded this turn, is_backed(("state", None))
    = any tool succeeded this turn (the server asks the ledger). LATE (gm msg_04c7d9bd): audio that arrives before any of
    its words is never stalled: it plays after the hold (fail open) and the utterance is counted in `late`."""

    def __init__(self, is_backed, hold_s=HOLD_S, enabled=True):
        self.is_backed, self.hold_s, self.enabled = is_backed, hold_s, enabled
        self._q = collections.deque()          # (arrived_at, pcm)
        self.text = ""
        self.blocked = False
        self.blocked_text = None
        self.dropped_s = 0.0
        self.blocks = []                        # utterances blocked this call (for the report / log)
        self.correction_owed = False
        self.late = 0                           # utterances whose audio played before any of their words
        self._released_wordless = False
        self._late_counted = False
        self.spoke = False                      # some of this utterance's audio already played
        self.late_kept = 0                      # blocks that kept the words already heard (CLAIM-UNBACKED-LATE)

    def kept_text(self, prior):
        """A block that lands after part of the utterance played keeps what came before the claim's sentence: those
        words were already heard (call native-ad3d59941eb6 blanked a long spoken reply over its last two words).
        `prior` is the utterance before the delta that blocked it, so the cut is always before the claim, even one
        that needed its closing punctuation ("Sent" + ". Anything else?"). '' when the claim is in the first sentence."""
        text = (prior or "").rstrip() + " "                   # a prior that ends its sentence is kept whole
        cut = max(text.rfind(p) for p in (". ", "! ", "? ", "\n"))
        return text[:cut + 1].strip() if cut >= 0 else ""

    def feed_transcript(self, delta):
        self.text += delta or ""
        if self._released_wordless and not self._late_counted and self.text.strip():
            self.late += 1
            self._late_counted = True
        kinds = tag_seat(tag_ask(claim_kinds(self.text), self.text), self.text) if self.enabled and not self.blocked else []
        if any(not self.is_backed(k) for k in kinds):        # every claim in it needs its own backing
            self.blocked, self.blocked_text = True, self.text.strip()
            self.blocks.append(self.blocked_text[-200:])
            self.correction_owed = True
            self._drop_queued()

    def feed_audio(self, pcm, now):
        if self.blocked:
            self.dropped_s += len(pcm) / 32000.0
            return
        self._q.append((now, pcm))

    def release(self, now, flush=False):
        """Frames whose hold has passed (all of them with flush=True: span end, or the gate is off)."""
        out = []
        if self.blocked:
            self._drop_queued()
            return out
        while self._q and (flush or not self.enabled or now - self._q[0][0] >= self.hold_s):
            out.append(self._q.popleft()[1])
        if out:
            self.spoke = True
            if not self.text.strip():
                self._released_wordless = True
        return out

    def end_utterance(self, now):
        """Arturo's span ended: release what is held (unless blocked), start a fresh utterance. Returns frames."""
        out = self.release(now, flush=True)
        self.text, self.blocked, self.blocked_text = "", False, None
        self._released_wordless = self._late_counted = self.spoke = False
        return out

    def take_correction(self):
        owed, self.correction_owed = self.correction_owed, False
        return CORRECTION if owed else None

    def barge(self):
        """Shaw cut in: whatever is held is never played."""
        self._drop_queued()
        self.text, self.blocked, self.blocked_text = "", False, None
        self._released_wordless = self._late_counted = self.spoke = False

    def _drop_queued(self):
        while self._q:
            self.dropped_s += len(self._q.popleft()[1]) / 32000.0
