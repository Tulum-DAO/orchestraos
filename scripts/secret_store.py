#!/usr/bin/env python3
"""The in-chat secure form: an agent asks for a secret, the operator types it into a form on the dashboard, and
the value lands in a file the agent reads BY REFERENCE. It never travels through the chat, mail, a card row, a
log line, argv or an error message.

  request   secret_request.py files a card of kind 'secret_form' (the spec rides in its `menu` JSON)
  submit    the API (dashboard) or the gateway (POST /secret-submit, the apps) pipes {"fields": {...}} on STDIN to
            `secret_store.py submit --card <id>` (never argv)
  read      secret_read.py / read() hands the value to the agent, in-process or on a pipe
  sweep     retires expired forms and deletes stale one-time codes

Layout under <data_dir>/secrets/ (dirs 0700, files 0600):
  <seat>/<NAME>             one value; a multi-field form writes <NAME>_<FIELD> per field
  <seat>/<NAME>.prev        the value it replaced (MOVED, never copied)
  audit.jsonl               append-only: who stored or read what, when, a fingerprint; never a value
  .fp_key                   per-install random key: fingerprint = HMAC-SHA256(key, value)[:12]. A plain hash
                            prefix of a short code or password could be reversed by trying every value.
At rest the protection is the file mode (as for the account vault); encryption at rest is a later step.
"""
from __future__ import annotations

import argparse
import errno
import fcntl
import hashlib
import hmac
import json
import os
import re
import secrets as _secrets
import signal
import stat as _stat
import sys
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

KIND = "secret_form"
SECRET_KINDS = ("password", "token", "api_key", "otp", "code", "other")
# One-time codes: deleted on their first read and after OTP_TTL_S. otp is digits only (the apps open a number pad:
# spec digits true); code is an alphanumeric one (a Google or GitHub sign-in code, pasted: digits false).
ONE_TIME_KINDS = ("otp", "code")
DIGIT_KINDS = ("otp",)
NAME_RE = re.compile(r"^[A-Z][A-Z0-9_]{1,63}$")
FIELD_RE = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
SEAT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
MAX_FIELDS = 4
MAX_VALUE_BYTES = 16384
# Where a value was typed: the dashboard (web, the API's caller) or an app through the gateway (phone / watch).
SUBMIT_SURFACES = ("web", "phone", "watch")
# The gateway's "<device_id>:<label>" for a device token (a label is the operator's own words, never a value).
DEVICE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._:@()'-]{0,159}$")
FORM_TTL = timedelta(hours=24)
OTP_TTL_S = 600
# A submit waits this long for the store lock, then refuses (nothing written): with the card read and the answer
# (each up to a 30 s sqlite busy wait) the API's 75 s timeout (secrets.ts SECRET_STORE_TIMEOUT_MS) always sees a verdict.
SUBMIT_LOCK_WAIT_S = 10
# One-button Connect (contract/notes/connect.md): a provider's refresh token, stored by the gateway's callback
# (store_connected), never typed. Nobody reads it raw: read() refuses this kind, and oauth_tokens.py (the one refresh
# owner, behind connect_token.py) reads it in-process under the store lock.
OAUTH_KIND = "oauth_refresh"
CONNECT_CARD_KIND = "connect"


class SecretError(Exception):
    """A refusal with an HTTP-shaped status and a code. Its message never carries a value."""

    def __init__(self, status: int, code: str, detail: str = ""):
        super().__init__(code)
        self.status, self.code, self.detail = status, code, detail


def _now() -> datetime:
    return datetime.now(timezone.utc)


def secrets_root() -> Path:
    """<data_dir>/state/secrets: beside the approvals db (<data_dir>/state/tasks.db)."""
    from orchestra_cli.settings import data_dir
    return Path(data_dir()) / "state" / "secrets"


