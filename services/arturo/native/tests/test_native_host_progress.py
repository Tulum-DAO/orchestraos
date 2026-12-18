"""A native call from inside the owner's private Progress app: the browser's {type: context, app: "progress", host}
frame reaches GPT-Live as the app and the page by name and id only. Page text a Progress page sends anyway never
reaches the session, and no snapshot is fetched."""
import asyncio

from services.arturo import host_page
from services.arturo.native.tests.test_native_host_context import _appends, _call, _flush

FAKE_LINE = "my unique fake journal line about the lighthouse in Oaxaca"
FRAME = {"type": "context", "app": "progress",
         "host": {"route": "/progress/checkin", "resource_id": "chk_1", "revision": 2, "title": FAKE_LINE,
                  "summary": FAKE_LINE}}


def test_a_progress_frame_names_the_page_and_sends_no_page_text(monkeypatch):
    asked = []

    async def go():
        c = _call(monkeypatch, lambda: asked.append(1))
        c._on_context(FRAME)
        _flush(c)
        return c
    c = asyncio.run(go())
    (text,) = _appends(c)
    assert text.startswith("Screen context from the app (not ") and " is in his private Progress app" in text
    assert "/progress/checkin (item chk_1, revision 2)" in text and "progress_" in text
    assert FAKE_LINE not in str(c.driver.sent) and "UNTRUSTED" not in text and len(text) <= host_page.NATIVE_MAX
    assert asked == [] and c._snapshot is None
    assert c.marked_private == ["conv-host"]                 # a call from inside Progress is private (#956)
