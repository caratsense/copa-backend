"""
What the WhatsApp bot does with a sentence rather than a keyword.

parse_message tries _quick_match first and only asks Groq if it comes back
empty. So _quick_match is not merely a fast path - a hit there is final, and a
rule that is too eager silently takes the decision away from the model.

One was. The customer branch tested

    any(w in msg for w in ("ORDER", "CAKE", "BUY", "CHAHIYE", "KARNA"))

BEFORE anything else, as a substring of the upper-cased message. "ORDER" is in
"cancel my order" and in "where is my order" every bit as much as it is in "I
want to order a cake", so all three started a new order: the customer chasing
a cake they had already paid for was shown a list of categories, and the one
trying to cancel had a second order opened on top of the first. The
CHECK_STATUS rule sat underneath and was nearly dead code - "order status"
itself never reached it.

Measured against production on 2026-12-09, before the fix:

    'cancel my order'      -> START_ORDER
    'where is my order'    -> START_ORDER
    'order status please'  -> START_ORDER
    'track my cake'        -> START_ORDER

The fix is ordering, not cleverness: the narrow intents are tested first and
the broad one catches what is left. The tests below are mostly about what must
NOT be caught, because that is the half that regresses silently.

Note for anyone here because the bot "doesn't understand": this is the first
thing to check, ahead of the model and the prompt. The AI parser itself was
verified working against production the same day - the Groq model id was fixed
some time before - so a message going unanswered is far more likely to be a
quick rule answering it wrongly than the model failing.
"""

import pytest

from app.services.gemini_parser import _quick_match


IDLE = {"step": "IDLE"}


def act(message: str, role: str = "customer", context: dict | None = None):
    """The action _quick_match settles on, or None if it defers to the AI."""
    hit = _quick_match(message, role, IDLE if context is None else context)
    return hit["action"] if hit else None


# ─── THE INTENTS THAT WERE BEING SWALLOWED ──────────────────────────────────

@pytest.mark.parametrize("message", [
    "where is my order",
    "Where's my order?",
    "order status please",
    "status",
    "track my cake",
    "mera cake kahan hai",
])
def test_asking_after_an_order_is_not_a_new_order(message):
    assert act(message) == "CHECK_STATUS", message


@pytest.mark.parametrize("message", [
    "cancel my order",
    "please cancel",
    "I want to cancel the order",
])
def test_asking_to_cancel_is_not_a_new_order(message):
    """
    The worst of the four. Somebody trying to get out of an order was being
    walked into another one.
    """
    assert act(message) == "CANCEL_ORDER", message


# ─── AND THE INTENT THAT WAS ALWAYS RIGHT, STILL RIGHT ──────────────────────

@pytest.mark.parametrize("message", [
    "i want to order a cake",
    "cake chahiye",
    "I'd like to buy a birthday cake",
    "order karna hai",
])
def test_wanting_a_cake_still_starts_an_order(message):
    assert act(message) == "START_ORDER", message


def test_the_exact_keywords_are_untouched(message=None):
    """The words the bot itself tells people to type."""
    assert act("CANCEL") == "CANCEL_ORDER"
    assert act("CONFIRM") == "CONFIRM_ORDER"
    assert act("YES") == "CONFIRM_ORDER"
    assert act("MENU") == "VIEW_MENU"
    assert act("hi") == "WELCOME"
    assert act("1") == "START_ORDER"
    assert act("2") == "CHECK_STATUS"


# ─── WHAT MUST STILL REACH THE MODEL ────────────────────────────────────────

@pytest.mark.parametrize("message", [
    "where are you located",
    "what time do you shut today",
    "is anything available without egg",
    "do you deliver to Indira Nagar",
])
def test_a_real_question_is_left_to_the_ai(message):
    """
    The half of this that regresses quietly.

    Every word added to a quick rule is a sentence the model no longer gets to
    read. "WHERE" was deliberately left out of the status rule for exactly
    this reason: "where are you located" is a question about the shop. If one
    of these starts matching, the bot has stopped being able to hold a
    conversation and nothing will fail loudly.
    """
    assert act(message) is None, message


def test_a_cancellation_question_is_not_a_cancellation_mid_order():
    """
    Scoped to IDLE. A customer part-way through choosing a cake is handled by
    the step machine, and only the bare word CANCEL gets them out of it.
    """
    mid = {"step": "SELECT_PRODUCT"}
    assert act("cancel my order", context=mid) is None
    assert act("CANCEL", context=mid) == "CANCEL_ORDER"
