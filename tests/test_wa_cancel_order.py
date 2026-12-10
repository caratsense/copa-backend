"""
Calling off a placed order over WhatsApp.

The bot could not do it. CANCEL_ORDER existed, and all it ever did was throw
away a half-finished conversation - so a customer with a real order typed
"cancel my order" and was told:

    "Nothing to cancel - reply 1 whenever you would like to order."

which is the shop appearing to lose their order. Every cancellation was being
taken by hand instead.

The rules are not re-stated here. order_service.why_not_cancellable owns them
and the website's endpoint asks the same function, because the dangerous
direction for the two to drift is the bot taking a paid cake off the board.

What this file is mostly about is the half that is easy to get wrong: a
destructive action reached by typing one word. It asks first, it only acts on
an explicit yes, it re-checks the order at the moment of the yes rather than
trusting what it put in the conversation state, and it will not touch somebody
else's order however the number arrives.
"""

import pytest

from app.models.order import OrderStatus, PaymentStatus
from app.services import wa_customer_flow as flow

from tests.conftest import make_order

PHONE = "919999900001"


@pytest.fixture(autouse=True)
def _clean_state():
    flow._clear_state(PHONE)
    yield
    flow._clear_state(PHONE)


def say(message, user):
    """One message to the bot, as this customer."""
    return flow._reply_to_customer(PHONE, message, user)


# ─── THE ORDINARY CASE ──────────────────────────────────────────────────────

def test_one_cancellable_order_is_offered_by_name(db, customer):
    order = make_order(db, customer, status=OrderStatus.RECEIVED)

    reply = say("cancel my order", customer)

    assert f"#{order.id}" in reply
    assert "yes" in reply.lower()
    # Nothing has happened yet. Asking is not doing.
    db.refresh(order)
    assert order.status == OrderStatus.RECEIVED
    assert flow._get_state(PHONE)["step"] == "CANCEL_CONFIRM"


def test_yes_cancels_it(db, customer):
    order = make_order(db, customer, status=OrderStatus.RECEIVED)

    say("cancel my order", customer)
    reply = say("yes", customer)

    db.refresh(order)
    assert order.status == OrderStatus.CANCELLED
    assert f"#{order.id}" in reply and "cancelled" in reply.lower()
    assert flow._get_state(PHONE)["step"] == "IDLE"


@pytest.mark.parametrize("answer", ["no", "wait", "actually leave it", "hmm"])
def test_only_an_explicit_yes_cancels(db, customer, answer):
    """
    A cake is not something to call off on an ambiguous reply. Anything that
    is not a yes leaves the order alone and says so with the number in it, so
    the customer can see nothing happened.
    """
    order = make_order(db, customer, status=OrderStatus.RECEIVED)

    say("cancel my order", customer)
    reply = say(answer, customer)

    db.refresh(order)
    assert order.status == OrderStatus.RECEIVED
    assert "NOT been cancelled" in reply
    assert flow._get_state(PHONE)["step"] == "IDLE"


# ─── THE RULES, WHICH ARE THE WEBSITE'S RULES ───────────────────────────────

def test_a_paid_order_is_not_cancelled_by_a_message(db, customer):
    """Cancelling a paid order is a refund, which is the shop's decision."""
    order = make_order(db, customer, status=OrderStatus.CONFIRMED)
    order.payment_status = PaymentStatus.PAID
    db.commit()

    reply = say("cancel my order", customer)

    db.refresh(order)
    assert order.status == OrderStatus.CONFIRMED
    assert "refund" in reply.lower()


def test_a_cake_already_being_made_is_not_cancelled_by_a_message(db, customer):
    order = make_order(db, customer, status=OrderStatus.IN_PRODUCTION)

    reply = say("cancel my order", customer)

    db.refresh(order)
    assert order.status == OrderStatus.IN_PRODUCTION
    assert "already started" in reply.lower()


def test_the_rules_are_rechecked_at_the_moment_of_the_yes(db, customer):
    """
    Minutes pass between the question and the answer, and the kitchen does not
    wait. Trusting the id put into the conversation state would cancel a cake
    that had started since.
    """
    order = make_order(db, customer, status=OrderStatus.RECEIVED)
    say("cancel my order", customer)

    order.status = OrderStatus.IN_PRODUCTION
    db.commit()
    reply = say("yes", customer)

    db.refresh(order)
    assert order.status == OrderStatus.IN_PRODUCTION
    assert "can't be cancelled" in reply.lower()


