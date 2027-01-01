#!/usr/bin/env python3
"""A link on a card or a secure form: one button the operator taps (operator ask 2026-12-31: "give me a button when
I need to connect to something"), never a long URL pasted into the card's text.

  link = {"url": "https://accounts.example.com/...", "label": "Open Google sign-in"}

Where it lives (contract/notes/card-links-and-secret-forms.md):
  an approval card    stored at evidence.link, served as the row's top-level `link`
  a secure form       stored and served at menu.secret.link

validate()    the one check, used where a link is written (approval.py request / complete / human-task,
              secret_store.request) and again where
              it is served (served(): a hand-written row that fails it is served with no link, never a bad one).
guard_text()  the authoring guard: a URL longer than LONG_URL characters in a card's prose is moved into the link
              (when none was given) and replaced by "(link below)"; a second, different long URL is refused. The
              operator's phone cannot tap or copy a 700-character URL in a summary (operator report 2026-12-31).
guard_fixed() the same guard for a path that stores no link (approval.py questionnaire, repush --title): a long URL
              is refused unless it is the card's own stored link.
"""
from __future__ import annotations

import ipaddress
import json
import re
import unicodedata
from urllib.parse import urlsplit

MAX_URL = 4096
MAX_LABEL = 60
DEFAULT_LABEL = "Open link"
LONG_URL = 60                      # a URL longer than this never stays in a card's prose
PLACEHOLDER = "(link below)"
LOCAL_HOSTS = ("localhost", "127.0.0.1", "::1")

# A URL in prose: http(s) up to whitespace or a character that ends it in markdown / prose. A markdown link
# [words](url) and an autolink <url> are matched whole, so their brackets never stay behind.
_URL = r"https?://[^\s<>()\[\]\"'`]+"
_PROSE_URL = re.compile(r"\[(?P<md_text>[^\]\n]{0,200})\]\((?P<md_url>" + _URL + r")\)"
                        r"|<(?P<auto_url>" + _URL + r")>"
                        r"|(?P<bare_url>" + _URL + r")")
_TRAILING = ".,;:!?"               # prose punctuation after a bare URL is not part of it


class LinkError(ValueError):
    """A link that cannot go on a card, with a message that says how to fix it."""


def _has_control(s: str) -> bool:
    return any(unicodedata.category(ch) in ("Cc", "Cf", "Zl", "Zp") for ch in s)


def validate(url, label=None) -> dict:
    """{"url", "label"} ready to store, or LinkError. https only (http only to this machine: localhost, 127.0.0.1,
    ::1), at most MAX_URL characters, a plain-ASCII host (no look-alike letters), no user:password@ part (it can
    make one site read as another), no whitespace, control characters or backslash. The label: at most MAX_LABEL characters on one line, not itself a URL;
    DEFAULT_LABEL when empty."""
    if not isinstance(url, str) or not url.strip():
        raise LinkError("link url is empty")
    url = url.strip()
    if len(url) > MAX_URL:
        raise LinkError(f"link url is {len(url)} characters; at most {MAX_URL}")
    if any(ch.isspace() for ch in url) or _has_control(url):
        raise LinkError("link url has whitespace or control characters")
    if "\\" in url:                    # a browser reads \ as /: https://evil.example\accounts.google.com opens evil
        raise LinkError("link url has a backslash")
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
        parts.port                      # a malformed port raises here
    except ValueError as e:
        raise LinkError(f"link url does not parse: {e}")
    scheme = parts.scheme.lower()
    if scheme not in ("https", "http"):
        raise LinkError(f"link url must be https, not {scheme or 'no scheme'}")
    if not host:
        raise LinkError("link url has no host")
    if not parts.netloc.isascii():      # the host is the operator's safety check: no look-alike letters
        raise LinkError("link url host must be plain ASCII (write an international name in its xn-- form)")
    if "[" in parts.netloc:             # a bracketed host is an IPv6 address, nothing else (api/src/lib/cardLink.ts agrees)
        try:
            ipaddress.IPv6Address(host)
        except ValueError:
            raise LinkError("link url has a bracketed host that is not an IPv6 address") from None
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise LinkError("link url carries a user or password before the host (user@host): refused")
    if scheme == "http" and host not in LOCAL_HOSTS:
        raise LinkError("link url must be https (http only for localhost, 127.0.0.1 or ::1)")
    if label is None:
        label = ""
    if not isinstance(label, str):
        raise LinkError("link label must be text")
    label = " ".join(label.split())
    if not label:
        label = DEFAULT_LABEL
    if len(label) > MAX_LABEL:
        raise LinkError(f"link label is {len(label)} characters; at most {MAX_LABEL}")
    if _has_control(label):
        raise LinkError("link label has control characters")
    if "://" in label:
        raise LinkError("link label is words for the button, not a URL")
    return {"url": url, "label": label}


