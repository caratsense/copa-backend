"""
The bot answering a question instead of selling.

Measured against production on 2026-12-10, calling the live Groq API with the
real key, three things were wrong at once and they compounded:

    'what is the price of a 1kg chocolate cake'
        -> START_ORDER        (never reached the model at all)

    'do you have anything eggless?'
        -> "We do not have eggless cakes available yet."   IN HINDI, AND FALSE
           Twenty-five of the sixty-nine cakes on sale are eggless.

    'kitna time lagta hai delivery mein'
        -> "2-3 hours if ordered the same morning by 10"    INVENTED
           while business_info() told it "minimum 24 hours advance notice",
           which was itself wrong: the kitchen's floor is three.

The causes were separate and each is tested here:

  1. _quick_match's broad rule tested "CAKE" and "ORDER" as substrings, so the
     commonest question a bakery is asked - how much is it - was answered by
     opening an order form. A question now defers to the model.

  2. The prompt was handed `json.dumps(products[:8])`: eight rows carrying no
     dietary information, because the catalogue never collected any. Asked
     about eggless, the model had nothing to read and guessed. The menu now
     carries the dietary tags and is not truncated.

  3. business_info() had the lead time written into it as a literal, and it
     had drifted a long way from store_hours. It is read now.

These are tests about the PROMPT and the ROUTING, not about the model. They do
not call Groq: what a model says is not a thing to assert on, but what it is
told is, and every one of the three faults above was in what it was told.
"""

import pytest

from app.services.gemini_parser import (
    _looks_like_a_question,
    _menu_for_prompt,
    _quick_match,
    business_info,
)

IDLE = {"step": "IDLE"}


def act(message: str, context: dict | None = None):
    """The action _quick_match settles on, or None if it defers to the AI."""
    hit = _quick_match(message, "customer", IDLE if context is None else context)
    return hit["action"] if hit else None


# ─── A QUESTION IS NOT AN ORDER ─────────────────────────────────────────────

@pytest.mark.parametrize("message", [
    "what is the price of a 1kg chocolate cake",
    "how much is a chocolate cake",
    "kitna hai chocolate cake",
    "price of birthday cake?",
    "do you have anything eggless?",
    "do you deliver to Gomti Nagar",
    "which cakes are sugar free",
    "kya aap eggless cake banate ho",
    "how long does delivery take",
    "is there any cake under 1000",
])
def test_a_question_is_handed_to_the_model(message):
    """
    None means _quick_match declined, which is how a message reaches the AI.

    Every one of these contains ORDER, CAKE or BUY somewhere, or would have
    fallen to the broad rule anyway; all of them used to come back
    START_ORDER.
    """
    assert act(message) is None, f"{message!r} was answered by a keyword rule"


# ─── AND AN ORDER IS STILL AN ORDER ─────────────────────────────────────────

@pytest.mark.parametrize("message", [
    "I want to order a cake",
    "cake chahiye",
    "order karna hai",
    "I would like to buy a cake",
])
def test_wanting_a_cake_still_starts_an_order(message):
    """The guard must not take the ordinary case with it."""
    assert act(message) == "START_ORDER", message


@pytest.mark.parametrize("message,expected", [
    ("where is my order", "CHECK_STATUS"),
    ("cancel my order", "CANCEL_ORDER"),
    ("hi", "WELCOME"),
    ("3", "VIEW_MENU"),
])
def test_the_other_intents_are_untouched(message, expected):
    assert act(message) == expected, message


def test_a_question_mark_alone_is_enough():
    """Nobody writes 'what' before 'chocolate cake?' on WhatsApp."""
    assert _looks_like_a_question("CHOCOLATE CAKE?")
    assert not _looks_like_a_question("CHOCOLATE CAKE")


# ─── WHAT THE MODEL IS TOLD ABOUT THE MENU ──────────────────────────────────

MENU = [
    {"name": "Vanilla Strawberry Cloud Cake", "section": "Seasonal",
     "base_price": 850, "pricing_unit": "fixed",
     "options": [{"label": "350g", "price": 850}, {"label": "1kg", "price": 2400}],
     "tags": ["contains-egg"]},
    {"name": "Belgian Chocolate Cake", "section": "Chocolate Celebration",
     "base_price": 2200, "pricing_unit": "kg", "options": [], "tags": ["eggless"]},
    {"name": "Baileys Coffee Mousse Cake", "section": "Specialty",
     "base_price": 2400, "pricing_unit": "kg", "options": [],
     "tags": ["contains-alcohol", "eggless"]},
]


def test_the_menu_says_which_cakes_are_eggless():
    """The single fact whose absence made the bot refuse a sale."""
    menu = _menu_for_prompt(MENU)
    assert "Belgian Chocolate Cake" in menu
    assert "eggless" in menu
    assert "contains egg" in menu


