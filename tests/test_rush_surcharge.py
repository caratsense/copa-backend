"""
The short-notice surcharge.

Asked for in December 2026 as "a surcharge when the gap is under 24 hours".
Urgency had been free: a cake wanted in three hours and a cake wanted in three
weeks cost the same, though only one of them is made by pushing other work
aside.

WHERE THE MONEY COMES FROM
--------------------------
Not from this module, and not from store_hours.py either. The rush_rules
table has held the ladder all along - "Same Day" at Rs 300, "Express (4hr)"
at Rs 500, beside a free "Standard (24hr+)" - with an admin screen at
/admin/rush to edit it. What it never had was a way to be charged: they were
per-item options a customer was meant to choose, and no screen ever offered
them. The builder sends the free row, the menu page sends the literal string
"Standard (24hr+)", and across twenty-one order lines in production not one
carried a paid rush. Those rows are now the automatic surcharge, which is
what "reuse the ladder as-is" was asked for.

So the amounts are read, never written, and the tests below prove it by
moving them.

ORDER-LEVEL, ONCE
-----------------
Like delivery_charge and unlike the per-item rush_cost sitting next to it in
the price breakdown. rush_cost lives inside item_total and is multiplied by
quantity, so three cakes on one order would have been charged for urgency
three times. The surcharge is a property of the order's deadline, and an order
has one deadline.

THE BOUNDARY
------------
The checkout quotes the surcharge before the customer commits, which means it
is quoting a figure that goes stale as the clock runs - a slot 24h 01m away is
free, and ninety seconds later the same slot costs 300. Somebody who reads a
total and clicks must not be billed more because their click was in flight.
The band is therefore resolved from two minutes ago, which is longer than the
page can be stale for, and the grace only ever runs the customer's way.
"""

from datetime import datetime, timedelta

import pytest

from app.models.order import Order
from app.models.pricing import DesignRule, RushRule, SizeRule
from app.models.product import PRICING_ROW_TAG, Product
from app.models.user import UserRole
from app.services.store_hours import (
    IST,
    RUSH_BOUNDARY_GRACE_MINUTES,
    RUSH_EXPRESS_UNDER_HOURS,
    RUSH_SURCHARGE_UNDER_HOURS,
    rush_bands,
    rush_charge_for,
)

from tests.conftest import auth, make_user


SAME_DAY = 300.0
EXPRESS = 500.0


@pytest.fixture
def ladder(db):
    """The three rush_rules rows as production actually holds them."""
    db.add_all([
        RushRule(name="Standard (24hr+)", cost=0.0, is_active=True),
        RushRule(name="Same Day", cost=SAME_DAY, is_active=True),
        RushRule(name="Express (4hr)", cost=EXPRESS, is_active=True),
        SizeRule(name="1kg", multiplier=1.0, is_active=True),
        DesignRule(name="Basic Cream Finish", cost=0.0, is_active=True),
    ])
    db.commit()


@pytest.fixture
def cake(db, ladder):
    """A cake off the menu, so no design reference is needed to order it."""
    product = Product(name="Blueberry Lemon Curd Cake", category="vanilla-celebration",
                      base_price=2000.0, is_available=True)
    db.add(product)
    db.commit()
    db.refresh(product)
    return product


def _body(product_id, delivery_time, quantity=1):
    return {
        "fulfilment": "PICKUP",
        "payment_method": "ONLINE",
        "delivery_time": delivery_time.isoformat(),
        "items": [{
            "product_id": product_id,
            "quantity": quantity,
            "customization": {
                "size": "1kg", "flavor": "", "design": "Basic Cream Finish",
                "addons": [], "rush": "Standard (24hr+)", "message": "",
            },
        }],
    }


def _hours(n):
    return datetime.now(IST) + timedelta(hours=n)


def _place(client, customer, cake, hours, quantity=1):
    res = client.post("/orders", json=_body(cake.id, _hours(hours), quantity),
                      headers=auth(customer))
    assert res.status_code in (200, 201), res.text
    return res.json()


# ─── THE BANDS ───────────────────────────────────────────────────────────────

def test_a_cake_wanted_days_away_adds_nothing(client, customer, cake):
    assert _place(client, customer, cake, 72)["rush_charge"] == 0.0


def test_a_cake_wanted_inside_a_day_adds_the_same_day_charge(client, customer, cake):
    assert _place(client, customer, cake, 10)["rush_charge"] == SAME_DAY


def test_a_cake_wanted_within_four_hours_adds_the_express_charge(client, customer, cake):
    """
    Three and a half hours is orderable - the menu lead time is three - and it
    is the tightest thing the shop sells. It is also the dearest.
    """
    assert _place(client, customer, cake, 3.5)["rush_charge"] == EXPRESS