def served(obj) -> dict | None:
    """What a client gets for a stored link: exactly {"url", "label"} when it passes validate(), else None (a
    hand-written row is served without its link, never with a bad one, and never blanks the list)."""
    if not isinstance(obj, dict):
        return None
    try:
        return validate(obj.get("url"), obj.get("label"))
    except LinkError:
        return None


def _json_obj(v):
    if isinstance(v, str) and v:
        try:
            v = json.loads(v)
        except ValueError:
            return None
    return v if isinstance(v, dict) else None


def strip_evidence(ev):
    """A row's evidence as served, without `link`: the card's link rides out only as the checked top-level `link`,
    never raw inside evidence. Same shape in as out (a JSON string stays a string, a dict a dict); an evidence that
    held only a link is served as None."""
    d = _json_obj(ev)
    if d is None or "link" not in d:
        return ev
    d = {k: v for k, v in d.items() if k != "link"}
    if not d:
        return None
    return json.dumps(d) if isinstance(ev, str) else d


def row_link(row) -> dict | None:
    """The top-level `link` a card row is served with: evidence.link through served(). None for a secure form (its
    link is menu.secret.link) and for a row with none."""
    if not isinstance(row, dict) or row.get("kind") == "secret_form":
        return None
    ev = _json_obj(row.get("evidence"))
    return served(ev.get("link")) if ev else None


def clean_menu(menu):
    """A parsed menu with menu.secret.link replaced by its served() form, or dropped when it fails it, and
    menu.secret.digits true only on an otp form (dropped when it is not a bool). Any other menu passes through
    untouched."""
    if not isinstance(menu, dict) or not isinstance(menu.get("secret"), dict):
        return menu
    spec = dict(menu["secret"])
    if "link" in spec:
        good = served(spec.get("link"))
        if good is None:
            spec.pop("link", None)
        else:
            spec["link"] = good
    if "digits" in spec:
        if isinstance(spec["digits"], bool):
            spec["digits"] = spec["digits"] and spec.get("kind") == "otp"
        else:
            spec.pop("digits")
    return {**menu, "secret": spec}


def from_args(url, label) -> dict | None:
    """The link a CLI's --link-url / --link-label give, or None when neither is. A label with no url is refused."""
    if url is None and label is None:
        return None
    if url is None:
        raise LinkError("--link-label needs --link-url")
    return validate(url, label)


def _clean_bare(url: str) -> tuple[str, str]:
    """(url, trailing punctuation) for a bare URL in prose."""
    tail = ""
    while url and url[-1] in _TRAILING:
        tail = url[-1] + tail
        url = url[:-1]
    return url, tail


def _long_urls(text: str) -> list[tuple[str, str | None]]:
    """(url, markdown words or None) for every URL longer than LONG_URL in `text`, in order."""
    found: list[tuple[str, str | None]] = []
    for m in _PROSE_URL.finditer(text):
        if m.group("md_url"):
            u, words = m.group("md_url"), m.group("md_text")
            # [https://long…](https://long…): the words are a URL too, and it stays in the prose unless counted
            for w in re.finditer(_URL, words or ""):
                wu = _clean_bare(w.group(0))[0]
                if len(wu) > LONG_URL:
                    found.append((wu, None))
        elif m.group("auto_url"):
            u, words = m.group("auto_url"), None
        else:
            u, words = _clean_bare(m.group("bare_url"))[0], None
        if len(u) > LONG_URL:
            found.append((u, words))
    return found


