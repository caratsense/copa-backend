"""
Three changes the shop asked for in December 2026, and what each one broke.

1. A DESIGN REFERENCE IS NO LONGER OPTIONAL ON A BUILT CAKE
-----------------------------------------------------------
Build a Cake used to take "(optional)" at its word: a customer could describe
a cake in a size and a flavour and nothing else, and the kitchen got a line of
text. Cakes came out wrong. The picture is now part of the order.

The interesting half is what is NOT refused. _attach_design_reference has
carried this warning since the day it was written: a reference whose file has
gone leaves a note and never refuses the order, because the last thing to
stand between a customer and a placed order on account of a photograph cost a
real sale. So the new rule tests "did they give us a reference", not "is the
file still on disk" — somebody who supplied nothing is on the page and can fix
it, somebody whose upload we lost cannot. Both directions are pinned below.

And it applies to BUILT cakes only. A cake off the menu is photographed
already; requiring a reference for one would stop the WhatsApp bot dead, since
the bot skips pricing rows and never asks for a picture.

2. TWO LEAD TIMES INSTEAD OF ONE
--------------------------------
There was a single MIN_LEAD_HOURS = 5 for everything, which was too long for a
cake off the menu and too short for one designed from a customer's picture.
Now: three hours for the menu, six for the builder, and a built cake for today
has to be ordered before 1 PM — six hours from 4 PM is a cake being decorated
at ten at night.

3. THE KITCHEN'S COPY OF AN ORDER HAS NO MONEY IN IT
----------------------------------------------------
The baker's screen never drew the prices, which read as "the baker does not
see the money". It wasn't: /baker/my-queue answered with OrderRead, the full
admin payload, totals and per-line prices and all, and simply wasn't rendering
them. Anybody opening the network tab had them. The money is now absent from
the payload rather than undrawn, and absent rather than zeroed — a
`total_price: 0.0` is a number that can be rendered and believed.
"""

from datetime import datetime, time, timedelta, timezone

import pytest

from app.models.order import Order, OrderStatus
from app.models.pricing import DesignRule, RushRule, SizeRule
from app.models.product import PRICING_ROW_TAG, Product
from app.models.user import UserRole
from app.services.store_hours import (
    CUSTOM_MIN_LEAD_HOURS,
    CUSTOM_SAME_DAY_CUTOFF,
    IST,
    MENU_MIN_LEAD_HOURS,
    earliest_delivery_time,
)

from tests.conftest import auth, make_user


# Well-formed, and no file behind it. This is the shape app.core.uploads
# writes: /media/ref_<24 hex>_<8 hex>.<ext>.
A_REFERENCE = "/media/ref_" + "ab" * 12 + "_cdef0123.jpg"


@pytest.fixture
def rules(db):
    """The zero-cost rules the builder quotes against."""
    db.add_all([
        SizeRule(name="1kg", multiplier=1.0, is_active=True),
        DesignRule(name="Basic Cream Finish", cost=0.0, is_active=True),
        RushRule(name="Standard (24hr+)", cost=0.0, is_active=True),
    ])
    db.commit()


@pytest.fixture
def built_cake(db, rules):
    """A builder sponge — a pricing row, which is what makes it a built cake."""
    product = Product(name="Vanilla Base Cake", category="vanilla-base",
                      base_price=2250.0, is_available=True,
                      tags=[PRICING_ROW_TAG])
    db.add(product)
    db.commit()
    db.refresh(product)
    return product


@pytest.fixture
def menu_cake(db, rules):
    """An ordinary cake off the menu. No tags, so not a pricing row."""
    product = Product(name="Blueberry Lemon Curd Cake", category="vanilla-celebration",
                      base_price=2450.0, is_available=True)
    db.add(product)
    db.commit()
    db.refresh(product)
    return product


def _body(product_id, reference=None, delivery_time=None):
    customization = {
        "size": "1kg", "flavor": "", "design": "Basic Cream Finish",
        "addons": [], "rush": "Standard (24hr+)", "message": "",
    }
    if reference is not None:
        customization["reference_url"] = reference
    body = {
        "fulfilment": "PICKUP",
        "payment_method": "ONLINE",
        "items": [{"product_id": product_id, "quantity": 1,
                   "customization": customization}],
    }
    if delivery_time is not None:
        body["delivery_time"] = delivery_time.isoformat()
    return body


def _in_hours(hours):
    """A delivery time `hours` from now, in IST, well inside opening hours."""
    return datetime.now(IST) + timedelta(hours=hours)


# ─── 1. THE REFERENCE ────────────────────────────────────────────────────────