def _mkdir_private(p: Path) -> None:
    """A real 0700 directory owned by this user, or a refusal. A symlink at any level of the secrets tree (the root
    or a seat dir) is never followed: it could point the value into a synced or shared folder."""
    p.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.mkdir(p, 0o700)
    except FileExistsError:
        pass
    st = os.lstat(p)
    if not _stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid():
        raise SecretError(500, "store_failed", "secrets dir is not a real directory of this user")
    os.chmod(p, 0o700)


def _real_dir(p: Path) -> bool:
    """A real directory of this user (lstat: a symlink to one is not)."""
    try:
        st = os.lstat(p)
    except FileNotFoundError:
        return False
    return _stat.S_ISDIR(st.st_mode) and st.st_uid == os.getuid()


def seat_dir(seat: str) -> Path:
    if not SEAT_RE.match(seat or ""):
        raise SecretError(400, "bad_seat")
    root = secrets_root()
    _mkdir_private(root)
    d = root / seat
    _mkdir_private(d)
    return d


def field_file(name: str, field: str, fields: list[str]) -> str:
    """The file a field lands in: NAME for a one-field form, NAME_FIELD for each field of a multi-field one."""
    return name if fields == ["value"] else f"{name}_{field.upper()}"


def _fp_key() -> bytes:
    root = secrets_root()
    _mkdir_private(root)
    p = root / ".fp_key"
    try:
        fd = os.open(p, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        _write_private(p, _secrets.token_bytes(32))
        fd = os.open(p, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as f:
        return f.read()


def fingerprint(value: bytes) -> str:
    return hmac.new(_fp_key(), value, hashlib.sha256).hexdigest()[:12]


def _write_private(path: Path, data: bytes) -> None:
    """temp (O_EXCL|O_NOFOLLOW, 0600) + fsync + rename. A symlink AT the target is refused, never followed."""
    if path.is_symlink():
        raise SecretError(500, "store_failed", "target is a symlink")
    tmp = path.with_name(f".{path.name}.tmp-{os.getpid()}-{_secrets.token_hex(4)}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        try:
            os.write(fd, data)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)          # never leave part of a value behind (disk full, a failed rename)
        raise


def audit(event: dict) -> None:
    root = secrets_root()
    _mkdir_private(root)
    p = root / "audit.jsonl"
    fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "a") as f:
        f.write(json.dumps({"ts": _now().isoformat(), **event}, sort_keys=True) + "\n")
    os.chmod(p, 0o600)


@contextmanager
def _lock(wait_s: float | None = None):
    """The store's lock. wait_s bounds the wait (a submit: the API answers within its timeout); None waits."""
    root = secrets_root()
    _mkdir_private(root)
    fd = os.open(root / ".lock", os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        if wait_s is None:
            fcntl.flock(fd, fcntl.LOCK_EX)
        else:
            deadline = time.monotonic() + wait_s
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise SecretError(500, "busy", "another store is running: try again")
                    time.sleep(0.05)
        yield
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


# A submit run by the API is killed with SIGTERM on its timeout. SIGTERM is held for the whole locked store (files,
# audit line, answer, or the full rollback of all three), so a kill never lands between two of its steps. Delivered
# after the store, it is ignored once the card is answered; anywhere else nothing has been written, so it exits.
_TERM = {"armed": False, "committed": False}


def _on_term(_signum, _frame):
    if _TERM["armed"] and not _TERM["committed"]:
        raise SystemExit(143)


def _store():
    from approval_schema import ApprovalStore
    return ApprovalStore(db_path=os.environ.get("APPROVAL_DB_PATH") or None)


def spec_of(row: dict | None) -> dict | None:
    """The form spec of a secret_form card, or None for any other card."""
    if not row or row.get("kind") != KIND:
        return None
    try:
        menu = json.loads(row.get("menu") or "{}")
    except (TypeError, ValueError):
        return None
    spec = menu.get("secret") if isinstance(menu, dict) else None
    return spec if isinstance(spec, dict) else None


# ---------------------------------------------------------------------------------------------------- request

def request(seat: str, name: str, kind: str, label: str, purpose: str, fields: list[str] | None = None,
            store=None, now: datetime | None = None, link: dict | None = None) -> str:
    """File (or give back) the secure form for seat + name. `link` {url, label}: one button on the form (a sign-in
    page the code comes from), stored and served at menu.secret.link. A URL longer than 60 characters in the label
    or purpose is moved into it (card_link.guard_text) and the text says "(link below)"."""
    import card_link
    fields = fields or ["value"]
    if not SEAT_RE.match(seat or ""):
        raise SecretError(400, "bad_seat")
    if not NAME_RE.match(name or ""):
        raise SecretError(400, "bad_name", "NAME is UPPER_SNAKE, 2-64 characters")
    if kind not in SECRET_KINDS:
        raise SecretError(400, "bad_kind", "one of " + "|".join(SECRET_KINDS))
    if not (1 <= len(fields) <= MAX_FIELDS) or len(set(fields)) != len(fields) \
            or not all(FIELD_RE.match(f) for f in fields):
        raise SecretError(400, "bad_fields", f"1-{MAX_FIELDS} distinct lower_snake field names")
    label, purpose = (label or "").strip(), (purpose or "").strip()
    if not label:
        raise SecretError(400, "bad_label")
    try:
        if link is not None:
            link = card_link.validate(link.get("url") if isinstance(link, dict) else None,
                                      link.get("label") if isinstance(link, dict) else None)
        texts, link = card_link.guard_text({"label": label, "purpose": purpose}, link,
                                           {"label": "--label", "purpose": "--purpose"})
    except card_link.LinkError as e:
        raise SecretError(400, "bad_link", str(e))
    label, purpose = texts["label"], texts["purpose"]
    expires = (now or _now()) + FORM_TTL
    spec = {"name": name, "kind": kind, "fields": fields, "purpose": purpose, "seat": seat,
            "expires_at": expires.isoformat(), "digits": kind in DIGIT_KINDS}
    if link is not None:
        spec["link"] = link
    store = store or _store()
    # One open form per seat and NAME: asking again while one is pending gives that card. Once it is stored or
    # cancelled, a new ask is a new form (a rotation), so each card's op_key carries its own stamp: the store's
    # re-card guard would otherwise hand back the answered card for 15 minutes.
    base = f"secret:{seat}:{name}"
    esc = base.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    c = store._conn()
    try:
        rows = [dict(r) for r in c.execute(
            "SELECT * FROM approval_requests WHERE kind=? AND status='pending' AND from_agent=? "
            "AND op_key LIKE ? ESCAPE '\\' ORDER BY created_at DESC", [KIND, seat, esc + ":%"]).fetchall()]
    finally:
        c.close()
    for old in rows:
        was = spec_of(old) or {}
        try:
            live = (now or _now()) <= datetime.fromisoformat(was["expires_at"])
        except (KeyError, ValueError):
            live = False
        if live and was.get("kind") == kind and list(was.get("fields") or []) == fields \
                and was.get("link") == spec.get("link"):
            return old["id"]
        # An expired form, or one for another kind, other fields or another link (a fresh sign-in URL), is
        # withdrawn and a new one asked.
        store.retire(old["id"], seat, "expired after 24 h without a value" if not live
                     else "replaced by a new ask for the same name")
    rid = store.create(
        from_agent=seat, question=label, worker_kind="pane",
        op_key=f"{base}:{_secrets.token_hex(4)}", options=["Enter it in the secure form"],
        summary=_summary(purpose, name, expires), kind=KIND, menu={"secret": spec}, feature="secure form")
    return rid


def _summary(purpose: str, name: str, expires: datetime) -> str:
    """A form card's summary: its purpose, then the fixed lines (where the value goes, until when)."""
    return (f"{purpose}\n\n" if purpose else "") + f"Stored as {name}. Type it in the secure form on the " \
        f"dashboard; it never goes into the chat. Open until {expires.strftime('%Y-%m-%d %H:%M')} UTC."


def amend_purpose(card_id: str, caller: str, purpose: str, store=None) -> None:
    """Rewrite the purpose of a PENDING form in place (approval.py patch --summary on a secret_form card): the
    purpose is held twice, in menu.secret.purpose and at the head of the summary, and both change together; the
    name, fields, kind, link and expiry never change. Only the author, its current generation or gm (the patch
    circle). The link guard runs as on request, and a patch never adds or changes a link. Silent (no push).
    The write is a compare-and-set on the menu read, so a form answered or reshaped meanwhile is left alone."""
    import card_link
    import seat_identity
    store = store or _store()
    row = store.get(card_id)
    spec = spec_of(row)
    if spec is None:
        raise SecretError(404, "not_a_form")
    if row.get("status") != "pending":
        raise SecretError(409, "not_pending", f"the form is {row.get('status')}; a form no longer pending never changes")
    ok, why = seat_identity.may_patch(seat_identity.registry_beside(store.db_path), caller, row.get("from_agent"))
    if not ok:
        raise SecretError(403, "not_author", why or "")
    try:
        expires = datetime.fromisoformat(spec["expires_at"])
        name = spec["name"]
    except (KeyError, TypeError, ValueError):
        raise SecretError(409, "bad_spec", "the form's spec has no name or expiry; ask again instead")
    if _now() > expires:
        raise SecretError(409, "expired", "the form is past its expiry (the sweep retires it); ask again instead")
    purpose = (purpose or "").strip()
    link = spec.get("link")
    try:
        texts, got = card_link.guard_text({"purpose": purpose}, link, {"purpose": "--summary"})
    except card_link.LinkError as e:
        raise SecretError(400, "bad_link", str(e))
    if got != link:
        raise SecretError(400, "bad_link", "a patch never adds or changes the form's link: take the long URL out "
                                           "of the text, or ask again with --link-url")
    purpose = texts["purpose"]
    menu = json.loads(row.get("menu") or "{}")
    menu["secret"] = dict(spec, purpose=purpose)
    c = store._conn()
    try:
        res = c.execute("UPDATE approval_requests SET summary=?, menu=? WHERE id=? AND status='pending' AND kind=? "
                        "AND menu=?", [_summary(purpose, name, expires), json.dumps(menu), card_id, KIND,
                                       row.get("menu")])
        c.commit()
    finally:
        c.close()
    if res.rowcount != 1:
        raise SecretError(409, "changed", "the form was answered or changed while it was read; read it again")


# ---------------------------------------------------------------------------------------------------- submit

def _resume(card_id: str, store) -> None:
    """Tell the asking seat (the standard card resume). The value is stored and the card answered whatever happens."""
    try:
        import approval_resume
        approval_resume.fire_resume(store.get(card_id), store)
    except Exception as e:  # noqa: BLE001 - the value is stored and the card answered; the resume retries
        print(f"[secret_store] resume deferred for {card_id}: {type(e).__name__}", file=sys.stderr)


def _store_locked(store, card_id: str, seat: str, name: str, want: list[str], values: dict, spec: dict, otp: bool,
                  submitted_by: str, surface: str = "web", device: str | None = None, answer: str = "secret_stored",
                  text_fn=None) -> str:
    """Files, audit line and answer under the lock, or the full rollback of all three. Returns the fingerprint.
    `answer` and `text_fn(fp)` (the answer text the seat is resumed with) default to the secure form's."""
    d = seat_dir(seat)
    written, moved, parked, audited = [], [], [], False
    attempt = _secrets.token_hex(8)            # the rollback cancels THIS attempt's line, not a later resubmit's
    kinds = _file_kinds()
    try:
        for f in want:
            target = d / field_file(name, f, want)
            prev = target.with_name(target.name + ".prev")
            if target.is_symlink() or prev.is_symlink():
                raise SecretError(500, "store_failed", "target is a symlink")
            if prev.exists():              # the older .prev waits aside until this store succeeds
                aside = prev.with_name(f".{prev.name}.aside-{_secrets.token_hex(4)}")
                os.replace(prev, aside)
                parked.append((aside, prev))
            if target.exists():
                os.replace(target, prev)
                moved.append((prev, target))
            _write_private(target, values[f])
            written.append(target)
        fp = fingerprint(b"\0".join(values[f] for f in want))
        # Audited BEFORE the card is answered and inside the rollback: no audit line, no stored value. A one-time
        # code's kind is read back from this line, so a value without it would outlive its 10 minutes. Marked first:
        # a rolled_back line for an attempt whose stored line never landed cancels nothing.
        audited = True
        audit({"event": "stored", "seat": seat, "name": name, "kind": spec.get("kind"), "card_id": card_id,
               "attempt": attempt, "fields": want, "bytes": [len(values[f]) for f in want], "fp": fp,
               "submitted_by": submitted_by, "surface": surface})
        text = text_fn(fp) if text_fn is not None else (
            f"stored as {name} (fp {fp}): read it with scripts/secret_read.py {name}"
            f"{' --field <f>' if want != ['value'] else ''}; never echo, commit or mail it")
        applied = store.record_answer(card_id, answer, text, surface=surface,
                                      answered_by="operator", device=device, secret_stored=True)
        if not applied:
            raise SecretError(409, "not_pending")
        _TERM["committed"] = True
    except BaseException:
        if audited:                        # the "stored" line no longer holds: the kind lookups skip it
            try:
                audit({"event": "rolled_back", "seat": seat, "name": name, "card_id": card_id, "attempt": attempt})
            except Exception:  # noqa: BLE001 - the files still roll back
                pass
        for t in written:
            try:
                t.unlink()
            except OSError:
                pass
        for prev, target in moved:
            try:
                os.replace(prev, target)
            except OSError:
                pass
        for aside, prev in parked:
            try:
                os.replace(aside, prev)
            except OSError:
                pass
        raise
    for aside, _prev in parked:
        aside.unlink(missing_ok=True)
    for prev, target in moved:             # a one-time code is worth nothing once replaced: keep no copy of it
        if otp or kinds.get((seat, target.name)) in ONE_TIME_KINDS:
            prev.unlink(missing_ok=True)
    return fp


def submit(card_id: str, fields: dict, submitted_by: str = "operator", store=None, now: datetime | None = None,
           resume=True, surface: str = "web", device: str | None = None) -> dict:
    """Store the values of one secret_form card and mark it answered. Returns {name, stored, bytes, fp}.
    `surface` and `device` are provenance stamped by the caller's edge (the API: web; the gateway: the app and the
    device it resolved). Raises SecretError; no error message ever carries a value."""
    store = store or _store()
    row = store.get(card_id)
    spec = spec_of(row)
    if spec is None:
        raise SecretError(404, "not_found")
    if row.get("status") != "pending":
        raise SecretError(409, "not_pending")
    try:
        if (now or _now()) > datetime.fromisoformat(spec["expires_at"]):
            raise SecretError(410, "expired")
    except (KeyError, ValueError):
        raise SecretError(410, "expired")
    want = list(spec.get("fields") or ["value"])
    if not isinstance(fields, dict) or sorted(fields) != sorted(want):
        raise SecretError(400, "bad_fields", "send exactly: " + ",".join(want))
    values = {}
    for f in want:
        v = fields[f]
        if not isinstance(v, str):
            raise SecretError(400, "bad_fields", f"{f}: a string")
        b = v.encode("utf-8")
        if not (1 <= len(b) <= MAX_VALUE_BYTES):
            raise SecretError(400, "bad_fields", f"{f}: 1..{MAX_VALUE_BYTES} bytes")
        values[f] = b
    seat, name = spec.get("seat"), spec.get("name")
    # The spec is read back from the card: re-check it, so a hand-written row can never aim a value at another path.
    if not (isinstance(name, str) and NAME_RE.match(name) and isinstance(seat, str) and SEAT_RE.match(seat)
            and seat == row.get("from_agent") and all(isinstance(f, str) and FIELD_RE.match(f) for f in want)
            and 1 <= len(want) <= MAX_FIELDS and len(set(want)) == len(want)):
        raise SecretError(404, "not_found")
    otp = spec.get("kind") in ONE_TIME_KINDS
    held = _TERM["armed"]
    with _lock(SUBMIT_LOCK_WAIT_S):
        if held:
            signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM})
        try:
            fp = _store_locked(store, card_id, seat, name, want, values, spec, otp, submitted_by, surface, device)
        finally:
            if held:                       # a SIGTERM held during the store is delivered here
                signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGTERM})
    if resume:
        _resume(card_id, store)
    return {"name": name, "stored": [field_file(name, f, want) for f in want],
            "bytes": [len(values[f]) for f in want], "fp": fp}