def guard_text(texts: dict, link: dict | None, field_names: dict | None = None) -> tuple[dict, dict | None]:
    """The authoring guard. `texts`: {key: prose or None} of one card (question, summary; a form's label, purpose).
    Returns (texts with every URL longer than LONG_URL replaced by PLACEHOLDER, the link to store).

    - no link given, one distinct long URL: it becomes the link (validated: an http URL to another host is refused
      here as anywhere) with DEFAULT_LABEL, or the words of a markdown link [words](url) when they fit.
    - a link given and the long URL is that same URL: replaced in the prose, nothing else changes.
    - any other long URL (a second one, or one that is not the given link): LinkError, nothing is written.
    Short URLs stay in the prose as they are. `field_names` maps a key to the flag the error names."""
    names = field_names or {}
    found: list[tuple[str, str | None]] = []      # (url, markdown words) per long URL, in order
    for v in texts.values():
        if isinstance(v, str):
            found.extend(_long_urls(v))
    distinct = list(dict.fromkeys(u for u, _ in found))
    if not distinct:
        return dict(texts), link
    where = ", ".join(names.get(k, k) for k, v in texts.items()
                      if isinstance(v, str) and any(u in v for u in distinct))
    if link is not None:
        stray = [u for u in distinct if u != link["url"]]
        if stray:
            raise LinkError(f"{where} carries a {len(stray[0])}-character URL that is not the card's link: a card "
                            f"holds one link. Put the one to open in --link-url and take the other out of the text")
    else:
        if len(distinct) > 1:
            raise LinkError(f"{where} carries {len(distinct)} long URLs: a card holds one link. Pass the one to open "
                            f"as --link-url and take the others out of the text")
        words = next((w for u, w in found if u == distinct[0] and w), None)
        label = " ".join((words or "").split())
        if not label or len(label) > MAX_LABEL or "://" in label:
            label = DEFAULT_LABEL
        try:
            link = validate(distinct[0], label)
        except LinkError as e:
            raise LinkError(f"{where} carries a long URL that cannot be the card's link ({e}): fix it or pass "
                            f"--link-url") from None
    long_urls = set(distinct)

    def repl(m: re.Match) -> str:
        if m.group("md_url"):
            text = m.group("md_text") or ""
            if m.group("md_url") not in long_urls and not _long_in(text):
                return m.group(0)
            words = "" if "://" in text else " ".join(text.split())   # a URL as the words never stays
            return f"{words} {PLACEHOLDER}" if words else PLACEHOLDER
        if m.group("auto_url"):
            return PLACEHOLDER if m.group("auto_url") in long_urls else m.group(0)
        u, tail = _clean_bare(m.group("bare_url"))
        return (PLACEHOLDER + tail) if u in long_urls else m.group(0)

    out = {k: (_PROSE_URL.sub(repl, v) if isinstance(v, str) else v) for k, v in texts.items()}
    return out, link


NO_LINK_HERE = ("file the card with `approval.py request --link-url URL` or `approval.py human-task --link-url URL` "
                "instead, or take the URL out of the text")


def guard_fixed(texts: dict, link: dict | None = None, field_names: dict | None = None,
                what: str = "this card") -> dict:
    """The authoring guard for a path that stores no link of its own (a questionnaire, a repush title). `link`: the
    card's link as already stored (a repush of a card filed with one), or None. A long URL that is that link is
    replaced by PLACEHOLDER (the card already shows it as its button); any other long URL is refused (LinkError
    naming the field and the two commands that take --link-url): it would be a link nothing serves. Short URLs
    stay. Returns the texts."""
    names = field_names or {}
    stray = [(k, u) for k, v in texts.items() if isinstance(v, str)
             for u, _ in _long_urls(v) if link is None or u != link["url"]]
    if stray:
        where = ", ".join(dict.fromkeys(names.get(k, k) for k, _ in stray))
        if link is not None:                # the card has a button, for another URL
            raise LinkError(f"{where} carries a {len(stray[0][1])}-character URL that is not the card's link (a card "
                            f"holds one link): take it out of the text")
        raise LinkError(f"{where} carries a {len(stray[0][1])}-character URL and {what} has no link button for "
                        f"it: {NO_LINK_HERE}")
    return guard_text(texts, link, names)[0]


def _long_in(text: str) -> bool:
    return any(len(_clean_bare(m.group(0))[0]) > LONG_URL for m in re.finditer(_URL, text))


def has_long_url(text) -> bool:
    """True when `text` still holds a URL longer than LONG_URL, trailing prose punctuation not counted (the tests'
    check that none reached the prose; the same measure as the guard)."""
    return isinstance(text, str) and _long_in(text)
