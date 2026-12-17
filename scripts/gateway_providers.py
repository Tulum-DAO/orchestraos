"""Gateway providers: OpenAI-compatible API-key endpoints with a daily free quota, a provider class beside the
subscription logins (config/providers.json). Plumbing only: nothing here sends a request or routes a seat.

Two files, both strict:
  config/gateway-providers.json            the shipped CATALOG: each provider's endpoint, status, mark, and its free-tier
                                           models with their quota metadata (daily tokens, the 00:00Z reset, per-request
                                           caps in and out, when the free listing ends, and promotional: true).
  <data dir>/state/gateway-accounts.json   this install's ACCOUNTS: N per provider, each {provider, account_id, label,
                                           key_ref: {seat, name}, status}. key_ref names a secret stored through the
                                           secure form (scripts/secret_request.py --kind api_key); the value is never
                                           in this file and this module never reads it.

An account is "enrolled" when its key file exists (checked without opening it), else "not enrolled". A provider
held in the catalog (status "held") takes no accounts. A refusal names every problem at once, in plain words.

  python3 scripts/gateway_providers.py list [--json]     (also: orchestra gateway list)
  python3 scripts/gateway_providers.py check [--json]    exit 1 when the catalog or the accounts file is refused
"""
from __future__ import annotations

import json
import os
import re
import stat as _stat
import sys
import xml.etree.ElementTree as ET
from datetime import date
from pathlib import Path
from urllib.parse import urlparse

# The ONE data-dir default is orchestra_cli.settings.data_dir; orchestra_cli lives in this file's checkout,
# appended (never prepended) so nothing already on the path is shadowed.
if os.path.dirname(os.path.dirname(os.path.abspath(__file__))) not in sys.path:
    sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from orchestra_cli.settings import data_dir as _data_dir  # noqa: E402

REPO = Path(__file__).resolve().parent.parent
CATALOG_PATH = REPO / "config" / "gateway-providers.json"
ACCOUNTS_FILE = "state/gateway-accounts.json"

PROVIDER_STATUSES = ("open", "held")
ACCOUNT_STATUSES = ("active", "disabled")
RESETS = ("00:00Z",)                         # every free tier we carry resets at midnight UTC
ID_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,39}")
MODEL_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}")
ACCOUNT_ID_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,39}")
# the secure form's own rules (scripts/secret_store.py NAME_RE / SEAT_RE). Every pattern here is used with
# fullmatch: a trailing newline is never part of an id.
KEY_NAME_RE = re.compile(r"[A-Z][A-Z0-9_]{1,63}")
SEAT_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
MAX_TOKENS = 10 ** 12                        # far above any real quota or cap; keeps a typo'd 400-digit number out
LABEL_MAX = 80
SOURCE_MAX = 200

_CATALOG_KEYS = {"$note", "providers"}
_PROVIDER_REQ = {"id", "label", "status", "base_url", "logo_svg", "logo_source", "models"}
_PROVIDER_OPT = {"docs_url", "checked"}
_MODEL_REQ = {"id", "label", "daily_tokens", "reset", "max_in", "max_out", "listing_expires", "promotional", "logo_svg",
              "logo_source"}
_ACCOUNTS_KEYS = {"accounts"}
_ACCOUNT_REQ = {"provider", "account_id", "label", "key_ref", "status"}
_KEY_REF_REQ = {"seat", "name"}


class GatewayConfigError(ValueError):
    """The catalog or the accounts file was refused; .problems lists every reason."""

    def __init__(self, where: str, problems: list[str]):
        super().__init__(f"{where}: " + "; ".join(problems))
        self.where, self.problems = where, problems


# What a mark may contain: plain shapes, gradients and clips, nothing that runs or reaches outside the file. Checked
# on the parsed tree (an allowlist), not by pattern: the browser's HTML parser accepts forms no regex anticipates.
MARK_TAGS = {"svg", "g", "path", "circle", "ellipse", "rect", "line", "polyline", "polygon", "title", "desc", "defs",
             "linearGradient", "radialGradient", "stop", "clipPath", "mask"}
MARK_ATTRS = {"viewBox", "width", "height", "fill", "fill-opacity", "fill-rule", "stroke", "stroke-width",
              "stroke-linecap", "stroke-linejoin", "stroke-miterlimit", "stroke-opacity", "stroke-dasharray",
              "clip-rule", "opacity", "d", "cx", "cy", "r", "rx", "ry", "x", "y", "x1", "y1", "x2", "y2", "fx", "fy",
              "points", "transform", "id", "offset", "stop-color", "stop-opacity", "gradientUnits",
              "gradientTransform", "spreadMethod", "clip-path", "mask", "maskUnits", "clipPathUnits"}
