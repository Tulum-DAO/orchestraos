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
default; read from this seat's env, and the gateway and API stop at 100 MB anyway) or of a type the uploads
route does not take is refused here, before anything is sent. Exit 0 when every file
was attached, 1 when any was refused (the others still print their line), 2 on a usage error.
"""
import http.client
import json
import mimetypes
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
import uuid
from decimal import ROUND_HALF_UP, Decimal

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import gateway_deliver  # noqa: E402 — the one place the gateway URL and token are resolved



def _cap():
    """WATCH_GATEWAY_UPLOAD_MAX as the gateway reads it; a value that is not a byte count means the 100 MB default."""
    try:
        return int(os.environ.get("WATCH_GATEWAY_UPLOAD_MAX", str(100 * 1024 * 1024)))
    except ValueError:
        return 100 * 1024 * 1024


UPLOAD_MAX_BYTES = _cap()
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
    """The apps' size label: "512 B", "103 KB", "1.8 MB" (api/src/routes/agent-send.ts humanSize). A tie rounds up, as
    JS toFixed does on n / 2**20 (exact in binary), not half-to-even as Python's format would: 1310720 B is "1.3 MB"."""
    if n >= 1048576:
        return f"{(Decimal(n) / 1048576).quantize(Decimal('0.1'), rounding=ROUND_HALF_UP)} MB"
    return f"{n // 1024} KB" if n >= 1024 else f"{n} B"


def _ext(name):
    return os.path.splitext(name)[1].lstrip(".").lower()


def check(path):
    """Refuse before any upload: not a readable regular file, empty, over the cap, or a type the route drops."""
    try:
        if not os.path.isfile(path):
            raise Refused(f"{path}: not a file")
        size = os.path.getsize(path)
    except OSError as e:
        raise Refused(f"{path}: cannot read it ({type(e).__name__})")
    if size == 0:
        raise Refused(f"{path}: empty file")
    if size > UPLOAD_MAX_BYTES:
        raise Refused(f"{path}: {human(size)} is over the gateway's {human(UPLOAD_MAX_BYTES)} cap; "
                      f"send a smaller file (or a link to it)")
    if _ext(path) not in ALLOWED_EXTS:
        raise Refused(f"{path}: .{_ext(path) or '(none)'} files are not taken; allowed: "
                      f"{', '.join(sorted(ALLOWED_EXTS))}")
    return size


def _clean(name):
    """A name that cannot break a header or the [attached: "..."] line: no control chars, no double quote."""
    return re.sub(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]", "", name).replace('"', "'")


def _display(name):
    """The name as the API's sanitizeDisplayName shows it (api/src/lib/displayName.ts), for a reply that carries none:
    controls, line separators and bidi overrides gone, quotes swapped, whitespace collapsed, at most 80 chars."""
    s = re.sub(r"[\x00-\x1f\x7f-\x9f\u2028\u2029\u202a-\u202e\u2066-\u2069]", "", name).replace('"', "'")
    s = re.sub(r"\s+", " ", s).strip()
    return s[:38] + "\u2026" + s[-38:] if len(s) > 80 else s


def _one_line(text, limit=300):
    return _clean(re.sub(r"\s+", " ", str(text))).strip()[:limit]


def _multipart(name, data):
    """One multipart field "file". The exact name rides in RFC 5987 filename* (percent-encoded UTF-8), which the
    gateway's parser prefers; the plain filename= is a fallback with the characters that break header parsing
    (quote, ';', backslash, controls) swapped out."""
    boundary = f"orchestra-{uuid.uuid4().hex}"
    ctype = mimetypes.guess_type(name)[0] or "application/octet-stream"
    plain = _clean(name).replace(";", ",").replace("\\", "/")
    star = urllib.parse.quote(name, safe="")
    head = (f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{plain}"; '
            f"filename*=utf-8''{star}\r\nContent-Type: {ctype}\r\n\r\n").encode("utf-8")
    return boundary, head + data + f"\r\n--{boundary}--\r\n".encode()


def upload(path, url=None, token=None):
    """Upload one file; return its [attached: ...] line. Raises Refused with the reason."""
    check(path)
    try:
        with open(path, "rb") as f:
            data = f.read()
    except OSError as e:
        raise Refused(f"{path}: cannot read it ({type(e).__name__})")
    token = token if token is not None else gateway_deliver.gateway_token()
    if not token:
        raise Refused(f"no gateway token at {gateway_deliver.token_path()}: is the gateway set up on this box?")
    name = os.path.basename(path)
    try:
        boundary, body = _multipart(name, data)
    except UnicodeError:
        raise Refused(f"{path}: the file name is not valid UTF-8; rename it")
    try:
        req = urllib.request.Request(f"{url or gateway_deliver.gateway_url()}/upload", data=body, method="POST",
                                     headers={"Authorization": f"Bearer {token}",
                                              "Content-Type": f"multipart/form-data; boundary={boundary}"})
        with urllib.request.urlopen(req, timeout=120) as r:
            resp = json.load(r)
    except urllib.error.HTTPError as e:
        try:
            why = json.load(e).get("error") or ""
        except Exception:  # noqa: BLE001 — a body that is not JSON: the status alone
            why = ""
        raise Refused(f"{path}: gateway refused it (HTTP {e.code}{': ' + _one_line(why) if why else ''})")
    except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError) as e:
        raise Refused(f"{path}: gateway unreachable ({type(e).__name__})")
    stored = resp.get("path") if isinstance(resp, dict) else None
    if not isinstance(stored, str) or not stored.startswith("/") or any(c.isspace() for c in stored):
        raise Refused(f"{path}: the gateway answered without a usable stored path")
    shown = _display(str(resp.get("originalname") or name))
    ext = _ext(str(resp.get("filename") or stored)) or _ext(name) or "bin"
    size = resp.get("size")
    size = size if isinstance(size, int) and size > 0 else len(data)
    return f'[attached: "{shown}" {stored} ({ext}, {human(size)})]'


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
