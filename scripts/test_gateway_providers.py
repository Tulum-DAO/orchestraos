"""Gateway providers (scripts/gateway_providers.py): a strict catalog, N accounts per provider, enrolment = a stored
key (never read), and a mark on every provider and model anywhere a model can be picked."""
import copy
import io
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import gateway_providers as GP  # noqa: E402

REPO = Path(__file__).resolve().parent.parent
SVG = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 8 8"><path d="M0 0h8v8z" fill="#123"/></svg>'


def _cat():
    return {"providers": [{
        "id": "acme", "label": "Acme", "status": "open", "base_url": "https://api.acme.test/v1", "logo_svg": SVG,
        "logo_source": "test mark", "models": [{
            "id": "acme/m1", "label": "M1", "daily_tokens": 1000, "reset": "00:00Z", "max_in": 100, "max_out": 50,
            "listing_expires": "2027-01-31", "promotional": True, "logo_svg": SVG, "logo_source": "test mark"}]},
        {"id": "later", "label": "Later", "status": "held", "base_url": "https://later.test/v1", "logo_svg": SVG,
         "logo_source": "test mark", "models": []}]}


def _acct(**kw):
    a = {"provider": "acme", "account_id": "main", "label": "Acme main",
         "key_ref": {"seat": "orchestraos-builder", "name": "ACME_KEY_MAIN"}, "status": "active"}
    a.update(kw)
    return a


def _store_key(data: Path, seat: str, name: str, value: str = "sk-SENTINEL-never-shown") -> Path:
    d = data / "state" / "secrets" / seat
    d.mkdir(parents=True, exist_ok=True)
    p = d / name
    p.write_text(value)
    os.chmod(p, 0o600)
    return p


def _write_accounts(data: Path, rows):
    p = data / "state" / "gateway-accounts.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"accounts": rows}))


# ------------------------------------------------------------------------------------------------ the catalog

def test_the_shipped_catalog_is_accepted_and_every_open_provider_has_models():
    cat = GP.load_catalog()
    assert [p["id"] for p in cat["providers"]] == ["inferway"]
    inf = cat["providers"][0]
    assert inf["base_url"] == "https://api.inferway.ai/v1" and inf["status"] == "open"
    assert {m["id"]: m["daily_tokens"] for m in inf["models"]} == {
        "qwen/qwen4-35b-a3b-uncensored": 2_000_000, "inferway/qwen3.8-27b-uncensored": 600_000}
    assert all(m["promotional"] is True and m["reset"] == "00:00Z" for m in inf["models"])


def test_a_good_catalog_has_no_problems():
    assert GP.validate_catalog(_cat()) == []


