"""brain_picks.py: each principal's Arturo brain pick, kept on the server.

The dashboard kept the pick only in the browser's localStorage, which a browser drops after days away (Safari deletes
script-written storage after 7 days without a visit), on another origin, device or profile; the page then fell back
to the install default. A typed turn that names a brain (or null, the default) saves it here; GET /threads hands it
back, and a typed turn that names none (the phone, the watch) answers on it.

One small JSON file, {principal: {"provider", "model", "ts"}}, written whole and atomically. Never raises: an
unreadable file reads as no picks.
"""
import json
import os
import tempfile
import threading
import time

FILENAME = "brain-picks.json"
_LOCK = threading.Lock()


def _path(state_dir):
    return os.path.join(str(state_dir), FILENAME)


def _read(state_dir):
    try:
        with open(_path(state_dir), encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def get(state_dir, principal):
    """{provider, model} the principal last picked, or None (no pick, or the default)."""
    row = _read(state_dir).get(principal or "")
    if not isinstance(row, dict) or not isinstance(row.get("provider"), str) or not row["provider"]:
        return None
    return {"provider": row["provider"], "model": row.get("model") if isinstance(row.get("model"), str) else ""}


def save(state_dir, principal, brain, now=None):
    """Keep `brain` ({provider, model}) as the principal's pick; None = the default (the row is removed).
    Returns True when the file holds it."""
    if not principal:
        return False
    try:
        with _LOCK:
            data = _read(state_dir)
            if brain:
                data[principal] = {"provider": brain.get("provider") or "", "model": brain.get("model") or "",
                                   "ts": float(now if now is not None else time.time())}
            elif principal in data:
                del data[principal]
            else:
                return True
            os.makedirs(str(state_dir), exist_ok=True)
            fd, tmp = tempfile.mkstemp(prefix=".brain-picks.", dir=str(state_dir))
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(data, f)
            os.replace(tmp, _path(state_dir))
        return True
    except OSError:
        return False