# ─── SOMEBODY ELSE'S ORDER ──────────────────────────────────────────────────

def test_the_bot_will_not_cancel_a_strangers_order(db, customer, other_customer):
    """
    An order id is a small number. The status lookup beside this one was once
    exploitable in exactly this way - any WhatsApp number could read any
    order by guessing - so the query is scoped to the sender, not the id.
    """
    theirs = make_order(db, other_customer, status=OrderStatus.RECEIVED)

    reply = flow._cancel_it(db, PHONE, theirs.id, customer)

    db.refresh(theirs)
    assert theirs.status == OrderStatus.RECEIVED
    assert "couldn't find" in reply.lower()


def test_a_signed_out_number_is_offered_nothing(db):
    """No user, no orders - and certainly not somebody else's."""
    reply = say("cancel my order", None)

    assert "no open orders" in reply.lower()


# ─── MORE THAN ONE ──────────────────────────────────────────────────────────

def test_several_orders_are_listed_to_choose_from(db, customer):
    a = make_order(db, customer, status=OrderStatus.RECEIVED)
    b = make_order(db, customer, status=OrderStatus.CONFIRMED)

    reply = say("cancel my order", customer)

    assert str(a.id) in reply and str(b.id) in reply
    assert flow._get_state(PHONE)["step"] == "CANCEL_WHICH"
    db.refresh(a), db.refresh(b)
    assert a.status == OrderStatus.RECEIVED and b.status == OrderStatus.CONFIRMED


def test_picking_one_of_them_cancels_only_that_one(db, customer):
    a = make_order(db, customer, status=OrderStatus.RECEIVED)
    b = make_order(db, customer, status=OrderStatus.CONFIRMED)

    say("cancel my order", customer)
    say(str(b.id), customer)

    db.refresh(a), db.refresh(b)
    assert b.status == OrderStatus.CANCELLED
    assert a.status == OrderStatus.RECEIVED


def test_a_number_that_was_not_offered_is_refused(db, customer, other_customer):
    """Typing a number at this step must not become a way to name any order."""
    mine = make_order(db, customer, status=OrderStatus.RECEIVED)
    mine_too = make_order(db, customer, status=OrderStatus.CONFIRMED)
    theirs = make_order(db, other_customer, status=OrderStatus.RECEIVED)

    say("cancel my order", customer)
    reply = say(str(theirs.id), customer)

    db.refresh(theirs)
    assert theirs.status == OrderStatus.RECEIVED
    assert str(mine.id) in reply and str(mine_too.id) in reply


# ─── THE OTHER MEANING OF THE WORD ──────────────────────────────────────────

def test_cancel_mid_conversation_still_abandons_the_draft(db, customer):
    """
    The bot tells people to type *cancel* to get out of a step, so that has to
    stay instant and unconditional - and must not go anywhere near a placed
    order.
    """
    placed = make_order(db, customer, status=OrderStatus.RECEIVED)
    flow._set_state(PHONE, {"step": "SELECT_SIZE", "product": {"name": "x"}})

    reply = say("cancel", customer)

    assert flow._get_state(PHONE)["step"] == "IDLE"
    assert "cancelled" in reply.lower()
    db.refresh(placed)
    assert placed.status == OrderStatus.RECEIVED, "the placed order was touched"


def test_the_draft_reply_points_at_the_other_meaning(db, customer):
    """
    Someone who typed cancel meaning their real order, mid-draft, gets told
    how to say that - otherwise they are told "nothing was ordered" while
    holding an order, which is the original bug wearing a new hat.
    """
    flow._set_state(PHONE, {"step": "SELECT_SIZE", "product": {"name": "x"}})

    reply = say("cancel", customer)

    assert "cancel order" in reply.lower()


# ─── NOTHING TO DO ──────────────────────────────────────────────────────────

def test_no_orders_at_all_says_so_plainly(db, customer):
    reply = say("cancel my order", customer)

    assert "no open orders" in reply.lower()
    assert flow._get_state(PHONE)["step"] == "IDLE"