@pytest.mark.parametrize("mutate, reason", [
    (lambda c: c["providers"][0].update(region="us"), "unknown field 'region'"),
    (lambda c: c.update(extra=1), "catalog: unknown field 'extra'"),
    (lambda c: c["providers"][0]["models"][0].update(tier="pro"), "unknown field 'tier'"),
    (lambda c: c["providers"][0].update(base_url="http://api.acme.test/v1"), "base_url must be an https URL"),
    (lambda c: c["providers"][0].update(base_url="https://api.acme.test/v1?key=x"), "base_url must be an https URL"),
    (lambda c: c["providers"][0].update(base_url="not a url"), "base_url must be an https URL"),
    (lambda c: c["providers"][0].update(base_url=None), "base_url must be an https URL"),
    (lambda c: c["providers"][0]["models"][0].update(daily_tokens=0), "daily_tokens must be a whole number from 1"),
    (lambda c: c["providers"][0]["models"][0].update(daily_tokens=-5), "daily_tokens must be a whole number from 1"),
    (lambda c: c["providers"][0]["models"][0].update(daily_tokens=True), "daily_tokens must be a whole number from 1"),
    (lambda c: c["providers"][0]["models"][0].update(daily_tokens="1000"), "daily_tokens must be a whole number from 1"),
    (lambda c: c["providers"][0]["models"][0].update(max_in=1.5), "max_in must be a whole number from 1"),
    (lambda c: c["providers"][0]["models"][0].update(max_out=0), "max_out must be a whole number from 1"),
    (lambda c: c["providers"][0]["models"][0].update(reset="00:00"), "reset must be 00:00Z"),
    (lambda c: c["providers"][0]["models"][0].update(listing_expires="2027-02-30"), "listing_expires must be"),
    (lambda c: c["providers"][0]["models"][0].update(promotional=False), "promotional must be true"),
    (lambda c: c["providers"][0].update(status="enrolled"), "status must be open or held"),
    (lambda c: c["providers"][0].update(id="Acme!"), "id must be"),
    (lambda c: c["providers"][1].update(id="acme"), "listed twice"),
    (lambda c: c["providers"][0]["models"].append(dict(c["providers"][0]["models"][0])), "listed twice"),
    (lambda c: c["providers"][0].update(models=[]), "an open provider needs at least one model"),
    (lambda c: c["providers"][0].pop("base_url"), "missing 'base_url'"),
    (lambda c: c["providers"][0].update(checked="yesterday"), "checked must be a YYYY-MM-DD date"),
    (lambda c: c["providers"][0].update(base_url="https://user:pass@api.acme.test/v1"), "base_url must be an https URL"),
    (lambda c: c["providers"][0].update(base_url="https://api.acme.test/v1\n"), "base_url must be an https URL"),
    (lambda c: c["providers"][0].update(base_url="\x01https://api.acme.test/v1"), "base_url must be an https URL"),
    (lambda c: c["providers"][0].update(base_url="https://api.acme.test:abc/v1"), "base_url must be an https URL"),
    (lambda c: c["providers"][0].update(id="acme\n"), "id must be"),
    (lambda c: c["providers"][0]["models"][0].update(id="acme/m1\n"), "id is not a model id"),
    (lambda c: c["providers"][0]["models"][0].update(daily_tokens=10 ** 400), "daily_tokens must be a whole number"),
    (lambda c: c["providers"][0].update(label="Acme\x1b[31m"), "label must be"),
    (lambda c: c["providers"][0]["models"][0].update(label="two\nlines"), "label must be"),
    (lambda c: c["providers"][0].update(label="x" * 81), "label must be"),
    (lambda c: c["providers"][0].pop("logo_source"), "missing 'logo_source'"),
    (lambda c: c["providers"][0].update(base_url="https://[api.acme.test/v1"), "base_url must be an https URL"),
    (lambda c: c["providers"][0].update(base_url="https://api.acme.test/v1\ud800"), "base_url must be an https URL"),
    (lambda c: c["providers"][0].update(base_url="https://api.acme.test/v1\u202e"), "base_url must be an https URL"),
    (lambda c: c["providers"][0].update(base_url="https://api.acme.test/v1\x85"), "base_url must be an https URL"),
    (lambda c: c["providers"][0].update(**{"sk-live-PASTED\n": 1}), "provider acme: an unknown field"),
    (lambda c: c["providers"][0].update(docs_url="https://[x"), "docs_url must be an https URL"),
    (lambda c: c["providers"][0].update(logo_svg="<svg>\ud800</svg>"), "logo_svg is not well-formed XML"),
    (lambda c: c["providers"][0].update(label="Acme\ud800"), "label must be"),
    (lambda c: c["providers"][0].update(label="Acme\u202eemcA"), "label must be"),
    (lambda c: c["providers"][0]["models"][0].update(logo_source="src\u2066x"), "logo_source must say where"),
    (lambda c: c["providers"][0]["models"][0].update(logo_source=""), "logo_source must say where"),
])
def test_the_catalog_is_strict(mutate, reason):
    c = _cat()
    mutate(c)
    probs = GP.validate_catalog(c)
    assert any(reason in p for p in probs), probs


def test_every_problem_is_named_at_once_and_load_refuses(tmp_path):
    c = _cat()
    c["providers"][0]["base_url"] = "http://x"
    c["providers"][0]["models"][0]["daily_tokens"] = 0
    f = tmp_path / "cat.json"
    f.write_text(json.dumps(c))
    with pytest.raises(GP.GatewayConfigError) as e:
        GP.load_catalog(f)
    assert len(e.value.problems) == 2
    f.write_text("{nope")
    with pytest.raises(GP.GatewayConfigError, match="not valid JSON"):
        GP.load_catalog(f)


@pytest.mark.parametrize("mutate", [
    lambda c: c["providers"][0].update(id=[]), lambda c: c["providers"][0].update(id={}),
    lambda c: c["providers"][0]["models"][0].update(id=["x"]), lambda c: c["providers"][0].update(models={"a": 1}),
    lambda c: c["providers"][0].update(label=None), lambda c: c["providers"].append("acme"),
    lambda c: c["providers"][0]["models"].append(None),
])
def test_odd_types_are_named_not_crashed_on(mutate):
    c = _cat()
    mutate(c)
    assert GP.validate_catalog(c)


