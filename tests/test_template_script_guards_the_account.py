"""
The template creator must refuse an account that is not this shop's.

WHY
---
A Meta app can have more than one number attached: the shop's own, and the
+1 555 test number Meta provides. The API Setup page shows a WhatsApp Business
Account id that CHANGES with the From dropdown, and the test number's id is
real, valid and authenticates fine — it simply holds none of this shop's
templates. On 28 November that id was the one to hand, and a dry run against
it listed five "jaspers_market_*" samples and claimed all twenty-two of the
shop's templates were missing. Submitting would have created them on a sandbox
account, and nothing would have changed for a single customer.

The tell is cheap and certain: ask the account which phone numbers it owns and
look for the one in WHATSAPP_PHONE_ID.
"""

import httpx
import pytest

from scripts import create_wa_templates as creator


class Reply:
    def __init__(self, payload, status=200):
        self._payload = payload
        self.status_code = status

    def json(self):
        return self._payload

    def raise_for_status(self):
        pass


OURS = "1281261415067206"          # the shop's number, as production has it
THEIRS = "106540352242922"         # Meta's +1 555 test number

WRONG_ACCOUNT = {"data": [
    {"id": THEIRS, "display_phone_number": "+1 555-673-7288",
     "verified_name": "Test Number"},
]}
RIGHT_ACCOUNT = {"data": [
    {"id": OURS, "display_phone_number": "+91 99844 44337",
     "verified_name": "Cake O' Clock"},
]}


@pytest.fixture(autouse=True)
def configured(monkeypatch):
    s = creator.get_settings()
    monkeypatch.setattr(s, "WHATSAPP_TOKEN", "test-token", raising=False)
    monkeypatch.setattr(s, "WHATSAPP_PHONE_ID", OURS, raising=False)
    return s


def route(monkeypatch, phone_numbers, templates=None, posted=None):
    """Answer the two GETs the script makes, and record any POST."""
    def fake_get(url, **kw):
        if "phone_numbers" in url:
            return Reply(phone_numbers)
        if "message_templates" in url:
            return Reply(templates or {"data": []})
        raise AssertionError(f"unexpected GET {url}")

    def fake_post(url, **kw):
        (posted if posted is not None else []).append(kw.get("json"))
        return Reply({"id": "1", "status": "PENDING"})

    monkeypatch.setattr(httpx, "get", fake_get)
    monkeypatch.setattr(httpx, "post", fake_post)


def test_it_refuses_an_account_that_does_not_own_our_number(monkeypatch, capsys):
    route(monkeypatch, WRONG_ACCOUNT)
    monkeypatch.setattr("sys.argv", ["x", "--waba", "1067509339140992", "--apply"])

    assert creator.main() == 2

    out = capsys.readouterr().out
    assert "does not own the number this shop sends from" in out
    assert "Test Number" in out, "say what the account actually holds"


def test_refusing_sends_nothing(monkeypatch):
    posted: list = []
    route(monkeypatch, WRONG_ACCOUNT, posted=posted)
    monkeypatch.setattr("sys.argv", ["x", "--waba", "123", "--apply"])

    creator.main()

    assert posted == [], "refusing must not submit a single template"


def test_the_right_account_is_confirmed_and_proceeds(monkeypatch, capsys):
    route(monkeypatch, RIGHT_ACCOUNT)
    monkeypatch.setattr("sys.argv", ["x", "--waba", "999"])

    creator.main()

    out = capsys.readouterr().out
    assert "owns the number the shop sends from" in out
    assert "to create" in out, "it should go on to report what is missing"


def test_force_overrides_deliberately(monkeypatch):
    """An escape hatch, because a number can legitimately move between accounts."""
    posted: list = []
    route(monkeypatch, WRONG_ACCOUNT, posted=posted)
    monkeypatch.setattr(
        "sys.argv", ["x", "--waba", "123", "--apply", "--force", "--only", "order_confirmation"])

    creator.main()

    assert len(posted) == 1
    assert posted[0]["name"] == "order_confirmation"


def test_an_account_with_no_numbers_is_still_refused(monkeypatch, capsys):
    route(monkeypatch, {"data": []})
    monkeypatch.setattr("sys.argv", ["x", "--waba", "123"])

    assert creator.main() == 2
    assert "none" in capsys.readouterr().out
