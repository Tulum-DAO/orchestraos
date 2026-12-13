# test_native_spelling.py — the spelling lexicon on a native call: a name mis-heard, corrected once with set_spelling,
# then mis-heard again (the same way and a NEW way) shows the corrected form on every transcript frame after the
# correction, the caller's and Arturo's alike; the next call starts with it. Synthetic names only.
import asyncio
import json

from services.arturo import spelling
from services.arturo.native import server as srv

from .test_native import FLEET_SPECS, FakeExecutor, _call, _client, _run, _server

TERM = "Quelbrix"
WRONG = ("Qual Brax", "Quell Brix", "Quel Brix", "Kwel Bricks")


class SpellingExecutor(FakeExecutor):
    """The proxy's set_spelling, for real: it writes the install's lexicon file (here under tmp_path)."""

    def __init__(self, path):
        super().__init__()
        self.path = path

    def specs(self, fleet):
        return {**FLEET_SPECS, "set_spelling": ("Save a spelling", {"type": "object", "properties": {}})}

    def __call__(self, name, args, principal, fenced=False, user_turns=None, call=None):
        self.calls.append((name, dict(args), principal))
        if name != "set_spelling":
            return "ok"
        entry, _ = spelling.save_entry(self.path, args["term"], heard=args.get("heard") or [], note=args.get("note", ""))
        return f"Spelling saved: {entry['term']}"


def _say_user(p, text):
    p.push({"type": "session.input_transcript.delta", "delta": text})


def _say_arturo(p, text):
    p.push({"type": "session.output_transcript.delta", "delta": text})


def _set_spelling(p, call_id, args):
    p.push({"type": "session.delegation.created", "delegation": {"id": f"d_{call_id}"}})
    p.push({"type": "response.event", "delegation_id": f"d_{call_id}", "event": {
        "type": "response.output_item.done",
        "item": {"type": "function_call", "call_id": call_id, "name": "set_spelling", "arguments": json.dumps(args)}}})
    p.push({"type": "response.event", "delegation_id": f"d_{call_id}", "event": {
        "type": "response.completed", "response": {"model": "gpt-6-luna",
                                                   "usage": {"input_tokens": 10, "output_tokens": 2}}}})


async def _until(cond, tries=60):
    for _ in range(tries):
        if cond():
            return True
        await asyncio.sleep(0.05)
    return False


def _transcripts(got):
    return [m for m in got if isinstance(m, dict) and m.get("type") == "transcript" and m.get("text")]


def test_after_one_correction_every_later_frame_shows_the_spelling_even_a_new_mishearing(tmp_path, monkeypatch):
    lex_path = spelling.path_for(tmp_path)
    ex = SpellingExecutor(lex_path)

    async def script(ws, p):
        p.push({"type": "session.started"})
        _say_user(p, "we use Qual Brax for that")               # mis-heard, nothing known yet: shown as heard
        await asyncio.sleep(0.2)
        _say_arturo(p, "Got it, Quel Brix.")                   # Arturo's own words, wrong too
        await asyncio.sleep(0.2)
        _say_user(p, "it's one word, Q U E L B R I X")
        _set_spelling(p, "call_S", {"term": TERM, "note": "one word"})
        assert await _until(lambda: any(f["type"] == "response.item.create" for f in p.sent))
        # the harvest runs on a worker: the term itself shows at once, the harvested "Qual Brax" once it lands
        assert await _until(lambda: lex_path.exists() and "Qual Brax" in lex_path.read_text())
        await asyncio.sleep(0.1)
        _say_arturo(p, " Saved: Quel Brix.")                   # Arturo still writing it wrong
        await asyncio.sleep(0.2)
        _say_user(p, "so Qual Brax again")                     # the same mis-hearing (harvested from the first line)
        await asyncio.sleep(0.2)
        _say_arturo(p, "Sure.")
        await asyncio.sleep(0.2)
        _say_user(p, "and Quell Brix's plan, what's up with quelling it")   # a NEW mis-hearing + controls
        await asyncio.sleep(0.4)

    async def go():
        s = _server(tmp_path, monkeypatch, executor=ex)
        c = await _client(s)
        try:
            got, p = await _call(c, script)
        finally:
            await c.close()
        return s, got, p

    s, got, p = _run(go())
    rows = _transcripts(got)
    texts = [m["text"] for m in rows]
    assert texts[0] == "we use Qual Brax for that"              # before the correction it may be wrong
    i_saved = next(i for i, t in enumerate(texts) if "Saved:" in t)
    after = rows[i_saved:]
    assert {m["who"] for m in after} == {"user", "arturo"}
    for m in after:
        assert not any(w.lower() in m["text"].lower() for w in WRONG), m
    assert any("so Quelbrix again" in m["text"] for m in after)                        # harvested exact form
    assert any(m["text"].startswith("and Quelbrix's plan, what's up with quelling it") for m in after)  # new variant
    assert any("Saved: Quelbrix." in m["text"] for m in after if m["who"] == "arturo")
    # the lexicon file got the harvested form, and the live model was told the spelling
    entry = spelling.load(lex_path)[0]
    assert entry["term"] == TERM and "Qual Brax" in entry["heard"]
    told = [f["content"] for f in p.sent if f["type"] == "session.instructions.append"]
    assert any("Quelbrix (one word)" in t for t in told)
    rep = json.loads(next((tmp_path / "native" / "calls").glob("*.json")).read_text())
    assert rep["spelling"] == {"fixed_frames": 3, "learned": [TERM]}            # the three wrong lines after it