def store_connected(card_id: str, value_json: str, surface: str = "connect", store=None, resume: bool = True) -> dict:
    """One-button Connect: store a provider's refresh token for one `connect` card and answer it, exactly as a secure
    form's submit does (_store_locked: the file, the .prev move, the audit line and the answer land together or roll
    back together). The value is the JSON {refresh_token, client_ref, scopes, account, hd, obtained_at, provider},
    stored as <seat>/<NAME> under kind oauth_refresh, where seat and NAME come from the card. Returns {name, fp}.
    Raises SecretError; no message ever carries the value."""
    import connect_card
    store = store or _store()
    row = store.get(card_id)
    spec = connect_card.spec_of(row)
    if spec is None:
        raise SecretError(404, "not_found")
    if row.get("status") != "pending":
        raise SecretError(409, "not_pending")
    try:
        value = json.loads(value_json) if isinstance(value_json, str) else None
    except ValueError:
        value = None
    if not (isinstance(value, dict) and isinstance(value.get("refresh_token"), str) and value["refresh_token"]):
        raise SecretError(400, "bad_value")
    b = value_json.encode("utf-8")
    if len(b) > MAX_VALUE_BYTES:
        raise SecretError(400, "bad_value")
    seat, name = spec["seat"], spec["name"]
    masked = connect_card.mask_account(value.get("account")) or "?"
    label = {"google": "Google"}.get(spec["provider"], spec["provider"])

    def text(fp):
        return (f"connected {label} as {name} (fp {fp}, account {masked}): get an access token with "
                f"scripts/connect_token.py {name}; the refresh token itself is never read, echoed or mailed")
    with _lock(SUBMIT_LOCK_WAIT_S):
        fp = _store_locked(store, card_id, seat, name, ["value"], {"value": b}, {"kind": OAUTH_KIND}, False,
                           "connect", surface, None, answer="connected", text_fn=text)
    if resume:
        _resume(card_id, store)
    return {"name": name, "fp": fp, "seat": seat}


