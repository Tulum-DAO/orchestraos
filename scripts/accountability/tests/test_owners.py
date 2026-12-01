"""Shared owner check before carding an offer (gm GO msg_593df4c8, postcall-dev + intake-dev).

Shaw 2026-12-01: "shouldn't you already be aware of the efforts being done by pm-intentmagic?"
A card offered a trial-launch checklist while a pm-intentmagic seat already owned the trial launch.
"""
import json

import pytest

from accountability import ledger, owners


@pytest.fixture
def fleet(tmp_path, monkeypatch):
    monkeypatch.setenv("ACCOUNTABILITY_DB", str(tmp_path / "acct" / "obligations.db"))
    prompts = tmp_path / "prompts"
    prompts.mkdir()
    seats = {
        "intentmagic-self-serve-trial": ("pm-intentmagic", "online",
            "# intentmagic-self-serve-trial: free-trial onboarding (signup -> builder -> Stripe card at Save)"),
        "intentmagic-topics-api": ("pm-intentmagic", "online",
            "# intentmagic-topics-api: the intent-topics endpoint for partners"),
        "intentmagic-branding": ("pm-intentmagic", "online", "# intentmagic-branding: logo and brand colors"),
        "old-trial-seat": ("pm-intentmagic", "retired", "# old-trial-seat: trial signup flow v0"),
        "pm-conviction": ("gm", "online", "# pm-conviction: Glenn's lead batches and SMS outreach"),
    }
    reg = {"agents": {}}
    for name, (parent, status, title) in seats.items():
        (prompts / f"{name}.md").write_text(title + "\n\nbody\n")
        reg["agents"][name] = {"name": name, "reports_to": parent, "status": status,
                               "tier": "T1" if parent == "gm" else "T2"}
    (tmp_path / "registry.json").write_text(json.dumps(reg))
    monkeypatch.setenv("ORCHESTRA_PROMPTS_DIR", str(prompts))
    monkeypatch.setenv("ORCHESTRA_REGISTRY_JSON", str(tmp_path / "registry.json"))
    owners.reset_cache()
    return tmp_path


def test_work_a_live_seat_already_owns_goes_to_its_pm(fleet):
    hit = owners.owner_of("launch-readiness checklist and QA test plan for the trial signup",
                          "Ivonne Cruz")
    assert hit["seat"] == "pm-intentmagic"
    assert "intentmagic-self-serve-trial" in hit["evidence"]


def test_unrelated_work_has_no_owner(fleet):
    assert owners.owner_of("research January events in Tulum", "Sanjay Bhatia") is None


def test_one_shared_word_is_not_ownership(fleet):
    assert owners.owner_of("plan a trial run of the new stove", "Michael") is None


def test_retired_seats_own_nothing(fleet, monkeypatch):
    assert owners.owner_of("trial signup flow v0 fixes", "x")["evidence"] != "old-trial-seat"


def test_register_row_already_handed_names_its_owner(fleet):
    r = ledger.record(person="Osman Khan", what="build the intent topics API endpoint",
                      direction="promised", source="postcall", source_ref="c1", offer="build it?",
                      owning_agent="pm-intentmagic")
    ledger.mark_offered(r["id"], "apr_1"); ledger.mark_handed(r["id"])
    hit = owners.owner_of("build the intent-topics API endpoint", "Osman Khan", exclude=None)
    assert hit["seat"] == "pm-intentmagic" and r["id"] in hit["evidence"]


def test_route_marks_the_row_handed_to_the_owner_and_cards_nothing(fleet):
    r = ledger.record(person="Ivonne Cruz", what="QA test plan for the trial signup launch",
                      direction="asked", source="intake:whatsapp", source_ref="wa:1",
                      offer="want an agent to write the QA plan?", owning_agent="gm")
    row = ledger.needing_card()[0]
    hit = owners.route(row)
    assert hit["seat"] == "pm-intentmagic"
    got = ledger.get(r["id"])
    assert got["status"] == "handed" and got["owning_agent"] == "pm-intentmagic"
    assert ledger.needing_card() == []