def test_the_bands_do_not_overlap(db, ladder):
    """
    Every gap gets exactly one answer, and the tighter band wins where they
    meet. Walked rather than asserted band-by-band, because the bug this
    guards is an ordering mistake in rush_bands() that only shows up at a
    boundary.
    """
    now = datetime(2026, 12, 8, 9, 0, tzinfo=IST)
    expected = [
        (0.5, EXPRESS), (3.9, EXPRESS),
        (4.5, SAME_DAY), (23.0, SAME_DAY),
        (25.0, 0.0), (100.0, 0.0),
    ]
    for gap, charge in expected:
        got = rush_charge_for(db, now + timedelta(hours=gap), now=now)
        assert got == charge, f"{gap}h away should cost {charge}, got {got}"


# ─── ONCE PER ORDER ──────────────────────────────────────────────────────────

def test_the_charge_is_once_per_order_not_once_per_cake(client, customer, cake):
    """
    The trap the per-item rush_cost beside it falls into. Three cakes share
    one deadline, so they share one surcharge.
    """
    one = _place(client, customer, cake, 3.5, quantity=1)
    three = _place(client, customer, cake, 3.5, quantity=3)
    assert one["rush_charge"] == three["rush_charge"] == EXPRESS


def test_the_customer_is_billed_what_the_lines_add_up_to(client, customer, cake):
    """
    The whole point of putting it on the order rather than computing it at
    display time: PayU signs total_price, so total_price is the number that
    has to contain the surcharge.
    """
    order = _place(client, customer, cake, 3.5)
    assert order["rush_charge"] == EXPRESS
    assert order["subtotal"] == pytest.approx(
        2000.0 + order["extras_total"] + order["delivery_charge"] + EXPRESS
    )
    assert order["total_price"] == pytest.approx(order["subtotal"] - order["discount"])


# ─── THE AMOUNTS ARE SHRIYA'S, NOT THE CODE'S ───────────────────────────────

def test_repricing_the_rush_rules_reprices_the_surcharge(client, customer, cake, db):
    """
    The reason the amounts are not constants in store_hours.py: /admin/rush
    already lets her edit these three rows, and a screen that edits a number
    nothing reads is worse than no screen.
    """
    db.query(RushRule).filter(RushRule.name == "Express (4hr)").update({"cost": 750.0})
    db.commit()
    assert _place(client, customer, cake, 3.5)["rush_charge"] == 750.0


def test_switching_the_paid_rules_off_switches_the_surcharge_off(client, customer, cake, db):
    """
    An admin who deactivates both paid rows has said urgency is free. Taking
    that literally is the only honest reading, and it is the escape hatch if
    the surcharge ever needs to be called off in a hurry.
    """
    db.query(RushRule).filter(RushRule.cost > 0).update({"is_active": False})
    db.commit()
    assert rush_bands(db) == []
    # 3.5 hours is the tightest gap the shop will take - anything less is
    # refused by the lead time before a surcharge could be computed at all.
    assert _place(client, customer, cake, 3.5)["rush_charge"] == 0.0


def test_one_paid_rule_is_enough_for_both_bands(db, ladder):
    """Degrades rather than crashing or charging nothing."""
    db.query(RushRule).filter(RushRule.name == "Express (4hr)").update({"is_active": False})
    db.commit()
    now = datetime(2026, 12, 8, 9, 0, tzinfo=IST)
    assert rush_charge_for(db, now + timedelta(hours=1), now=now) == SAME_DAY
    assert rush_charge_for(db, now + timedelta(hours=10), now=now) == SAME_DAY


# ─── THE EDGES ───────────────────────────────────────────────────────────────

def test_the_boundary_grace_runs_the_customers_way(db, ladder):
    """
    A slot a minute inside the 24-hour line still reads as free, because the
    page the customer was looking at said free.
    """
    now = datetime(2026, 12, 8, 9, 0, tzinfo=IST)
    inside_grace = now + timedelta(hours=RUSH_SURCHARGE_UNDER_HOURS,
                                   minutes=-(RUSH_BOUNDARY_GRACE_MINUTES - 1))
    assert rush_charge_for(db, inside_grace, now=now) == 0.0

    past_grace = now + timedelta(hours=RUSH_SURCHARGE_UNDER_HOURS,
                                 minutes=-(RUSH_BOUNDARY_GRACE_MINUTES + 10))
    assert rush_charge_for(db, past_grace, now=now) == SAME_DAY


def test_a_slot_in_the_past_is_not_the_most_urgent_thing_there_is(db, ladder):
    """
    A stale form is not a rush order. Charging 500 rupees for the website's
    own clock drift is indefensible, and a naive "gap under four hours"
    reading would do exactly that for every negative gap.
    """
    now = datetime(2026, 12, 8, 9, 0, tzinfo=IST)
    assert rush_charge_for(db, now - timedelta(hours=2), now=now) == 0.0


def test_no_delivery_time_is_not_charged(db, ladder):
    """Nothing to measure against. The off-hours path schedules these itself."""
    assert rush_charge_for(db, None) == 0.0


