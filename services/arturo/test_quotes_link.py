"""Plan step 2: conversation-level project/company links and the people/operator alias registry. Synthetic only."""
from pathlib import Path

import pytest

from services.arturo import quotes_link as ql
from services.arturo.quotes_testdata import make_registry

PROJECTS = {
    "bluebird": {"name": "Bluebird", "aliases": ["blue bird", "bb"], "agents": ["pm-bluebird", "bluebird-dev"]},
    "northwind": {"name": "Northwind Portal", "aliases": ["northwind portal", "nw-portal"], "agents": ["pm-north"]},
    "shared": {"name": "Shared", "aliases": [], "agents": ["gm"]},
    "shared-two": {"name": "Shared two", "aliases": [], "agents": ["gm"]},
}
PEOPLE = {
    "pat": {"full_name": "Pat Example", "aliases": ["Patty", "P. Example"]},
    "lee": {"full_name": "Lee Sample", "aliases": ["Lee"]},
    "lee-two": {"full_name": "Lee Other", "aliases": ["Lee"]},
}


@pytest.fixture()
def reg(tmp_path, monkeypatch):
    monkeypatch.setenv("QUOTES_OPERATOR", "op-one")
    monkeypatch.setenv("QUOTES_OPERATOR_ALIASES", "Op One, the boss")
    make_registry(tmp_path, PROJECTS, ["acme-co", "globex"], PEOPLE)
    return ql.Registry.load(tmp_path)


def test_operator_comes_from_env_with_generic_default(tmp_path, monkeypatch):
    monkeypatch.delenv("QUOTES_OPERATOR", raising=False)
    monkeypatch.delenv("QUOTES_OPERATOR_ALIASES", raising=False)
    make_registry(tmp_path, {}, [], {})
    r = ql.Registry.load(tmp_path)
    assert r.operator == "operator" and r.operator_label("Operator") == "operator"


def test_operator_aliases_from_env_and_people_entry(tmp_path, monkeypatch):
    monkeypatch.setenv("QUOTES_OPERATOR", "op-one")
    monkeypatch.setenv("QUOTES_OPERATOR_ALIASES", "Op One")
    make_registry(tmp_path, {}, [], {"op-one": {"full_name": "Opal Onetree", "aliases": ["Opal"]}})
    r = ql.Registry.load(tmp_path)
    for label in ("op-one", "OP ONE", "opal", "Opal  Onetree", "operator"):
        assert r.operator_label(label) == "op-one", label
    assert r.operator_label("Pat Example") is None


def test_person_for_label_exact_alias_only(reg):
    assert reg.person_for_label("Pat Example") == "pat"
    assert reg.person_for_label("patty") == "pat"
    assert reg.person_for_label("  P.  Example ") == "pat"
    assert reg.person_for_label("the boss") == "op-one"
    assert reg.person_for_label("pat") == "pat"                  # the slug itself names the person
    assert reg.person_for_label("Example") is None               # a surname alone is not an alias here
    assert reg.person_for_label("Lee") is None                   # two people answer to it: nothing is guessed
    assert reg.person_for_label("SPEAKER_1") is None


def test_cli_link_by_cwd_component(reg):
    assert ql.link_cli("/work/seats/pm-bluebird/bluebird-dev", reg) == ("bluebird", None, "seat")
    assert ql.link_cli("/work/repos/northwind/src", reg) == ("northwind", None, "cwd")
    assert ql.link_cli("/work/repos/acme-co/app", reg) == (None, "acme-co", "cwd")
    assert ql.link_cli("/work/repos/nw-portal", reg) == ("northwind", None, "cwd")


def test_cli_link_ambiguous_or_absent_stays_null(reg):
    assert ql.link_cli("/work/seats/gm", reg) == (None, None, "none")        # gm is in two projects
    assert ql.link_cli("/work/elsewhere", reg) == (None, None, "none")
    assert ql.link_cli(None, reg) == (None, None, "none")


def test_text_link_title_first_then_text(reg):
    assert ql.link_text("Bluebird kickoff", ["nothing here"], reg) == ("bluebird", None, "title-alias")
    assert ql.link_text("Call", ["we looked at the Northwind Portal numbers", "and globex"], reg) == \
        ("northwind", "globex", "title-alias")
    assert ql.link_text("Bluebird and northwind", [], reg) == (None, None, "none")    # two projects: ambiguous


def test_text_link_needs_whole_words_and_ignores_short_aliases(reg):
    assert ql.link_text("bluebirds flew", [], reg) == (None, None, "none")
    assert ql.link_text("bb", ["bb bb"], reg) == (None, None, "none")              # 2-char alias never matches
    assert ql.link_text("Notes", ["the acme-co renewal"], reg) == (None, "acme-co", "title-alias")


# --- round 2: seat -> parent -> project through the fleet registry ------------------------------------------

CHAIN_PROJECTS = {
    "bluebird": {"name": "Bluebird", "aliases": [], "agents": [], "pm": "pm-bb", "team": []},
    "northwind": {"name": "Northwind", "aliases": [], "agents": [], "pm": "pm-north", "team": ["nw-design"]},
}
AGENTS = {
    "bb-builder": {"cwd": "/work/seats/pm-bb/bb-builder", "parent": "pm-bb"},
    "bb-helper": {"cwd": "/work/elsewhere/helper", "reports_to": "bb-builder"},
    "pm-bb": {"cwd": "/work/seats/pm-bb"},
    "loop-a": {"cwd": "/work/loop", "parent": "loop-b"},
    "loop-b": {"parent": "loop-a"},
}


@pytest.fixture()
def chain(tmp_path, monkeypatch):
    make_registry(tmp_path, CHAIN_PROJECTS, ["acme-co"], {}, AGENTS)
    return ql.Registry.load(tmp_path)


def test_seat_dir_resolves_through_its_parent_pm(chain):
    assert ql.link_cli("/work/seats/pm-bb/bb-builder/src/app", chain) == ("bluebird", None, "seat")


def test_registry_cwd_and_reports_to_chain(chain):
    assert ql.link_cli("/work/elsewhere/helper/x", chain) == ("bluebird", None, "seat")


def test_a_worktree_belongs_to_its_seat(chain):
    wt = Path.home() / "wt" / "bb-builder" / "feature-x"
    assert ql.link_cli(str(wt), chain) == ("bluebird", None, "seat")


def test_an_unregistered_seat_under_a_pm_dir_takes_the_pm(chain):
    assert ql.link_cli("/work/seats/pm-north/brand-new-seat", chain) == ("northwind", None, "seat")
    assert ql.link_cli("/work/seats/pm-north/nw-design", chain) == ("northwind", None, "seat")   # team member


def test_a_parent_loop_or_unknown_seat_stays_null(chain):
    assert ql.link_cli("/work/loop/x", chain) == (None, None, "none")
    assert ql.link_seat("nobody", chain) == (None, None, "none")
    assert ql.link_seat("bb-builder", chain) == ("bluebird", None, "seat")


def test_company_still_comes_from_the_path(chain):
    assert ql.link_cli("/work/seats/pm-bb/bb-builder/acme-co", chain) == ("bluebird", "acme-co", "seat")
