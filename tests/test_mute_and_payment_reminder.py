"""
Two controls the shop asked for, and the ways each could quietly misbehave.

MUTING AN ORDER
---------------
Some orders are being handled by voice, placed twice by mistake, or belong to
a customer who has asked not to be messaged about them. Muting stops the
automatic messages reaching that customer.

The danger in a feature whose whole job is silence is that it silences more
than it was asked to. Muting must not stop the admin, the baker or the rider
hearing about the order — the cake still has to be made, and hiding it from
the kitchen would turn "don't text this customer" into a lost order.

SENDING THE REMINDER AGAIN
--------------------------
The automatic payment chase goes out once, an hour after the order is placed,
and then never again — deliberately, so nobody is chased by a machine every
quarter of an hour. That left the shop with no way to ask a second time except
to retype the message by hand.

The button sends the same template with the same pay link. What it must not do
is tell anyone a reminder went out when it did not: a muted order, a customer
with no opt-in and a template Meta refuses all look like success from the
caller's side unless the outbox is read back.
"""

from datetime import timedelta

import pytest

from app.models.order import OrderStatus, PaymentStatus
from app.models.user import UserRole
from app.models.whatsapp_message import WhatsAppMessage, WhatsAppMessageStatus
from app.services.wa_reminders import run_due_reminders, send_payment_chase

from tests.conftest import auth, make_order, make_user


@pytest.fixture(autouse=True)
def whatsapp_on(wa_secret):
    """
    These tests are about which messages go out, so WhatsApp has to be on.

    With it off every send is SKIPPED for that reason alone, and a test
    asserting "the customer was skipped" would pass whether or not muting
    worked. conftest's autouse `sent_messages` still stubs the HTTP boundary,
    so nothing reaches Meta.
    """
    return wa_secret


@pytest.fixture
def people(db):
    def opted(name, role, phone):
        u = make_user(db, name, role, phone=phone)
        u.whatsapp_opt_in = True
        db.commit()
        return u

    return {
        "customer": opted("Shilpa", UserRole.CUSTOMER, "+917080419999"),
        "admin": opted("Shriya", UserRole.ADMIN, "+919554444462"),
    }


@pytest.fixture
def unpaid(db, people):
    """An order placed two hours ago and still not paid for."""
    order = make_order(db, people["customer"], status=OrderStatus.RECEIVED,
                       fulfilment="PICKUP")
    order.payment_method = "ONLINE"
    order.payment_status = PaymentStatus.PENDING
    db.commit()
    return order


def rows(db, order_id, role=None):
    q = db.query(WhatsAppMessage).filter(WhatsAppMessage.order_id == order_id)
    if role:
        q = q.filter(WhatsAppMessage.recipient_role == role)
    return q.order_by(WhatsAppMessage.id.asc()).all()


# ── Muting ───────────────────────────────────────────────────────────────


def test_a_muted_order_sends_the_customer_nothing(db, people, unpaid):
    unpaid.messages_muted = True
    db.commit()

    send_payment_chase(db, unpaid)

    customer_rows = rows(db, unpaid.id, "customer")
    assert len(customer_rows) == 1, "the intent should still be recorded"
    assert customer_rows[0].status == WhatsAppMessageStatus.SKIPPED
    assert "muted" in (customer_rows[0].last_error or "")


def test_muting_does_not_silence_the_shop_itself(db, people, unpaid):
    """
    The one way this feature could do real damage.

    Muting is about the customer. If it also stopped the admin copy, muting an
    order would hide it from the people who have to make the cake, and "don't
    text this customer" would quietly become "lose this order".
    """
    unpaid.messages_muted = True
    db.commit()

    send_payment_chase(db, unpaid)

    admin_rows = rows(db, unpaid.id, "admin")
    assert admin_rows, "the shop must still be told about a muted order"
    assert all(r.status != WhatsAppMessageStatus.SKIPPED for r in admin_rows)


def test_an_unmuted_order_is_unaffected(db, people, unpaid):
    send_payment_chase(db, unpaid)
    customer_rows = rows(db, unpaid.id, "customer")
    assert len(customer_rows) == 1
    assert customer_rows[0].status != WhatsAppMessageStatus.SKIPPED
    assert "muted" not in (customer_rows[0].last_error or "")


def test_muting_survives_the_automatic_sweep(db, people, unpaid):
    """The sweep is what would otherwise message a muted customer on a clock."""
    unpaid.messages_muted = True
    db.commit()

    run_due_reminders(db)

    assert all(
        r.status == WhatsAppMessageStatus.SKIPPED
        for r in rows(db, unpaid.id, "customer")
    )


