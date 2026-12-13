"""Call sources. v4: Pocket recordings (~/pocket-recordings/<dir>/{meta.json,transcript.md})."""
import json
import os
from dataclasses import dataclass

MIN_DURATION_S = 120  # gm ruling msg_92221c61 §9.3


@dataclass(frozen=True)
class Call:
    call_id: str
    source: str
    title: str
    created_at: str
    duration_s: float
    category: str
    diarized: bool
    ingested: bool
    transcript: str
    content_hash: str
    # Shaw's own answer to "which voice is you?" for THIS transcript (SPEC_which-voice-recovery.md);
    # set by the pipeline from the ledger, keyed by (call_id, content_hash). Empty = not asked.
    shaw_labels: tuple = ()
    # Shaw edited this recording in Pocket himself (a transcript.edited webhook, meta.owner_edited_at) or
    # tagged it "labeled": the speaker names on it are his (gm msg_fa411175).
    owner_labeled: bool = False


POCKET_RECORDING_URL = "https://app.heypocket.com/app/recordings/{}"


def recording_url(call_id):
    """The link that opens a call's recording for the owner, or None. Pocket's web app routes
    /app/recordings/<id> to the recording page, which loads it by the same id the public API uses."""
    source, _, rid = (call_id or "").partition(":")
    return POCKET_RECORDING_URL.format(rid) if source == "pocket" and rid else None


def load_pocket(rec_dir):
    with open(os.path.join(rec_dir, "meta.json")) as f:
        meta = json.load(f)
    path = os.path.join(rec_dir, "transcript.md")
    transcript = open(path).read() if os.path.exists(path) else ""
    return Call(
        call_id=f"pocket:{meta['recording_id']}",
        source="pocket",
        title=meta.get("title") or os.path.basename(rec_dir.rstrip("/")),
        created_at=meta.get("created_at") or "",
        duration_s=float(meta.get("duration") or 0),
        category=meta.get("category") or "uncategorized",
        diarized=bool(meta.get("diarized")),
        ingested=bool(meta.get("ingested")),
        transcript=transcript,
        content_hash=meta.get("transcript_hash") or "",
        owner_labeled=bool(meta.get("owner_edited_at"))
        or "labeled" in [str(t).strip().lower() for t in meta.get("tags") or []],
    )


def shaw_location():
    """Shaw's current zone record (FOUNDATION §1: the single source of truth for his timezone)."""
    path = os.environ.get("SHAW_LOCATION_FILE") or os.path.expanduser("~/.orchestra/state/shaw-location.json")
    with open(path) as f:
        return json.load(f)


def call_end(call):
    import datetime as dt
    start = dt.datetime.fromisoformat(call.created_at.replace("Z", "+00:00"))
    return (start + dt.timedelta(seconds=call.duration_s)).isoformat()


def _conversation_category(cat):
    # Started as dream/pocket-extract.py:34-39's predicate; "pitch-inbound" added (it is a call).
    cat = (cat or "uncategorized").lower()
    if cat in {"ad", "media", "fragment"}:
        return False
    return cat.startswith(("call", "meeting", "client", "prospect", "pitch",
                           "internal", "external", "team")) or cat == "uncategorized"


def _is_conversation(call):
    """Pocket's category is advisory (Shaw 2026-11-27: every diarized recording runs). Pocket labels
    real 17-32 min diarized calls "fragment", so a diarized recording with two or more voices is a
    conversation whatever its label. Ad/media stay out unless Shaw is a named speaker on it."""
    from postcall import extract
    if _conversation_category(call.category):
        return True
    if not getattr(call, "diarized", False):
        return False
    labels = {lab for lab, _, _ in extract.turns(call.transcript)}
    if len(labels) < 2:
        return False
    if (call.category or "").lower() in {"ad", "media"}:
        return any(extract.norm_name(lab) in extract._shaw_names() for lab in labels)
    return True


def below_floor(call):
    """Reason the call is never sent to the extractor, or None."""
    if not call.ingested or not call.transcript.strip():
        return "not ingested"
    if not _is_conversation(call):
        return f"category {call.category}"
    if call.duration_s < MIN_DURATION_S:
        return f"duration {call.duration_s:.0f}s < {MIN_DURATION_S}s"
    return None