# ---------------------------------------------------------------------------------------------------- read

def _audit_lines() -> list[dict]:
    """Every audit line as a dict, oldest first (one read of the file; a caller that needs several views of it reads
    it once and passes the lines on)."""
    out = []
    try:
        with open(secrets_root() / "audit.jsonl", encoding="utf-8") as f:
            for line in f:
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                if isinstance(e, dict):
                    out.append(e)
    except FileNotFoundError:
        pass
    return out


def _stored_events(lines: list[dict] | None = None) -> list[dict]:
    """The audit's "stored" lines, oldest first, less any store that was rolled back after it was audited."""
    stored, rolled = [], set()
    for e in (_audit_lines() if lines is None else lines):
        if e.get("event") == "stored":
            stored.append(e)
        elif e.get("event") == "rolled_back" and e.get("attempt"):
            rolled.add(e["attempt"])
    return [e for e in stored if e.get("attempt") not in rolled]


def _file_kinds(stored: list[dict] | None = None) -> dict:
    """(seat, file name) -> the kind of the LATEST store that wrote that file. Keyed by file, not form NAME: a
    multi-field form GHL with field code writes the same file as a one-field form named GHL_CODE."""
    kinds = {}
    for e in (_stored_events() if stored is None else stored):
        fields = e.get("fields") or ["value"]
        if not (isinstance(e.get("seat"), str) and isinstance(e.get("name"), str) and isinstance(fields, list)):
            continue
        for fn in fields:
            if isinstance(fn, str):
                kinds[(e["seat"], field_file(e["name"], fn, fields))] = e.get("kind")
    return kinds


