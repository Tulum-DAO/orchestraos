#!/usr/bin/env python3
"""chat_attach.py — put a file in the operator's chat from any seat.

    python3 /path/to/orchestraos/scripts/chat_attach.py <file> [<file> ...]

Each file goes up through the local gateway's POST /upload (the same route the phone uses), and one line per file is
printed on stdout:

    [attached: "report.pdf" /…/state/uploads/1798…_ab12cd.pdf (pdf, 1.8 MB)]

Put that line, alone, in your reply. The apps show a photo inline and open any file in their own viewer, so nothing
has to go to Telegram or a Downloads folder.

The gateway URL and bearer come from gateway_deliver (env, then the install's settings, then the loopback default);
the token is read from its file and never printed. A file over the gateway's cap (WATCH_GATEWAY_UPLOAD_MAX, 100 MB by
default) or of a type the uploads route does not take is refused here, before anything is sent. Exit 0 when every file
was attached, 1 when any was refused (the others still print their line), 2 on a usage error.
"""
import json
import mimetypes
import os
import sys
import urllib.error
import urllib.request
import uuid

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import gateway_deliver  # noqa: E402 — the one place the gateway URL and token are resolved

UPLOAD_MAX_BYTES = int(os.environ.get("WATCH_GATEWAY_UPLOAD_MAX", str(100 * 1024 * 1024)))
# The uploads route's extension allow-list (api/src/routes/uploads.ts ALLOWED_EXTS): anything else it drops.
ALLOWED_EXTS = frozenset({
    "png", "jpg", "jpeg", "gif", "webp",
    "pdf", "csv", "txt", "md", "json", "html", "htm", "vtt", "srt",
    "docx", "xlsx", "pptx", "zip",
    "m4a", "mp3", "wav",
    "mp4", "mov", "m4v", "webm",
})


class Refused(Exception):
    """A file that was not attached; the message is one plain line for stderr."""


def human(n):
    """The apps' size label: "512 B", "103 KB", "1.8 MB" (api/src/routes/agent-send.ts humanSize)."""
    return f"{n / 1048576:.1f} MB" if n >= 1048576 else (f"{n // 1024} KB" if n >= 1024 else f"{n} B")


def _ext(name):
    return os.path.splitext(name)[1].lstrip(".").lower()


def check(path):
    """Refuse before any upload: not a readable regular file, empty, over the cap, or a type the route drops."""
    if not os.path.isfile(path):
        raise Refused(f"{path}: not a file")
    size = os.path.getsize(path)
    if size == 0:
        raise Refused(f"{path}: empty file")
    if size > UPLOAD_MAX_BYTES:
        raise Refused(f"{path}: {human(size)} is over the gateway's {human(UPLOAD_MAX_BYTES)} cap; "
                      f"send a smaller file (or a link to it)")
    if _ext(path) not in ALLOWED_EXTS:
        raise Refused(f"{path}: .{_ext(path) or '(none)'} files are not taken; allowed: "
                      f"{', '.join(sorted(ALLOWED_EXTS))}")
    return size


def _multipart(name, data):
    boundary = f"orchestra-{uuid.uuid4().hex}"
    ctype = mimetypes.guess_type(name)[0] or "application/octet-stream"
    safe = name.replace('"', "'").replace("\r", "").replace("\n", "")
    head = (f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{safe}"\r\n'
            f"Content-Type: {ctype}\r\n\r\n").encode("utf-8")
    return boundary, head + data + f"\r\n--{boundary}--\r\n".encode()


def upload(path, url=None, token=None):
    """Upload one file; return its [attached: ...] line. Raises Refused with the reason."""
    check(path)
    with open(path, "rb") as f:
        data = f.read()
    token = token if token is not None else gateway_deliver.gateway_token()
    if not token:
        raise Refused(f"no gateway token at {gateway_deliver.token_path()}: is the gateway set up on this box?")
    name = os.path.basename(path)
    boundary, body = _multipart(name, data)
    req = urllib.request.Request(f"{url or gateway_deliver.gateway_url()}/upload", data=body, method="POST",
                                 headers={"Authorization": f"Bearer {token}",
                                          "Content-Type": f"multipart/form-data; boundary={boundary}"})
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            resp = json.load(r)
    except urllib.error.HTTPError as e:
        try:
            why = json.load(e).get("error") or ""
        except Exception:  # noqa: BLE001 — a body that is not JSON: the status alone
            why = ""
        raise Refused(f"{path}: gateway refused it (HTTP {e.code}{': ' + str(why)[:300] if why else ''})")
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise Refused(f"{path}: gateway unreachable ({type(e).__name__})")
    stored = resp.get("path")
    if not stored:
        raise Refused(f"{path}: the gateway answered without a stored path")
    shown = resp.get("originalname") or name
    ext = _ext(resp.get("filename") or stored) or _ext(name) or "bin"
    return f'[attached: "{shown}" {stored} ({ext}, {human(int(resp.get("size") or len(data)))})]'


def main(argv=None):
    args = sys.argv[1:] if argv is None else argv
    if not args or args[0] in ("-h", "--help"):
        print(__doc__.strip(), file=sys.stderr if not args else sys.stdout)
        return 2 if not args else 0
    refused = 0
    for p in args:
        try:
            print(upload(p), flush=True)
        except Refused as e:
            refused += 1
            print(f"chat_attach: {e}", file=sys.stderr)
    return 1 if refused else 0


if __name__ == "__main__":
    sys.exit(main())