_SVG_NS = "{http://www.w3.org/2000/svg}"
_SAFE_VALUE = re.compile(r"[^<>\"'`\\]*")
_URL_REF = re.compile(r"url\(\s*#[A-Za-z][\w.-]*\s*\)")


def mark_problem(svg) -> str | None:
    """Why a mark can't be drawn inline, or None. A mark is a self-contained SVG made only of MARK_TAGS and
    MARK_ATTRS: no script, no event handler, no style, no link, no outside reference (it is committed once and
    drawn from the file, never fetched at run time). A url() may only point inside the mark (url(#id))."""
    if not isinstance(svg, str) or not svg.lstrip().startswith("<svg") or not svg.rstrip().endswith("</svg>"):
        return "is not an inline <svg>...</svg>"
    if len(svg) > 65536:
        return "is larger than 64 KB"
    if "<!" in svg or "<?" in svg or "&" in svg:
        return "carries markup declarations, comments or entities"
    try:
        root = ET.fromstring(svg)
    except (ET.ParseError, ValueError):     # ValueError: a lone surrogate cannot be encoded for the parser
        return "is not well-formed XML"
    for el in root.iter():
        tag = el.tag[len(_SVG_NS):] if el.tag.startswith(_SVG_NS) else el.tag
        if tag not in MARK_TAGS:                     # another namespace keeps its {ns} prefix: never listed
            return f"uses <{tag}>, which a mark may not"
        for name, value in el.attrib.items():
            if name not in MARK_ATTRS:
                return f"uses the attribute {name}, which a mark may not"
            low = value.lower()
            if not _SAFE_VALUE.fullmatch(value) or "javascript:" in low or "data:" in low:
                return f"has an unsafe {name} value"
            if "url(" in low and _URL_REF.sub("", value).lower().count("url(") > 0:
                return "references something outside itself"
    return None


def _https_url(v) -> bool:
    """An https URL with a host, no credentials, no query or fragment, a numeric port if any, and no whitespace or
    control character anywhere (urlparse silently drops some of them)."""
    if not isinstance(v, str) or len(v) > 300 or not v.isascii() or any(ord(c) <= 0x20 or ord(c) == 0x7F for c in v):
        return False                         # ASCII only: no surrogate, C1 control or bidi mark can hide in an endpoint
    try:
        u = urlparse(v)                      # "https://[host" raises here
        u.port
    except ValueError:
        return False
    return (u.scheme == "https" and bool(u.hostname) and not u.query and not u.fragment
            and u.username is None and u.password is None)


def _printable(v: str) -> bool:
    """No control character, no lone surrogate (it cannot be printed), no bidi override (it can disguise text)."""
    return not any(ord(c) < 0x20 or 0x7F <= ord(c) < 0xA0 or 0xD800 <= ord(c) <= 0xDFFF
                   or 0x202A <= ord(c) <= 0x202E or 0x2066 <= ord(c) <= 0x2069 or c in "\u200e\u200f\u061c" for c in v)


def _label_ok(v) -> bool:
    return isinstance(v, str) and bool(v.strip()) and len(v) <= LABEL_MAX and _printable(v)


def _source_ok(v) -> bool:
    return isinstance(v, str) and bool(v.strip()) and len(v) <= SOURCE_MAX and _printable(v)


def _id_ok(rx, v) -> bool:
    return isinstance(v, str) and rx.fullmatch(v) is not None