def test_a_built_cake_without_a_reference_is_refused(client, customer, built_cake):
    res = client.post("/orders", json=_body(built_cake.id), headers=auth(customer))
    assert res.status_code == 400, res.text
    # The message has to say what to do about it, on the page that can.
    assert "design reference" in res.json()["detail"].lower()
    assert "build a cake" in res.json()["detail"].lower()


def test_a_cake_off_the_menu_still_needs_no_reference(client, customer, menu_cake):
    """
    The rule is scoped to the builder.

    If this ever fails, WhatsApp ordering has stopped working too: the bot
    sells menu cakes and has no way to ask for a picture.
    """
    res = client.post("/orders", json=_body(menu_cake.id), headers=auth(customer))
    assert res.status_code in (200, 201), res.text


def test_a_reference_whose_picture_never_arrived_still_places_the_order(
    client, db, customer, built_cake,
):
    """
    The direction that was learned the hard way.

    The customer did their part. Refusing them because our file is missing
    punishes the wrong person, and they have no way to put it right — whereas
    the kitchen gets a note telling them to ask for the picture.
    """
    res = client.post("/orders", json=_body(built_cake.id, reference=A_REFERENCE),
                      headers=auth(customer))
    assert res.status_code in (200, 201), res.text

    order_id = res.json()["id"]
    from app.models.order_attachment import AttachmentKind, OrderAttachment
    notes = db.query(OrderAttachment).filter(
        OrderAttachment.order_id == order_id,
        OrderAttachment.kind == AttachmentKind.NOTE,
    ).all()
    assert any("did not reach us" in (n.body or "") for n in notes), \
        "the kitchen must be told to ask for the picture"


# ─── 2. THE TWO LEAD TIMES ───────────────────────────────────────────────────

def test_the_menu_needs_three_hours_and_the_builder_six():
    assert MENU_MIN_LEAD_HOURS == 3
    assert CUSTOM_MIN_LEAD_HOURS == 6
    assert CUSTOM_SAME_DAY_CUTOFF == time(13, 0)


def test_a_menu_cake_three_hours_out_is_accepted(client, customer, menu_cake):
    res = client.post("/orders", json=_body(menu_cake.id, delivery_time=_in_hours(4)),
                      headers=auth(customer))
    assert res.status_code in (200, 201), res.text


def test_a_menu_cake_two_hours_out_is_refused(client, customer, menu_cake):
    res = client.post("/orders", json=_body(menu_cake.id, delivery_time=_in_hours(2)),
                      headers=auth(customer))
    assert res.status_code == 422, res.text
    assert "3 hours" in res.json()["detail"]


def test_a_built_cake_four_hours_out_is_refused(client, customer, built_cake):
    """Inside the menu's three hours, outside the builder's six."""
    res = client.post(
        "/orders",
        json=_body(built_cake.id, reference=A_REFERENCE, delivery_time=_in_hours(4)),
        headers=auth(customer),
    )
    assert res.status_code == 422, res.text


def test_the_builders_floor_is_six_hours_not_the_menus_three():
    now = datetime(2026, 12, 8, 7, 0, tzinfo=IST)      # before the cutoff
    menu = earliest_delivery_time(now=now, custom=False)
    built = earliest_delivery_time(now=now, custom=True)
    assert menu == now + timedelta(hours=3)
    assert built == now + timedelta(hours=6)


def test_after_one_oclock_a_built_cake_cannot_be_for_today():
    """
    The cutoff, not the floor.

    At 2 PM the six-hour floor alone would allow 8 PM tonight. It must not:
    past 1 PM, a cake designed from a picture is tomorrow's.
    """
    now = datetime(2026, 12, 8, 14, 0, tzinfo=IST)
    built = earliest_delivery_time(now=now, custom=True)
    assert built.date() > now.date(), built
    # And a menu cake at the same moment is still fine for this evening.
    assert earliest_delivery_time(now=now, custom=False).date() == now.date()


def test_just_before_the_cutoff_a_built_cake_is_still_available_today():
    now = datetime(2026, 12, 8, 12, 59, tzinfo=IST)
    assert earliest_delivery_time(now=now, custom=True).date() == now.date()


def test_the_cutoff_refusal_says_what_the_customer_can_actually_do(
    client, customer, built_cake, monkeypatch,
):
    """
    "Choose a later time" is wrong advice after the cutoff — no time later
    today will work — and finding that out one slot at a time is how an order
    gets abandoned.
    """
    import app.services.store_hours as sh

    late_afternoon = datetime.now(IST).replace(hour=15, minute=0, second=0, microsecond=0)

    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return late_afternoon if tz else late_afternoon.replace(tzinfo=None)

    monkeypatch.setattr(sh, "datetime", FixedDatetime)

    wanted = late_afternoon.replace(hour=22, minute=0)
    res = client.post(
        "/orders",
        json=_body(built_cake.id, reference=A_REFERENCE, delivery_time=wanted),
        headers=auth(customer),
    )
    assert res.status_code == 422, res.text
    detail = res.json()["detail"]
    assert "1 PM" in detail, detail
    assert "tomorrow" in detail.lower(), detail