def read(seat: str, name: str, field: str | None = None, once: bool | None = None,
         now: float | None = None) -> str:
    """The value for an agent, in-process. A one-time code (kind otp or code) is deleted on its first read and refused
    (and deleted) once it is older than 10 minutes. A Connect refresh token (kind oauth_refresh) is refused: get an
    access token with connect_token.py. Audited without the value."""
    _read_checks(seat, name, field)        # before the lock: a read never creates the secrets tree
    with _lock():                          # the kind and the file are read together: no store can land between
        return _read_nolock(seat, name, field, once, now)


def _read_checks(seat: str, name: str, field: str | None) -> Path:
    if not NAME_RE.match(name or "") or (field is not None and not FIELD_RE.match(field)):
        raise SecretError(400, "bad_name")
    if not SEAT_RE.match(seat or ""):
        raise SecretError(400, "bad_seat")
    d = secrets_root() / seat
    for level in (secrets_root(), d):
        try:
            st = os.lstat(level)
        except FileNotFoundError:
            raise SecretError(404, "not_found")
        if not _stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid():
            raise SecretError(500, "symlink_refused")
    return d


def _read_nolock(seat: str, name: str, field: str | None = None, once: bool | None = None,
                 now: float | None = None, allow_oauth: bool = False, kinds: dict | None = None) -> str:
    """read() for a caller that already holds the store lock. allow_oauth: oauth_tokens.py only. kinds: a
    _file_kinds() map the caller already built under this lock (no second read of the audit)."""
    d = _read_checks(seat, name, field)
    fname = name if field is None else f"{name}_{field.upper()}"
    p = d / fname
    kind = (_file_kinds() if kinds is None else kinds).get((seat, fname))
    if kind == OAUTH_KIND and not allow_oauth:
        audit({"event": "read_refused", "seat": seat, "name": fname, "kind": OAUTH_KIND})
        raise SecretError(403, "oauth_refresh_refused",
                          f"a Connect refresh token is never read raw: scripts/connect_token.py {fname}")
    otp = kind in ONE_TIME_KINDS
    once = otp if once is None else once
    try:
        fd = os.open(p, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        raise SecretError(404, "not_found")
    except OSError as e:
        if e.errno == errno.ELOOP:
            raise SecretError(500, "symlink_refused")
        raise
    with os.fdopen(fd, "rb") as f:
        st = os.fstat(f.fileno())
        data = f.read()
    if otp and (now or time.time()) - st.st_mtime > OTP_TTL_S:
        p.unlink(missing_ok=True)
        audit({"event": "expired_otp", "seat": seat, "name": fname})
        raise SecretError(410, "expired")
    if once:
        p.unlink(missing_ok=True)
    if not allow_oauth:                    # oauth_tokens audits its own token_refreshed line
        audit({"event": "read", "seat": seat, "name": fname, "fp": fingerprint(data), "once": bool(once)})
    return data.decode("utf-8")


# ---------------------------------------------------------------------------------------------------- sweep

def sweep(store=None, now: datetime | None = None) -> dict:
    """Retire pending forms past their expiry; delete one-time codes older than 10 minutes."""
    store = store or _store()
    now = now or _now()
    retired, deleted = [], []
    c = store._conn()
    try:
        rows = [dict(r) for r in c.execute(
            "SELECT * FROM approval_requests WHERE kind=? AND status='pending'", [KIND]).fetchall()]
    finally:
        c.close()
    for row in rows:
        spec = spec_of(row)
        if spec is None:
            continue
        try:
            past = now > datetime.fromisoformat(spec["expires_at"])
        except (KeyError, ValueError):
            past = True
        if past:
            ok, _ = store.retire(row["id"], spec.get("seat") or row.get("from_agent"),
                                 "expired after 24 h without a value: ask again if it is still needed")
            if ok:
                retired.append(row["id"])
    try:                                   # Connect cards past their expiry (connect_card.py) go the same way
        import connect_card
        retired += connect_card.sweep(store, now)
    except Exception as e:  # noqa: BLE001 - the form sweep stands on its own
        print(f"[secret_store] connect sweep skipped: {type(e).__name__}", file=sys.stderr)
    try:                                   # revokes the provider did not confirm are retried, deleted on success
        import oauth_tokens
        oauth_tokens.retry_pending_revokes()
    except Exception as e:  # noqa: BLE001 - the form sweep stands on its own
        print(f"[secret_store] revoke retry skipped: {type(e).__name__}", file=sys.stderr)
    root = secrets_root()
    if not _real_dir(root):                # a symlinked root is never followed, not even to delete
        return {"retired": retired, "deleted": deleted}
    with _lock():                          # under the store's lock: a new value never lands between check and unlink
        otp_names = [k for k, kind in _file_kinds().items() if kind in ONE_TIME_KINDS]
        for seat, fname in sorted(otp_names):
            p = root / seat / fname
            if not (SEAT_RE.match(seat or "") and _real_dir(root / seat)):
                continue                   # nor a symlinked seat dir
            try:
                if not p.is_symlink() and time.time() - p.stat().st_mtime > OTP_TTL_S:
                    p.unlink()
                    deleted.append(f"{seat}/{fname}")
                    audit({"event": "expired_otp", "seat": seat, "name": fname})
            except FileNotFoundError:
                pass
    return {"retired": retired, "deleted": deleted}


# ---------------------------------------------------------------------------------------------------- CLI

def _device_arg(v: str) -> str:
    if not DEVICE_RE.match(v or ""):
        raise argparse.ArgumentTypeError("bad device")
    return v


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="secret_store.py")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("submit", help="store a form's values: JSON {\"fields\": {...}} on STDIN")
    s.add_argument("--card", required=True)
    s.add_argument("--by", default="operator")
    s.add_argument("--surface", choices=SUBMIT_SURFACES, default="web")
    s.add_argument("--device", type=_device_arg, default=None)
    sub.add_parser("sweep")
    args = ap.parse_args(argv)
    if args.cmd == "sweep":
        print(json.dumps(sweep()))
        return 0
    _TERM["armed"], _TERM["committed"] = True, False
    signal.signal(signal.SIGTERM, _on_term)
    try:
        raw = sys.stdin.read(4 * MAX_FIELDS * MAX_VALUE_BYTES + 4096)
        try:
            body = json.loads(raw)
        except ValueError:
            raise SecretError(400, "bad_body")
        fields = body.get("fields") if isinstance(body, dict) else None
        store = _store()
        out = submit(args.card, fields, submitted_by=args.by, store=store, resume=False, surface=args.surface,
                     device=args.device)
    except SecretError as e:
        print(json.dumps({"ok": False, "status": e.status, "error": e.code, "id": args.card,
                          **({"detail": e.detail} if e.detail else {})}))
        return 2
    except Exception as e:  # noqa: BLE001 - never echo an exception text: it could quote input
        print(json.dumps({"ok": False, "status": 500, "error": "store_failed", "id": args.card,
                          "detail": type(e).__name__}))
        return 2
    # The API answers the form on this line; the resume (a db write, maybe a pane inject) runs after it, so a slow
    # resume never turns a stored value into a timeout.
    print(json.dumps({"ok": True, "status": 200, "id": args.card, **out}), flush=True)
    _resume(args.card, store)
    return 0


if __name__ == "__main__":
    sys.exit(main())