def test_an_unreadable_or_absurd_file_is_a_refusal_not_a_traceback(tmp_path):
    f = tmp_path / "cat.json"
    f.write_text('{"providers": [' + "1" * 5000 + "]}")          # int() refuses over 4300 digits
    with pytest.raises(GP.GatewayConfigError, match="could not be read"):
        GP.load_catalog(f)
    f.write_bytes(b"\xff\xfe{")
    with pytest.raises(GP.GatewayConfigError, match="could not be read"):
        GP.load_catalog(f)


# ------------------------------------------------------------------------------------------------ marks

NS = 'xmlns="http://www.w3.org/2000/svg"'


@pytest.mark.parametrize("svg", [
    None, "", "<img src='x.png'>",
    "<svg><script>alert(1)</script></svg>",
    '<svg onload="x()"><path/></svg>',
    "<svg><img/src/onerror=alert(1)></svg>",                                     # HTML-parser forms
    "<svg/onload=alert(1)></svg>",
    f'<svg {NS}><a><set attributeName="href" to="javas&#99;ript:x"/></a></svg>',  # entity-hidden javascript:
    f'<svg {NS}><path fill="url(\'https://x/p\')"/></svg>',
    f'<svg {NS}><path fill="url(//evil/p)"/></svg>',
    f'<svg {NS}><path fill="url(#g) url(https://x/p)"/></svg>',
    f'<svg {NS}><style>@import "//evil/x.css"</style></svg>',
    "<svg><use href=https://x/s.svg#a/></svg>",
    f'<svg {NS}><use href="#a"/></svg>',
    f'<svg {NS}><object data="x"/></svg>',
    f'<svg {NS}><image href="https://cdn.example/logo.png"/></svg>',
    f'<svg {NS} xmlns:xlink="http://www.w3.org/1999/xlink"><path xlink:href="https://x"/></svg>',
    f'<svg {NS}><title><![CDATA[<img src=x onerror=a()>]]></title></svg>',
    f'<svg {NS}><!-- x --><path d="M0 0"/></svg>',
    f'<svg {NS}><path d="M0 0" fill="&#x23;fff"/></svg>',                     # any entity: XML and HTML read them apart
    f'<svg {NS}><path style="fill:red"/></svg>',
    f'<svg {NS}><foreignObject><div/></foreignObject></svg>',
    f'<svg {NS}><path d="M0 0" fill="data:x"/></svg>',
    '<svg xmlns="http://www.w3.org/1999/xhtml"><path d="M0 0"/></svg>',
    f'<svg {NS}><path d="M0 0"/>' + " " * 70000 + "</svg>",
])
def test_a_mark_must_be_a_self_contained_svg(svg):
    assert GP.mark_problem(svg)


def test_an_internal_reference_inside_a_mark_is_fine():
    assert GP.mark_problem(f'<svg {NS}><defs><linearGradient id="g"><stop offset="0" stop-color="#fff"/>'
                           f'</linearGradient></defs><path d="M0 0h8v8z" fill="url(#g)"/></svg>') is None


def test_a_gateway_provider_or_model_without_a_mark_is_refused():
    for drop in (lambda c: c["providers"][0].pop("logo_svg"), lambda c: c["providers"][0]["models"][0].pop("logo_svg")):
        c = _cat()
        drop(c)
        assert any("missing 'logo_svg'" in p for p in GP.validate_catalog(c))


def test_every_provider_and_model_anywhere_has_a_mark():
    """gm msg_4427898d + msg_b4d1f71c: no provider or model is drawn as a bare name. The subscription providers
    (config/providers.json) carry their own mark and their models are drawn with it; every gateway provider and
    gateway model carries its own."""
    missing = []
    subs = json.loads((REPO / "config" / "providers.json").read_text())["providers"]
    for p in subs:
        if GP.mark_problem(p.get("logo_svg")):
            missing.append(f"provider {p['id']}")
        for m in (p.get("model_catalog") or {}).get("static") or []:
            if GP.mark_problem(m.get("logo_svg", p.get("logo_svg"))):
                missing.append(f"model {p['id']}/{m['id']}")
    for p in GP.load_catalog()["providers"]:
        if GP.mark_problem(p.get("logo_svg")):
            missing.append(f"gateway provider {p['id']}")
        for m in p["models"]:
            if GP.mark_problem(m.get("logo_svg")):
                missing.append(f"gateway model {p['id']}/{m['id']}")
    assert subs and missing == []