def test_a_naive_delivery_time_is_read_as_ist(db, ladder):
    """
    What the checkout actually posts: "2026-12-08T14:00:00", no offset. Read
    as UTC it would be 5.5 hours out, which is a whole band.
    """
    now = datetime(2026, 12, 8, 9, 0, tzinfo=IST)
    naive_two_hours_on = datetime(2026, 12, 8, 11, 0)
    assert rush_charge_for(db, naive_two_hours_on, now=now) == EXPRESS


# ─── WHO SEES IT ─────────────────────────────────────────────────────────────

def test_the_checkout_is_told_the_ladder(client, ladder):
    """
    Published on the call the checkout already makes, so the page can show the
    charge before the customer commits instead of keeping its own copy of the
    prices.
    """
    res = client.get("/settings/store-hours")
    assert res.status_code == 200, res.text
    bands = res.json()["rush_bands"]
    assert bands == [
        {"under_hours": RUSH_EXPRESS_UNDER_HOURS, "charge": EXPRESS},
        {"under_hours": RUSH_SURCHARGE_UNDER_HOURS, "charge": SAME_DAY},
    ]


def test_the_customer_can_see_it_on_their_own_order(client, customer, cake):
    """
    OrderTrackingRead, not OrderRead. A money line left off the customer's
    schema is a money line the customer is charged and never shown - which is
    how pickups spent weeks being labelled "Delivery".
    """
    order = _place(client, customer, cake, 3.5)
    res = client.get(f"/orders/track/{order['id']}", headers=auth(customer))
    assert res.status_code == 200, res.text
    assert res.json()["rush_charge"] == EXPRESS


def test_the_kitchen_is_not_told_the_surcharge(client, customer, cake, db):
    """
    It is money, and the baker's payload has none. Same rule as every other
    figure on the order: absent, not zeroed.
    """
    order = _place(client, customer, cake, 3.5)
    db.query(Order).filter(Order.id == order["id"]).update({"assigned_baker_id": None})
    db.commit()

    baker = make_user(db, "rush-baker@cakeoclock.in", UserRole.BAKER)
    res = client.get("/baker/kitchen-board", headers=auth(baker))
    assert res.status_code == 200, res.text
    assert "rush_charge" not in res.text


def test_the_checkout_is_told_the_lead_times(client, ladder):
    """
    Published beside the ladder, and for the same reason: the checkout has to
    decide which of today's slots to offer, and it was deciding against a
    hardcoded five hours of its own. When the menu lead time became three, the
    page went on hiding the 3-to-5-hour slots - which is precisely the window
    the express band exists to charge for. The surcharge would have been
    unreachable from the website.
    """
    from app.services.store_hours import CUSTOM_MIN_LEAD_HOURS, MENU_MIN_LEAD_HOURS

    res = client.get("/settings/store-hours")
    assert res.status_code == 200, res.text
    assert res.json()["min_lead_hours"] == {
        "menu": MENU_MIN_LEAD_HOURS,
        "custom": CUSTOM_MIN_LEAD_HOURS,
    }


def test_the_checkout_is_told_when_a_built_cake_can_be_had(client, ladder, db):
    """
    The built cake's earliest date is its own question, and the checkout was
    answering it with a flat "tomorrow" of its own.

    That made the 1 PM cutoff unreachable from the website: the API would take
    a built cake for this evening when it was ordered in the morning, and the
    page refused to offer the date at all. A rule the only screen that can
    reach it will not use is not a rule.
    """
    from datetime import datetime, timedelta

    from app.services.store_hours import (
        CUSTOM_SAME_DAY_CUTOFF,
        IST,
        earliest_delivery_time,
    )

    res = client.get("/settings/store-hours")
    assert res.status_code == 200, res.text
    body = res.json()

    # Published, and the same answer the order endpoint enforces.
    assert body["earliest_custom_date"] == (
        earliest_delivery_time(db=db, custom=True).date().isoformat()
    )
    assert body["custom_same_day_cutoff"] == CUSTOM_SAME_DAY_CUTOFF.strftime("%H:%M")

    # Never earlier than the menu's answer - a built cake is the slower job.
    assert body["earliest_custom_date"] >= body["earliest_date"]


def test_the_published_custom_date_moves_at_one_oclock(db, ladder):
    """
    The behaviour the published date exists to carry: before the cutoff a
    built cake can still be had today, after it the answer is tomorrow.
    Asserted on the function the endpoint calls, because the endpoint cannot
    be told what time it is.
    """
    from datetime import datetime, timedelta

    from app.services.store_hours import IST, earliest_delivery_time

    morning = datetime(2026, 12, 8, 9, 0, tzinfo=IST)
    afternoon = datetime(2026, 12, 8, 14, 0, tzinfo=IST)

    assert earliest_delivery_time(now=morning, db=db, custom=True).date() == morning.date()
    assert earliest_delivery_time(now=afternoon, db=db, custom=True).date() == (
        afternoon.date() + timedelta(days=1)
    )