def _iso_date(v) -> bool:
    if not isinstance(v, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", v):
        return False
    try:
        date.fromisoformat(v)
    except ValueError:
        return False
    return True


def _pos_int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and 0 < v <= MAX_TOKENS


_FIELD_NAME = re.compile(r"[A-Za-z0-9_$-]{1,40}")


def _fields(obj: dict, req: set, opt: set, where: str, out: list[str]) -> None:
    for k in sorted(set(obj) - req - opt):
        # a field name is echoed only when it looks like one (a pasted value used as a key is not printed back)
        out.append(f"{where}: unknown field '{k}'" if _FIELD_NAME.fullmatch(k) else f"{where}: an unknown field")
    for k in sorted(req - set(obj)):
        out.append(f"{where}: missing '{k}'")


def validate_catalog(cat) -> list[str]:
    """Every problem with a catalog, in plain words; [] when it is accepted."""
    p: list[str] = []
    if not isinstance(cat, dict):
        return ["the catalog is not a JSON object"]
    _fields(cat, {"providers"}, _CATALOG_KEYS - {"providers"}, "catalog", p)
    provs = cat.get("providers")
    if not isinstance(provs, list):
        return p + ["catalog: 'providers' is not a list"]
    seen: set = set()
    for i, pr in enumerate(provs):
        if not isinstance(pr, dict):
            p.append(f"provider {i}: not an object")
            continue
        pid = pr.get("id")
        w = f"provider {pid}" if _id_ok(ID_RE, pid) else f"provider {i}"     # a refused value is never echoed
        _fields(pr, _PROVIDER_REQ, _PROVIDER_OPT, w, p)
        if not _id_ok(ID_RE, pid):
            p.append(f"{w}: id must be 1-40 lowercase letters, digits or '-'")
        elif pid in seen:
            p.append(f"{w}: listed twice")
        else:
            seen.add(pid)
        if not _label_ok(pr.get("label")):
            p.append(f"{w}: label must be 1-{LABEL_MAX} printable characters")
        if pr.get("status") not in PROVIDER_STATUSES:
            p.append(f"{w}: status must be open or held")
        if "base_url" in pr and not _https_url(pr["base_url"]):
            p.append(f"{w}: base_url must be an https URL with no query")
        if "docs_url" in pr and not _https_url(pr["docs_url"]):
            p.append(f"{w}: docs_url must be an https URL with no query")
        if "checked" in pr and not _iso_date(pr["checked"]):
            p.append(f"{w}: checked must be a YYYY-MM-DD date")
        if "logo_svg" in pr and (why := mark_problem(pr["logo_svg"])):
            p.append(f"{w}: logo_svg {why}")
        if "logo_source" in pr and not _source_ok(pr["logo_source"]):
            p.append(f"{w}: logo_source must say where the mark came from and its licence (1-{SOURCE_MAX} characters)")
        models = pr.get("models")
        if "models" in pr and not isinstance(models, list):
            p.append(f"{w}: models is not a list")
            continue
        if pr.get("status") == "open" and not models:
            p.append(f"{w}: an open provider needs at least one model")
        mseen: set = set()
        for j, m in enumerate(models or []):
            if not isinstance(m, dict):
                p.append(f"{w} model {j}: not an object")
                continue
            mid = m.get("id")
            mw = f"{w} model {mid}" if _id_ok(MODEL_ID_RE, mid) else f"{w} model {j}"
            _fields(m, _MODEL_REQ, set(), mw, p)
            if not _id_ok(MODEL_ID_RE, mid):
                p.append(f"{mw}: id is not a model id")
            elif mid in mseen:
                p.append(f"{mw}: listed twice")
            else:
                mseen.add(mid)
            if not _label_ok(m.get("label")):
                p.append(f"{mw}: label must be 1-{LABEL_MAX} printable characters")
            for k in ("daily_tokens", "max_in", "max_out"):
                if k in m and not _pos_int(m[k]):
                    p.append(f"{mw}: {k} must be a whole number from 1 to {MAX_TOKENS}")
            if "reset" in m and m["reset"] not in RESETS:
                p.append(f"{mw}: reset must be 00:00Z")
            if "listing_expires" in m and m["listing_expires"] is not None and not _iso_date(m["listing_expires"]):
                p.append(f"{mw}: listing_expires must be a YYYY-MM-DD date or null")
            if "promotional" in m and m["promotional"] is not True:
                p.append(f"{mw}: promotional must be true (free capacity is never guaranteed)")
            if "logo_svg" in m and (why := mark_problem(m["logo_svg"])):
                p.append(f"{mw}: logo_svg {why}")
            if "logo_source" in m and not _source_ok(m["logo_source"]):
                p.append(f"{mw}: logo_source must say where the mark came from and its licence (1-{SOURCE_MAX} characters)")
    return p


def validate_accounts(acc, catalog: dict) -> list[str]:
    """Every problem with an accounts file against the catalog, in plain words; [] when it is accepted."""
    p: list[str] = []
    if not isinstance(acc, dict):
        return ["the accounts file is not a JSON object"]
    _fields(acc, _ACCOUNTS_KEYS, set(), "accounts file", p)
    rows = acc.get("accounts")
    if not isinstance(rows, list):
        return p + ["accounts file: 'accounts' is not a list"]
    provs = {pr.get("id"): pr for pr in catalog.get("providers", []) if isinstance(pr, dict)}
    seen: set = set()
    keys: dict = {}
    for i, a in enumerate(rows):
        if not isinstance(a, dict):
            p.append(f"account {i}: not an object")
            continue
        pid, aid = a.get("provider"), a.get("account_id")
        # named by its row, plus its ids only when they are valid ids: a key pasted into a field is never echoed
        w = f"account {i}" + (f" ({pid}/{aid})" if _id_ok(ID_RE, pid) and _id_ok(ACCOUNT_ID_RE, aid) else "")
        _fields(a, _ACCOUNT_REQ, set(), w, p)
        if not (_id_ok(ID_RE, pid) and pid in provs):
            p.append(f"{w}: provider is not in the catalog")
        elif provs[pid].get("status") == "held":
            p.append(f"{w}: provider {pid} is held and takes no accounts")
        if not _id_ok(ACCOUNT_ID_RE, aid):
            p.append(f"{w}: account_id must be 1-40 lowercase letters, digits, '_' or '-'")
        elif not _id_ok(ID_RE, pid):
            pass                                     # already refused above; not hashable for the duplicate check
        elif (pid, aid) in seen:
            p.append(f"{w}: listed twice")
        else:
            seen.add((pid, aid))
        if not _label_ok(a.get("label")):
            p.append(f"{w}: label must be 1-{LABEL_MAX} printable characters")
        if a.get("status") not in ACCOUNT_STATUSES:
            p.append(f"{w}: status must be active or disabled")
        ref = a.get("key_ref")
        if "key_ref" in a:
            if not isinstance(ref, dict):
                p.append(f"{w}: key_ref must be {{seat, name}} (a secret's name, never its value)")
            else:
                _fields(ref, _KEY_REF_REQ, set(), f"{w} key_ref", p)
                seat_ok, name_ok = _id_ok(SEAT_RE, ref.get("seat")), _id_ok(KEY_NAME_RE, ref.get("name"))
                if not seat_ok:
                    p.append(f"{w}: key_ref.seat is not a seat name")
                if not name_ok:
                    p.append(f"{w}: key_ref.name must be a secret NAME (A-Z, 0-9, _)")
                if seat_ok and name_ok:
                    k = (ref["seat"], ref["name"])
                    if k in keys:
                        p.append(f"{w}: uses the same key as {keys[k]}")
                    else:
                        keys[k] = w
    return p


def load_catalog(path: Path | str | None = None) -> dict:
    path = Path(path) if path else CATALOG_PATH
    try:
        cat = json.loads(path.read_text())
    except FileNotFoundError:
        raise GatewayConfigError(str(path), ["the catalog file is missing"])
    except json.JSONDecodeError as e:
        raise GatewayConfigError(str(path), [f"not valid JSON ({e.msg}, line {e.lineno})"])
    except (OSError, UnicodeDecodeError, ValueError, RecursionError) as e:
        raise GatewayConfigError(str(path), [f"could not be read ({type(e).__name__})"])
    probs = validate_catalog(cat)
    if probs:
        raise GatewayConfigError(str(path), probs)
    return cat


def accounts_path(data_dir: str | Path | None = None) -> Path:
    return Path(data_dir if data_dir is not None else _data_dir()) / ACCOUNTS_FILE


def load_accounts(catalog: dict, data_dir: str | Path | None = None) -> list[dict]:
    """This install's accounts; [] when it has none (no file yet)."""
    path = accounts_path(data_dir)
    try:
        acc = json.loads(path.read_text())
    except FileNotFoundError:
        return []
    except json.JSONDecodeError as e:
        raise GatewayConfigError(str(path), [f"not valid JSON ({e.msg}, line {e.lineno})"])
    except (OSError, UnicodeDecodeError, ValueError, RecursionError) as e:
        raise GatewayConfigError(str(path), [f"could not be read ({type(e).__name__})"])
    probs = validate_accounts(acc, catalog)
    if probs:
        raise GatewayConfigError(str(path), probs)
    return acc["accounts"]


def key_present(key_ref: dict, data_dir: str | Path | None = None) -> bool:
    """Whether the secure form has stored this key: the file exists and is a regular file of this user, inside real
    directories (the secret store's own rule: a symlink is never followed). The value is never opened."""
    root = Path(data_dir if data_dir is not None else _data_dir()) / "state" / "secrets"
    seat, name = key_ref.get("seat", ""), key_ref.get("name", "")
    if not (_id_ok(SEAT_RE, seat) and _id_ok(KEY_NAME_RE, name)):
        return False
    for level, want_dir in ((root, True), (root / seat, True), (root / seat / name, False)):
        try:
            st = os.lstat(level)
        except OSError:
            return False
        ok = _stat.S_ISDIR(st.st_mode) if want_dir else _stat.S_ISREG(st.st_mode)
        if not ok or st.st_uid != os.getuid():
            return False
    return True


def providers_view(data_dir: str | Path | None = None, catalog: dict | None = None) -> list[dict]:
    """One row per catalog provider: its models and quota metadata, and this install's accounts, each marked
    enrolled (its key is stored and the account is active) or not. Marks are left out (the catalog carries them)."""
    cat = catalog if catalog is not None else load_catalog()
    accounts = load_accounts(cat, data_dir)
    out = []
    for pr in cat["providers"]:
        rows = []
        for a in accounts:
            if a["provider"] != pr["id"]:
                continue
            stored = key_present(a["key_ref"], data_dir)
            rows.append({"account_id": a["account_id"], "label": a["label"], "status": a["status"],
                         "key_ref": {"seat": a["key_ref"]["seat"], "name": a["key_ref"]["name"]},
                         "key_stored": stored, "enrolled": stored and a["status"] == "active"})
        n = sum(1 for r in rows if r["enrolled"])
        out.append({
            "id": pr["id"], "label": pr["label"], "status": pr["status"], "base_url": pr["base_url"],
            "enrolled_accounts": n, "enrolment": "held" if pr["status"] == "held" else ("enrolled" if n else "not enrolled"),
            "models": [{k: m[k] for k in ("id", "label", "daily_tokens", "reset", "max_in", "max_out",
                                          "listing_expires", "promotional")} for m in pr["models"]],
            "accounts": rows,
        })
    return out


def _fmt_tokens(n: int) -> str:
    return f"{n / 1_000_000:g}M" if n >= 1_000_000 else f"{n / 1000:g}K"


def render(view: list[dict]) -> str:
    if not view:
        return "no gateway providers in the catalog"
    lines = []
    for p in view:
        lines.append(f"{p['label']} ({p['id']}): {p['enrolment']}"
                     + (f", {p['enrolled_accounts']} of {len(p['accounts'])} accounts" if p["accounts"] else ", no accounts")
                     + f"  {p['base_url']}")
        for m in p["models"]:
            exp = f", free listing ends {m['listing_expires']}" if m["listing_expires"] else ""
            lines.append(f"  {m['label']} ({m['id']}): {_fmt_tokens(m['daily_tokens'])} tokens/day free, resets "
                         f"{m['reset']}, up to {_fmt_tokens(m['max_in'])} in / {_fmt_tokens(m['max_out'])} out"
                         f"{exp} (promotional)")
        for a in p["accounts"]:
            state = "enrolled" if a["enrolled"] else ("disabled" if a["status"] == "disabled" else "not enrolled: no key stored")
            lines.append(f"  account {a['account_id']} \"{a['label']}\": {state}")
    return "\n".join(lines)


def main(argv=None) -> int:
    import argparse
    ap = argparse.ArgumentParser(prog="gateway_providers.py", description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("list", "check"):
        s = sub.add_parser(name)
        s.add_argument("--json", action="store_true")
    ns = ap.parse_args(argv)
    return run(ns.cmd, ns.json)


def run(cmd: str, as_json: bool) -> int:
    try:
        view = providers_view()
    except GatewayConfigError as e:
        if as_json:
            print(json.dumps({"ok": False, "file": e.where, "problems": e.problems}))
        else:
            print(f"refused: {e.where}", file=sys.stderr)
            for pr in e.problems:
                print(f"  - {pr}", file=sys.stderr)
        return 1
    if cmd == "check":
        print(json.dumps({"ok": True, "providers": len(view)}) if as_json else f"ok: {len(view)} gateway provider(s)")
        return 0
    print(json.dumps({"ok": True, "providers": view}, indent=1) if as_json else render(view))
    return 0


if __name__ == "__main__":
    sys.exit(main())