# ─── 3. NO MONEY ON THE KITCHEN'S SCREEN ─────────────────────────────────────

MONEY_KEYS = {
    "subtotal", "total_price", "discount", "coupon_code",
    "delivery_charge", "extras_total", "price", "price_breakdown",
}


def _assert_no_money(payload):
    """Recursively, because the prices used to sit on nested items and extras."""
    if isinstance(payload, dict):
        found = MONEY_KEYS & set(payload)
        assert not found, f"money reached the kitchen: {sorted(found)}"
        for value in payload.values():
            _assert_no_money(value)
    elif isinstance(payload, list):
        for entry in payload:
            _assert_no_money(entry)


@pytest.fixture
def kitchen_order(db, customer, baker):
    order = Order(
        user_id=customer.id,
        status=OrderStatus.ASSIGNED,
        subtotal=2450.0,
        total_price=2800.0,
        discount=100.0,
        coupon_code="WELCOME10",
        extras_total=350.0,
        extras=[{"id": 1, "name": "Candles", "price": 350.0}],
        fulfilment="PICKUP",
        assigned_baker_id=baker.id,
        delivery_time=datetime.now(timezone.utc) + timedelta(hours=8),
    )
    db.add(order)
    db.commit()
    db.refresh(order)
    return order


def test_the_bakers_queue_carries_no_money(client, baker, kitchen_order):
    res = client.get("/baker/my-queue", headers=auth(baker))
    assert res.status_code == 200, res.text
    rows = res.json()
    assert len(rows) == 1
    _assert_no_money(rows)


def test_an_extra_reaches_the_kitchen_by_name_without_its_price(
    client, baker, kitchen_order,
):
    """The baker needs to know a candle goes in the box, not what it sold for."""
    row = client.get("/baker/my-queue", headers=auth(baker)).json()[0]
    assert row["extras"] == [{"id": 1, "name": "Candles"}]


def test_the_kitchen_board_shows_work_nobody_is_assigned_yet(
    client, db, admin, customer,
):
    """
    A board filtered to one person is blank for everybody else, and blank
    altogether while no baker account exists — which is the shop's state
    today. An unassigned cake is still a cake due at four o'clock.
    """
    unassigned = Order(
        user_id=customer.id,
        status=OrderStatus.IN_PRODUCTION,
        subtotal=1000.0, total_price=1000.0,
        fulfilment="PICKUP",
        assigned_baker_id=None,
        delivery_time=datetime.now(timezone.utc) + timedelta(hours=5),
    )
    db.add(unassigned)
    db.commit()

    res = client.get("/baker/kitchen-board", headers=auth(admin))
    assert res.status_code == 200, res.text
    ids = [o["id"] for o in res.json()]
    assert unassigned.id in ids
    _assert_no_money(res.json())


def test_the_board_shows_another_bakers_cake_and_my_queue_does_not(
    client, db, customer, baker,
):
    someone_else = make_user(db, "Other Baker", UserRole.BAKER)
    theirs = Order(
        user_id=customer.id,
        status=OrderStatus.ASSIGNED,
        subtotal=1000.0, total_price=1000.0,
        fulfilment="PICKUP",
        assigned_baker_id=someone_else.id,
        delivery_time=datetime.now(timezone.utc) + timedelta(hours=6),
    )
    db.add(theirs)
    db.commit()

    mine = client.get("/baker/my-queue", headers=auth(baker)).json()
    board = client.get("/baker/kitchen-board", headers=auth(baker)).json()
    assert theirs.id not in [o["id"] for o in mine]
    assert theirs.id in [o["id"] for o in board]


def test_a_delivered_cake_is_off_the_board(client, db, admin, customer):
    done = Order(
        user_id=customer.id,
        status=OrderStatus.DELIVERED,
        subtotal=1000.0, total_price=1000.0,
        fulfilment="PICKUP",
        delivery_time=datetime.now(timezone.utc) - timedelta(hours=2),
    )
    db.add(done)
    db.commit()

    board = client.get("/baker/kitchen-board", headers=auth(admin)).json()
    assert done.id not in [o["id"] for o in board]


def test_a_customer_cannot_read_the_kitchen_board(client, customer):
    res = client.get("/baker/kitchen-board", headers=auth(customer))
    assert res.status_code in (401, 403), res.text