def test_the_admin_can_mute_and_unmute(client, db, people, unpaid):
    admin = people["admin"]

    r = client.patch(f"/orders/{unpaid.id}/mute", json={"muted": True}, headers=auth(admin))
    assert r.status_code == 200, r.text
    assert r.json()["messages_muted"] is True

    r = client.patch(f"/orders/{unpaid.id}/mute", json={"muted": False}, headers=auth(admin))
    assert r.status_code == 200
    assert r.json()["messages_muted"] is False


def test_muting_is_recorded_on_the_timeline(client, db, people, unpaid):
    """
    "Why was this customer never told?" needs an answer that is not guesswork.
    """
    from app.models.event import OrderEvent

    client.patch(f"/orders/{unpaid.id}/mute", json={"muted": True},
                 headers=auth(people["admin"]))

    kinds = [e.event_type for e in
             db.query(OrderEvent).filter(OrderEvent.order_id == unpaid.id).all()]
    assert "ORDER_MESSAGES_MUTED" in kinds


def test_a_customer_cannot_mute_their_own_order(client, db, people, unpaid):
    r = client.patch(f"/orders/{unpaid.id}/mute", json={"muted": True},
                     headers=auth(people["customer"]))
    assert r.status_code in (401, 403)


def test_the_customer_view_does_not_mention_muting(client, db, people, unpaid):
    """
    Telling a customer the shop has stopped messaging them about their order is
    both alarming and useless to them.
    """
    unpaid.messages_muted = True
    db.commit()

    r = client.get(f"/orders/track/{unpaid.id}", headers=auth(people["customer"]))
    assert r.status_code == 200, r.text
    assert "messages_muted" not in r.json()


# ── Sending the reminder again ───────────────────────────────────────────


def test_the_button_sends_even_though_one_already_went(db, people, unpaid):
    """
    The whole point. The automatic chase is once-only; a person who has looked
    at the order and decided to ask again is not a machine on a timer, and the
    once-only rule must not be the reason they cannot.
    """
    assert send_payment_chase(db, unpaid) is True
    assert send_payment_chase(db, unpaid) is False, "automatic chase repeats"

    assert send_payment_chase(db, unpaid, force=True) is True
    assert len(rows(db, unpaid.id, "customer")) == 2


def test_a_forced_reminder_does_not_text_the_shop_about_itself(db, people, unpaid):
    send_payment_chase(db, unpaid, force=True)
    assert rows(db, unpaid.id, "admin") == []


def test_the_endpoint_reports_that_it_sent(client, db, people, unpaid):
    r = client.post(f"/orders/{unpaid.id}/payment-reminder", headers=auth(people["admin"]))
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["sent"] is True
    assert body["detail"]


def test_a_muted_order_reports_why_rather_than_claiming_success(client, db, people, unpaid):
    """
    The failure that would matter most: the admin presses the button, is told
    it is done, and the customer never hears a thing.
    """
    unpaid.messages_muted = True
    db.commit()

    r = client.post(f"/orders/{unpaid.id}/payment-reminder", headers=auth(people["admin"]))
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["sent"] is False
    assert "muted" in body["detail"].lower()


def test_a_customer_with_no_opt_in_reports_why(client, db, people, unpaid):
    people["customer"].whatsapp_opt_in = False
    db.commit()

    body = client.post(f"/orders/{unpaid.id}/payment-reminder",
                       headers=auth(people["admin"])).json()
    assert body["sent"] is False
    assert "opt-in" in body["detail"].lower()


def test_a_paid_order_is_refused(client, db, people, unpaid):
    """
    "We have not received your payment", sent to somebody who has paid, is
    worse than sending nothing — and the button sits beside Mark as Paid.
    """
    unpaid.payment_status = PaymentStatus.PAID
    db.commit()

    r = client.post(f"/orders/{unpaid.id}/payment-reminder", headers=auth(people["admin"]))
    assert r.status_code == 400
    assert rows(db, unpaid.id, "customer") == []


def test_a_missing_order_is_a_404(client, db, people):
    r = client.post("/orders/999999/payment-reminder", headers=auth(people["admin"]))
    assert r.status_code == 404


def test_a_customer_cannot_send_themselves_a_reminder(client, db, people, unpaid):
    r = client.post(f"/orders/{unpaid.id}/payment-reminder",
                    headers=auth(people["customer"]))
    assert r.status_code in (401, 403)
