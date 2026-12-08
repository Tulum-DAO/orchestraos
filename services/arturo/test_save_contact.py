"""save_contact (call 12-08: a dictated contact became a voice-memory note and never reached the contacts list): checks
for an existing person by phone, then by exact name; creates one; reads it back and says "Saved" only when the row has
the name and number asked for. Every API call here is a fake: nothing reaches a real people list."""
import importlib.util
import pathlib

import pytest


@pytest.fixture(scope="module")
def P():
    spec = importlib.util.spec_from_file_location("arturo_proxy_contacts", pathlib.Path("services/arturo/arturo-proxy.py"))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


class FakePeople:
    def __init__(self, people=(), mangle=None, fail=None):
        self.people, self.calls, self.mangle, self.fail = list(people), [], mangle, fail

    def __call__(self, method, path, body=None):
        self.calls.append((method, path, body))
        if self.fail:
            raise self.fail
        if method == "GET" and path.startswith("/api/people?phone="):       # the API compares ALL digits
            from urllib.parse import unquote
            want = "".join(c for c in unquote(path.split("=", 1)[1]) if c.isdigit())
            return {"people": [p for p in self.people if want and want == "".join(c for c in p.get("phone") or "" if c.isdigit())]}
        if method == "GET" and path.startswith("/api/people?search="):
            from urllib.parse import unquote
            q = unquote(path.split("=", 1)[1]).lower()
            return {"people": [p for p in self.people if q in p["name"].lower()]}
        if method == "POST":
            row = dict(body, id=f"person_{len(self.people) + 1}", phones=[body.get("phone")] if body.get("phone") else [])
            if self.mangle:
                row = self.mangle(row)
            self.people.append(row)
            return {"id": row["id"]}
        if method == "GET" and path.startswith("/api/people/"):
            pid = path.rsplit("/", 1)[1]
            return next((p for p in self.people if p["id"] == pid), {})
        raise AssertionError((method, path))


def test_a_dictated_contact_is_created_and_read_back(P):
    api = FakePeople()
    out = P._save_contact({"name": "Sam  Rivera", "phone": "+1 917 555 0100", "note": "met at the kickoff"}, api=api)
    assert out == "Saved to your contacts: Sam Rivera, +1 917 555 0100 (id person_1)."
    post = [c for c in api.calls if c[0] == "POST"][0][2]
    assert post == {"name": "Sam Rivera", "phone": "+1 917 555 0100", "context": "met at the kickoff",
                    "relationship": "contact", "source": "arturo-call"}


def test_an_existing_phone_or_exact_name_is_not_duplicated(P):
    api = FakePeople([{"id": "person_9", "name": "Sam Rivera", "phone": "+19175550100"}])
    out = P._save_contact({"name": "Samuel Rivera", "phone": "917-555-0100"}, api=api)
    assert out.startswith("Already in your contacts: Sam Rivera") and not [c for c in api.calls if c[0] == "POST"]
    out = P._save_contact({"name": "sam rivera"}, api=api)
    assert out.startswith("Already in your contacts") and not [c for c in api.calls if c[0] == "POST"]


def test_a_row_that_does_not_read_back_is_a_failure(P):
    api = FakePeople(mangle=lambda r: dict(r, phone="+10000000000", phones=["+10000000000"]))
    out = P._save_contact({"name": "Sam Rivera", "phone": "+1 917 555 0100"}, api=api)
    assert out.startswith("FAILED: saved row person_1 does not read back")


def test_no_name_or_no_api_saves_nothing_and_says_so(P):
    assert P._save_contact({"phone": "+1 917 555 0100"}, api=FakePeople()).startswith("NOT RUN")
    out = P._save_contact({"name": "Sam Rivera"}, api=FakePeople(fail=OSError("refused")))
    assert out.startswith("FAILED: could not reach the contacts list")


def test_only_a_read_back_save_backs_im_saving_on_a_call():
    from services.arturo.native import tools
    assert tools.action_ok("save_contact", "Saved to your contacts: Sam Rivera (id person_1).")
    assert not tools.action_ok("save_contact", "Already in your contacts: Sam Rivera (+1, id person_9). Nothing was changed.")
    assert not tools.action_ok("save_contact", "FAILED: could not reach the contacts list (OSError); nothing was saved.")
    assert "save_contact" in tools.CLAIM_BACKERS["save"]


def test_it_is_a_fleet_tool_only(P):
    assert "save_contact" in {t["function"]["name"] for t in P.TOOLS}
    assert "save_contact" not in P._NON_FLEET_ALLOWED


def test_review_cases(P):
    # a bare 10-digit number finds the stored +1 number (no duplicate)
    api = FakePeople([{"id": "person_9", "name": "Sam Rivera", "phone": "+19175550100"}])
    assert P._save_contact({"name": "Samuel Rivera", "phone": "917-555-0100"}, api=api).startswith("Already in your contacts")
    # another country code with the same last 10 digits is a different phone
    api = FakePeople(mangle=lambda r: dict(r, phone="+449175550100", phones=["+449175550100"]))
    assert P._save_contact({"name": "Sam Rivera", "phone": "+1 917 555 0100"}, api=api).startswith("FAILED: saved row")
    # a phone that is not a number is refused before anything is written
    api = FakePeople()
    assert P._save_contact({"name": "Sam Rivera", "phone": "unknown"}, api=api).startswith("NOT RUN")
    assert not api.calls


def test_a_plus_one_number_finds_a_stored_bare_ten_digit_one(P):
    api = FakePeople([{"id": "person_9", "name": "S. Rivera", "phone": "9175550100"}])
    assert P._save_contact({"name": "Sam Rivera", "phone": "+1 917 555 0100"}, api=api).startswith("Already in your contacts")