def test_a_cake_with_sizes_is_priced_by_size():
    menu = _menu_for_prompt(MENU)
    assert "350g Rs850" in menu and "1kg Rs2400" in menu


def test_a_per_kg_cake_says_per_kg():
    """Rs2200 and Rs2200/kg are very different promises to a customer."""
    assert "Rs2200/kg" in _menu_for_prompt(MENU)


def test_alcohol_is_declared():
    assert "contains alcohol" in _menu_for_prompt(MENU)


def test_the_whole_menu_goes_in_not_the_first_eight():
    """
    It used to be products[:8]. Anything from the ninth cake down did not
    exist as far as the assistant was concerned - including, after the
    December menu landed, most of the winter range.
    """
    many = [dict(MENU[1], name=f"Cake {i}") for i in range(30)]
    menu = _menu_for_prompt(many)
    assert "Cake 29" in menu
    assert len(menu.splitlines()) == 30


def test_an_empty_menu_tells_the_model_to_check_rather_than_guess():
    assert "guess" in _menu_for_prompt([]).lower()


# ─── WHAT THE MODEL IS TOLD ABOUT TIMING ────────────────────────────────────

def test_the_lead_time_comes_from_store_hours():
    """
    Not a literal in the prompt. It said 24 hours while the kitchen's floor
    was three, so the assistant turned away same-day orders for months.
    """
    from app.services import store_hours

    info = business_info()
    assert f"{store_hours.MENU_MIN_LEAD_HOURS} hours" in info
    assert f"{store_hours.CUSTOM_MIN_LEAD_HOURS} hours" in info
    assert "24 hours" not in info


def test_business_info_still_refuses_to_hand_out_a_phone_number():
    """Guarded elsewhere too; repeated here because this prompt is where it leaks."""
    info = business_info().lower()
    assert "do not" in info or "not have a phone" in info


def test_business_info_works_without_a_session():
    """Callers that have no db - the tests above, and wa_escalation - must not break."""
    assert business_info(None)


# ─── THE REQUEST BODY ───────────────────────────────────────────────────────
#
# Measured against the live model on 2026-12-10, 'what is the price of a 1kg
# chocolate cake' returned HTTP 400 json_validate_failed twice over:
#
#   at max_tokens=300   "max completion tokens reached before generating a
#                        valid document"
#   at max_tokens=700   failed_generation: ""   (nothing at all)
#
# gpt-oss is a reasoning model and the thinking is billed against the same
# cap. The same question cost 427 completion tokens at the default effort and
# 174 at "low" - and answered better, because quoting a price off a list in
# the prompt is not a reasoning problem. Both knobs are tested because either
# one alone leaves the failure reachable.

class _Captured(Exception):
    """Carries the request body out of the fake transport."""

    def __init__(self, body):
        self.body = body


def _body_for(monkeypatch, message="how much is a chocolate cake"):
    import app.services.gemini_parser as gp

    def fake_post(url, headers=None, json=None, timeout=None):
        raise _Captured(json)

    monkeypatch.setattr(gp.httpx, "post", fake_post)
    try:
        gp._groq_parse(message, "customer", {"step": "IDLE", "products": MENU})
    except _Captured as c:
        return c.body
    raise AssertionError("the request was never made")


def test_there_is_room_to_finish_the_json(monkeypatch):
    assert _body_for(monkeypatch)["max_tokens"] >= 700


def test_the_model_is_told_not_to_think_too_hard(monkeypatch):
    from app.config import get_settings

    effort = get_settings().GROQ_REASONING_EFFORT
    body = _body_for(monkeypatch)
    assert body.get("reasoning_effort") == effort


def test_reasoning_effort_is_dropped_when_blank(monkeypatch):
    """
    Only reasoning models accept the parameter. Pointing GROQ_CHAT_MODEL at
    one that does not must not need a code change - blanking the setting
    removes it from the request.
    """
    import app.services.gemini_parser as gp

    monkeypatch.setattr(gp.settings, "GROQ_REASONING_EFFORT", "", raising=False)
    assert "reasoning_effort" not in _body_for(monkeypatch)


def test_json_is_still_demanded(monkeypatch):
    assert _body_for(monkeypatch)["response_format"] == {"type": "json_object"}


def test_the_menu_reaches_the_model(monkeypatch):
    """The whole point: the prompt must carry the cakes and their dietary tags."""
    system = _body_for(monkeypatch)["messages"][0]["content"]
    assert "Belgian Chocolate Cake" in system
    assert "eggless" in system
    assert "NEVER INVENT A FACT" in system