# ------------------------------------------------------------------------------------------------ accounts

def test_no_accounts_file_means_no_accounts_and_not_enrolled(tmp_path):
    view = GP.providers_view(tmp_path, catalog=_cat())
    acme = view[0]
    assert acme["accounts"] == [] and acme["enrolment"] == "not enrolled" and acme["enrolled_accounts"] == 0
    assert view[1]["enrolment"] == "held"


def test_n_accounts_per_provider_each_enrolled_only_by_its_stored_key(tmp_path):
    _write_accounts(tmp_path, [_acct(), _acct(account_id="second", label="Acme 2",
                                             key_ref={"seat": "orchestraos-builder", "name": "ACME_KEY_2"}),
                               _acct(account_id="off", label="Acme off", status="disabled",
                                     key_ref={"seat": "orchestraos-builder", "name": "ACME_KEY_OFF"})])
    _store_key(tmp_path, "orchestraos-builder", "ACME_KEY_MAIN")
    _store_key(tmp_path, "orchestraos-builder", "ACME_KEY_OFF")
    acme = GP.providers_view(tmp_path, catalog=_cat())[0]
    got = {a["account_id"]: (a["key_stored"], a["enrolled"]) for a in acme["accounts"]}
    assert got == {"main": (True, True), "second": (False, False), "off": (True, False)}
    assert acme["enrolled_accounts"] == 1 and acme["enrolment"] == "enrolled"
    text = GP.render([acme])
    assert 'account second "Acme 2": not enrolled: no key stored' in text and 'account off "Acme off": disabled' in text


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a mode-000 file")
def test_the_key_value_is_never_read_or_shown(tmp_path, monkeypatch):
    _write_accounts(tmp_path, [_acct()])
    key = _store_key(tmp_path, "orchestraos-builder", "ACME_KEY_MAIN", "sk-SENTINEL-value")
    os.chmod(key, 0)                       # any read of the value now raises: enrolment must come from lstat alone
    seen = []
    for target, name in ((io, "open"), (os, "open"), (Path, "open")):
        real = getattr(target, name)

        def guard(f, *a, _real=real, **kw):
            seen.append(str(f))
            return _real(f, *a, **kw)
        monkeypatch.setattr(target, name, guard)
    view = GP.providers_view(tmp_path, catalog=_cat())
    monkeypatch.undo()
    out = json.dumps(view) + GP.render(view)
    assert view[0]["accounts"][0]["enrolled"] is True
    assert "SENTINEL" not in out and str(key) not in seen


def test_a_symlinked_key_or_seat_dir_is_not_enrolled(tmp_path):
    _write_accounts(tmp_path, [_acct()])
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "ACME_KEY_MAIN").write_text("x")
    seat = tmp_path / "state" / "secrets" / "orchestraos-builder"
    seat.parent.mkdir(parents=True)
    seat.symlink_to(elsewhere)
    assert GP.providers_view(tmp_path, catalog=_cat())[0]["accounts"][0]["key_stored"] is False
    seat.unlink()
    seat.mkdir()
    (seat / "ACME_KEY_MAIN").symlink_to(elsewhere / "ACME_KEY_MAIN")
    assert GP.providers_view(tmp_path, catalog=_cat())[0]["accounts"][0]["key_stored"] is False


def test_a_refusal_never_echoes_a_value_pasted_into_a_field():
    pasted = "sk-live-PASTED0123456789"  # pragma: allowlist secret (a fake value)
    probs = GP.validate_accounts({"accounts": [_acct(provider=pasted), _acct(account_id=pasted, label="x")]}, _cat())
    assert probs and not any("PASTED" in p for p in probs)
    probs = GP.validate_catalog({"providers": [dict(_cat()["providers"][0], id=pasted)]})
    assert probs and not any("PASTED" in p for p in probs)