def test_the_next_call_starts_with_the_spelling(tmp_path, monkeypatch):
    lex_path = spelling.path_for(tmp_path)
    spelling.save_entry(lex_path, TERM, heard=["Qual Brax"], note="one word")

    async def script(ws, p):
        p.push({"type": "session.started"})
        _say_user(p, "Qual Brax first thing")
        await asyncio.sleep(0.2)
        _say_arturo(p, "Sure, Quell Brix it is.")
        await asyncio.sleep(0.3)

    async def go():
        s = _server(tmp_path, monkeypatch, executor=SpellingExecutor(lex_path))
        c = await _client(s)
        try:
            return await _call(c, script)
        finally:
            await c.close()

    got, p = _run(go())
    texts = [m["text"] for m in _transcripts(got)]
    assert texts[0] == "Quelbrix first thing"
    assert any(t.startswith("Sure, Quelbrix it is.") for t in texts)
    assert "Quelbrix (one word)" in p.sent[0]["session"]["instructions"]
    assert p.sent[0]["session"]["instructions"].rstrip().split("\n\n")[-1].startswith("START:")


def test_a_failed_set_spelling_changes_nothing(tmp_path, monkeypatch):
    lex_path = spelling.path_for(tmp_path)

    class Refusing(SpellingExecutor):
        def __call__(self, name, args, principal, fenced=False, user_turns=None, call=None):
            return "Not saved: the spelling list is full (200)"

    async def script(ws, p):
        p.push({"type": "session.started"})
        _say_user(p, "it's Qual Brax")
        _set_spelling(p, "call_X", {"term": TERM})
        assert await _until(lambda: any(f["type"] == "response.item.create" for f in p.sent))
        await asyncio.sleep(0.1)

    async def go():
        s = _server(tmp_path, monkeypatch, executor=Refusing(lex_path))
        c = await _client(s)
        try:
            return await _call(c, script)
        finally:
            await c.close()

    got, p = _run(go())
    assert not lex_path.exists()
    assert not [f for f in p.sent if f["type"] == "session.instructions.append" and TERM in f["content"]]


def test_a_broken_lexicon_never_costs_a_transcript_line(tmp_path, monkeypatch):
    class Boom:
        def apply(self, text):
            raise RuntimeError("bad lexicon")

        def current(self, force=False):
            raise RuntimeError("bad lexicon")

    async def script(ws, p):
        p.push({"type": "session.started"})
        _say_user(p, "hello there")
        await asyncio.sleep(0.3)

    async def go():
        s = _server(tmp_path, monkeypatch)
        s.spelling = Boom()
        c = await _client(s)
        try:
            return await _call(c, script)
        finally:
            await c.close()

    got, p = _run(go())
    assert [m["text"] for m in _transcripts(got)] == ["hello there"]
    assert p.sent[0]["type"] == "session.start"


def test_the_server_reads_the_lexicon_next_to_its_state_dir(tmp_path, monkeypatch):
    s = _server(tmp_path, monkeypatch)
    assert s.spelling.path == tmp_path / spelling.FILE_NAME and srv.SPELLING_RECHECK_S <= 1.0
