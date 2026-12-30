"""Plan step 2, round 7: seat-tier only when the seat's PM parent is known, parents derived from the seat path,
and the same seat chain for project/company links. Synthetic registry and tree only."""
import json
import sqlite3
from pathlib import Path

import pytest

from services.arturo import quotes_link as ql
from services.arturo import quotes_sync as sync
from services.arturo.quotes_testdata import cli_file, cli_row, day_row, make_registry, uid, world, write_jsonl

PROJECTS = {"northwind": {"name": "Northwind", "aliases": [], "agents": [], "pm": "pm-north", "team": [],
                          "repo": "example-org/north-portal"},
            "bluebird": {"name": "Bluebird", "aliases": [], "agents": ["bb-design"], "pm": "pm-bb", "team": []}}
AGENTS = {
    "gm": {"tier": "T0", "cwd": "/work/seats/gm"},
    "pm-north": {"tier": "T1", "cwd": "/work/seats/pm-north"},
    "pm-acme-co": {"tier": "T1", "cwd": "/work/seats/pm-acme-co"},
    "nw-dev": {"tier": "T2", "parent": None, "cwd": "/work/seats/pm-north/nw-dev"},      # parent only in the path
    "acme-dev": {"tier": "T2", "cwd": "/work/seats/pm-acme-co/acme-dev"},
    "shared-a": {"tier": "T2", "parent": "pm-north", "cwd": "/work/shared-root"},         # two seats share one cwd
    "shared-b": {"tier": "T1", "cwd": "/work/shared-root"},
    "lone-dev": {"tier": "T2", "cwd": "/work/lone"},                                      # T2, no PM parent known
    "homey": {"tier": "T2", "cwd": str(Path.home())},
}


@pytest.fixture()
def reg(tmp_path, monkeypatch):
    make_registry(tmp_path, PROJECTS, ["acme-co"], {}, AGENTS)
    return ql.Registry.load(tmp_path)


def test_parent_is_derived_from_the_seat_path(reg):
    assert ql.parent_of("nw-dev", reg) == "pm-north"
    assert ql.parent_of("gm", reg) is None


@pytest.mark.parametrize("cwd,dev", [
    ("/work/seats/pm-north/nw-dev", True),               # registry seat, PM parent from its path
    ("/work/seats/pm-north/nw-dev/src/app", True),
    ("/work/seats/pm-bb/brand-new", True),                # unregistered seat directly under a PM's directory
    ("/work/seats/pm-north", False),                      # the PM itself
    ("/work/seats/gm", False),                            # top level
    ("/work/shared-root", False),                         # shared by several seats: unknown
    ("/work/shared-root/sub", False),
    ("/work/lone", False),                                # a T2 seat whose PM parent is not known
    ("/somewhere/else", False),
])
def test_seat_tier_needs_a_known_pm_parent(reg, cwd, dev):
    assert (ql.seat_tier_for_cwd(cwd, reg) == "dev") is dev


def test_home_dir_is_never_a_seat(reg):
    assert ql.seat_tier_for_cwd(str(Path.home()), reg) is None
    assert ql.seat_candidates(str(Path.home()), reg) == []


def test_links_follow_the_derived_parent_to_project_and_company(reg):
    assert ql.link_cli("/work/seats/pm-north/nw-dev/src", reg) == ("northwind", None, "seat")
    assert ql.link_cli("/work/seats/pm-acme-co/acme-dev", reg) == (None, "acme-co", "seat")
    assert ql.link_seat("nw-dev", reg) == ("northwind", None, "seat")
    assert ql.link_seat("acme-dev", reg) == (None, "acme-co", "seat")
    assert ql.link_cli(str(Path.home() / "wt" / "nw-dev" / "feature"), reg) == ("northwind", None, "seat")
    assert ql.link_cli("/work/shared-root", reg) == (None, None, "none")


def test_sync_scores_and_links_through_the_derived_parent(tmp_path, monkeypatch):
    w = world(tmp_path, monkeypatch)
    make_registry(w["orch"], PROJECTS, ["acme-co"], {}, AGENTS)
    cli_file(w["cli"], "-work-seats-pm-north-nw-dev", uid(9200), [
        cli_row("merge the invoice fix after review", 1, session=uid(9200), cwd="/work/seats/pm-north/nw-dev")])
    cli_file(w["cli"], "-work-shared-root", uid(9201), [
        cli_row("plan the week with me please", 2, session=uid(9201), cwd="/work/shared-root")])
    write_jsonl(w["day"] / "2026-08-01.jsonl", [day_row("older words typed in the acme seat",
                                                        agent="seats-pm-acme-co-acme-dev")])
    sync.sync()
    con = sqlite3.connect(w["db"])
    rows = {r[0]: (json.loads(r[1]), r[2], r[3], r[4]) for r in con.execute(
        "SELECT x.text, s.rules, c.project, c.company, c.link_how FROM quotes x JOIN quote_scores s USING (quote_id) "
        "JOIN conversations c USING (conv_id)")}
    con.close()
    assert rows["merge the invoice fix after review"] == (["seat-tier"], "northwind", None, "seat")
    assert rows["plan the week with me please"] == ([], None, None, "none")
    assert rows["older words typed in the acme seat"] == (["seat-tier"], None, "acme-co", "seat")



# --- session-lost day conversations: the agent field is the cwd, encoded ("/" -> "-") ------------------------

@pytest.mark.parametrize("agent,want", [
    ("repos-north-portal", str(Path.home() / "repos" / "north-portal")),
    ("seats-pm-north-nw-dev", "/work/seats/pm-north/nw-dev"),                 # a registered seat's encoded cwd
    ("seats-pm-bb-fresh-seat", str(Path.home() / "seats" / "pm-bb" / "fresh-seat")),   # split at a known PM
    ("scripts-some-tool", str(Path.home() / "scripts" / "some-tool")),
    ("-tmp-probe", None),
    ("", None),
])
def test_day_agent_decodes_to_a_cwd(reg, agent, want):
    assert ql.decode_agent_dir(agent, reg) == want


def test_day_agents_link_and_score_through_the_decoded_cwd(reg):
    assert ql.link_day_agent("repos-north-portal", reg) == ("northwind", None, "cwd")        # the project's repo
    assert ql.link_day_agent("seats-pm-north-nw-dev", reg) == ("northwind", None, "seat")
    assert ql.link_day_agent("seats-pm-acme-co-acme-dev", reg) == (None, "acme-co", "seat")
    assert ql.day_agent_tier("seats-pm-bb-fresh-seat", reg) == "dev"
    assert ql.day_agent_tier("repos-north-portal", reg) is None
    assert ql.link_day_agent("-tmp-probe", reg) == (None, None, "none")