@pytest.mark.parametrize("rows, reason", [
    ([_acct(provider="nope")], "provider is not in the catalog"),
    ([_acct(provider="later")], "is held and takes no accounts"),
    ([_acct(), _acct()], "listed twice"),
    ([_acct(), _acct(account_id="b")], "uses the same key as account 0 (acme/main)"),
    ([_acct(account_id="Main Account")], "account_id must be"),
    ([_acct(status="enrolled")], "status must be active or disabled"),
    ([_acct(key_ref="sk-live-abc123")], "key_ref must be {seat, name}"),
    ([_acct(key_ref={"seat": "orchestraos-builder", "name": "sk-live-abc123"})], "key_ref.name must be a secret NAME"),
    ([_acct(key_ref={"seat": "../x", "name": "ACME_KEY"})], "key_ref.seat is not a seat name"),
    ([_acct(key_ref={"seat": "s", "name": "ACME_KEY", "value": "sk"})], "unknown field 'value'"),
    ([_acct(api_key="sk-x")], "unknown field 'api_key'"),  # pragma: allowlist secret (a fake value)
    ([_acct(label=" ")], "label must be"),
    ([_acct(provider=["acme"])], "provider is not in the catalog"),
    ([_acct(account_id={"a": 1})], "account_id must be"),
    ([_acct(key_ref={"seat": ["s"], "name": "ACME_KEY"})], "key_ref.seat is not a seat name"),
    ([_acct(account_id="main\n")], "account_id must be"),
])
def test_the_accounts_file_is_strict(tmp_path, rows, reason):
    probs = GP.validate_accounts({"accounts": rows}, _cat())
    assert any(reason in p for p in probs), probs
    _write_accounts(tmp_path, rows)
    with pytest.raises(GP.GatewayConfigError):
        GP.load_accounts(_cat(), tmp_path)


# ------------------------------------------------------------------------------------------------ the CLI

def _cli(data: Path, *args):
    env = {**os.environ, "ORCHESTRA_DIR": str(data), "PYTHONPATH": str(REPO)}
    return subprocess.run([sys.executable, "-m", "orchestra_cli", "gateway", *args], cwd=REPO, env=env,
                          capture_output=True, text=True, timeout=60)


def test_orchestra_gateway_list_and_check(tmp_path):
    r = _cli(tmp_path, "list")
    assert r.returncode == 0, r.stderr
    assert r.stdout.startswith("Inferway (inferway): not enrolled, no accounts  https://api.inferway.ai/v1")
    assert "2M tokens/day free, resets 00:00Z, up to 1M in / 256K out (promotional)" in r.stdout
    j = json.loads(_cli(tmp_path, "list", "--json").stdout)
    assert j["ok"] and j["providers"][0]["models"][1]["daily_tokens"] == 600_000
    assert "logo_svg" not in json.dumps(j)
    assert json.loads(_cli(tmp_path, "check", "--json").stdout) == {"ok": True, "providers": 1}


def test_orchestra_gateway_check_refuses_a_bad_accounts_file_with_every_reason(tmp_path):
    _write_accounts(tmp_path, [{"provider": "inferway", "account_id": "a", "label": "A", "status": "active",
                                "key_ref": {"seat": "s", "name": "INF_A"}, "key": "sk-x"},
                               {"provider": "ghost", "account_id": "b", "label": "B", "status": "active",
                                "key_ref": {"seat": "s", "name": "INF_B"}}])
    r = _cli(tmp_path, "check")
    assert r.returncode == 1
    assert "unknown field 'key'" in r.stderr and "provider is not in the catalog" in r.stderr
    j = json.loads(_cli(tmp_path, "check", "--json").stdout)
    assert j["ok"] is False and len(j["problems"]) == 2
    assert _cli(tmp_path, "list").returncode == 1


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a mode-000 file")
def test_check_json_on_an_unreadable_accounts_file_is_json(tmp_path):
    _write_accounts(tmp_path, [])
    os.chmod(tmp_path / "state" / "gateway-accounts.json", 0)
    r = _cli(tmp_path, "check", "--json")
    assert r.returncode == 1 and json.loads(r.stdout)["problems"] == ["could not be read (PermissionError)"]


def test_a_surrogate_label_in_the_accounts_file_is_refused_so_list_never_crashes(tmp_path):
    p = tmp_path / "state" / "gateway-accounts.json"
    p.parent.mkdir(parents=True)
    p.write_text('{"accounts": [{"provider": "inferway", "account_id": "a", "label": "x\\ud800", "status": "active",'
                 ' "key_ref": {"seat": "s", "name": "INF_A"}}]}')
    r = _cli(tmp_path, "list")
    assert r.returncode == 1 and "Traceback" not in r.stderr and "label must be" in r.stderr


def test_a_copy_of_the_catalog_is_not_mutated_by_the_view(tmp_path):
    cat = GP.load_catalog()
    before = copy.deepcopy(cat)
    GP.providers_view(tmp_path, catalog=cat)
    assert cat == before
