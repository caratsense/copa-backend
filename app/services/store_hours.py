"""
Store Hours Service
====================
Manages bakery operating hours and off-hours order scheduling.

DEFAULT HOURS: 8:00 AM to 10:00 PM (IST)
Admin can change these via site settings.

LOGIC:
- During hours: orders processed normally (ASAP)
- Outside hours: order accepted but delivery_time set to next opening
- Customer always sees clear messaging about when to expect delivery
- Baker/rider assignment is SKIPPED for off-hours orders
  (they get assigned when the store opens)

SITE SETTINGS USED:
  store_hours_open: "08:00"   (24hr format)
  store_hours_close: "22:00"
  store_timezone: "Asia/Kolkata"
"""

from datetime import datetime, time, timedelta, timezone, date
import json

from fastapi import HTTPException

import redis
from sqlalchemy.orm import Session

from app.config import get_settings
from app.models.site_settings import SiteSettings

settings = get_settings()

# Defaults
DEFAULT_OPEN = "08:00"
DEFAULT_CLOSE = "22:00"
IST_OFFSET = timedelta(hours=5, minutes=30)
IST = timezone(IST_OFFSET)


def to_ist(dt):
    """
    Render a stored timestamp in the timezone the bakery actually works in.

    delivery_time is a timezone-aware column, so Postgres returns it in UTC.
    Formatting that directly shows the wrong clock time to everyone reading it
    - a 4:00 PM slot appears as 10:30 AM. Naive values are assumed to already
    be IST, which is what the API accepts from the checkout form.
    """
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=IST)
    return dt.astimezone(IST)


# The admin settings page wrote store_open_time / store_close_time while this
# module only ever read store_hours_open / store_hours_close, so changing the
# opening hours in the admin panel silently did nothing at all. The canonical
# keys are the store_hours_* pair; the older names are still read as a fallback
# so a deployment that had set them does not lose the value.
OPEN_KEYS = ("store_hours_open", "store_open_time")
CLOSE_KEYS = ("store_hours_close", "store_close_time")


def _setting(db: Session, keys: tuple[str, ...]) -> str | None:
    """First non-empty value among `keys`, in priority order."""
    for key in keys:
        row = db.query(SiteSettings).filter(SiteSettings.key == key).first()
        if row and (row.value or "").strip():
            return row.value.strip()
    return None


def _get_hours(db: Session) -> tuple[time, time]:
    """Get store open/close times from site settings or defaults."""
    open_str = _setting(db, OPEN_KEYS) or DEFAULT_OPEN
    close_str = _setting(db, CLOSE_KEYS) or DEFAULT_CLOSE

    try:
        open_time = time.fromisoformat(open_str)
    except ValueError:
        open_time = time(8, 0)

    try:
        close_time = time.fromisoformat(close_str)
    except ValueError:
        close_time = time(22, 0)

    return open_time, close_time


def _within_hours(current, open_time, close_time) -> bool:
    """
    Is `current` inside the trading window?

    Handles a window that wraps past midnight. A plain
    `open <= t <= close` is FALSE at every hour of the day when the closing
    time sorts before the opening time - entering 08:00 to 05:00 (meaning
    5 PM, or a genuine overnight shift) silently marked the store closed
    around the clock, which stopped every order from being auto-assigned to
    a baker.
    """
    if open_time <= close_time:
        return open_time <= current <= close_time
    # Wraps midnight: open until close the following morning.
    return current >= open_time or current <= close_time


def is_store_open(db: Session) -> dict:
    """
    Check if the store is currently open.
    Returns: {"is_open": bool, "current_time": str, "opens_at": str, "closes_at": str, "message": str}
    """
    now_ist = datetime.now(IST)
    current_time = now_ist.time()
    open_time, close_time = _get_hours(db)

    # Check manual override
    override = db.query(SiteSettings).filter(SiteSettings.key == "store_open").first()
    if override and override.value.lower() == "false":
        return {
            "is_open": False,
            "current_time": now_ist.strftime("%I:%M %p"),
            "opens_at": open_time.strftime("%I:%M %p"),
            "closes_at": close_time.strftime("%I:%M %p"),
            "message": "Store is currently closed by admin.",
        }

    is_open = _within_hours(current_time, open_time, close_time)

    if is_open:
        message = f"We're open! Orders are being processed. Closes at {close_time.strftime('%I:%M %p')}."
    else:
        message = f"We're closed right now. Your order will be confirmed tomorrow at {open_time.strftime('%I:%M %p')}."

    return {
        "is_open": is_open,
        "current_time": now_ist.strftime("%I:%M %p"),
        "opens_at": open_time.strftime("%I:%M %p"),
        "closes_at": close_time.strftime("%I:%M %p"),
        "message": message,
    }


def get_next_available_time(db: Session) -> datetime:
    """
    Get the next available time for order processing.
    If store is open → now.
    If store is closed → next day's opening time.
    """
    now_ist = datetime.now(IST)
    current_time = now_ist.time()
    open_time, close_time = _get_hours(db)

    if _within_hours(current_time, open_time, close_time):
        return now_ist
    elif current_time < open_time:
        # Before opening today — schedule for today's opening
        return now_ist.replace(hour=open_time.hour, minute=open_time.minute, second=0, microsecond=0)
    else:
        # After closing — schedule for tomorrow's opening
        tomorrow = now_ist + timedelta(days=1)
        return tomorrow.replace(hour=open_time.hour, minute=open_time.minute, second=0, microsecond=0)


# The least notice the kitchen will take for anything at all.
#
# A cake off the menu can go out the same day — Shriya's example: ordered at
# 2 PM, deliverable from 7 PM. A custom cake needs longer, and the checkout
# page enforces that separately, because only the client knows which lines are
# custom. This is the floor that applies to every order however it arrives,
# and its job is to refuse a delivery time in the past or minutes away.
#
# It refuses rather than adjusts. schedule_order_delivery used to silently
# move a past time to the next available slot, so "today, 2 PM" chosen at 6 PM
# became an order confirmed for a time the customer never picked — after the
# checkout page had shown them 2 PM.
# Two figures, because the two things are not the same job. A cake off the
# menu is a recipe the kitchen bakes every week. A cake from the builder is
# designed from the customer's reference picture, which is a conversation
# before it is an oven.
#
# Set Dec 2026, replacing a single five-hour figure that was too long for a
# menu cake and too short for a built one.
MENU_MIN_LEAD_HOURS = 3
CUSTOM_MIN_LEAD_HOURS = 6

# And a built cake for today has to be ordered in the morning. Six hours from
# 4 PM is a cake being decorated at ten at night: the hours exist on paper,
# the staff do not. Past this, the earliest a built cake can be had is
# tomorrow, whatever the six-hour floor would allow.
CUSTOM_SAME_DAY_CUTOFF = time(13, 0)

# The old name, kept pointing at the menu figure. Callers that do not know
# what is in the cart - the slot list, the bot, the settings endpoint - are
# all selling cakes off the menu, which is what they were getting before.
MIN_LEAD_HOURS = MENU_MIN_LEAD_HOURS

# ── Two switches the shop can throw ───────────────────────────────────────
#
# Both live here rather than in the website or the bot, because both of those
# have to agree with what the API will accept. The bot used to decide its own
# earliest date and got a different answer from the website; that is the
# mistake this module exists to prevent, and a switch read in two places
# would reintroduce it.

# "false" turns delivery off and leaves collection running. Absent means
# delivering, which is how the shop behaved before the switch existed, so an
# upgrade cannot silently stop delivery.
DELIVERY_ENABLED_KEY = "delivery_enabled"

# A date, ISO format. While today is on or before it, nothing can be ordered
# for today - the earliest is tomorrow. It is a DATE and not a flag so that it
# expires by itself: the kitchen being swamped is a Tuesday problem, and a
# flag someone has to remember to turn off is how a shop ends up refusing
# same-day orders in December because of a Tuesday in November.
SAME_DAY_BLOCK_KEY = "same_day_blocked_until"


def delivery_enabled(db: Session) -> bool:
    """Whether the shop is taking deliveries at all, as opposed to collection."""
    value = _setting(db, (DELIVERY_ENABLED_KEY,))
    return (value or "true").strip().lower() != "false"


def same_day_blocked(db: Session, today: date) -> bool:
    """Whether an order placed on `today` must be for tomorrow or later."""
    value = _setting(db, (SAME_DAY_BLOCK_KEY,))
    if not value:
        return False
    try:
        return today <= date.fromisoformat(value.strip())
    except ValueError:
        # A date nobody can parse is not a reason to stop taking orders.
        return False


def rush_is_sellable(db: Session, cost: float) -> bool:
    """
    Whether a rush option may still be sold.

    A paid rush option is a promise to bake the cake sooner than the standard
    lead time. While same-day ordering is blocked, nothing can be sooner than
    tomorrow, so there is nothing left to sell: "Same Day" at Rs 300 and
    "Express (4hr)" at Rs 500 were on the menu beside a date picker that
    would not let anyone choose today. Somebody could pay 500 rupees for a
    four-hour cake and then be made to pick tomorrow.

    Cost is the test, rather than a list of names. The free option is the
    standard lead time by definition - it is what every order gets - and
    anything charged for is charged for being faster than that. A name
    matcher would miss "Rush", "Priority", or whatever the next one is
    called, and would miss it silently.
    """
    if cost <= 0:
        return True
    return not same_day_blocked(db, datetime.now(IST).date())


def _clock_label(t: time) -> str:
    """
    "1 PM", "10:30 AM" - written out rather than strftime'd.

    strftime's no-pad hour is %-I on Linux and %#I on Windows, and the wrong
    one does not fall back, it raises. The container is Linux and the tests
    run on Windows, so neither spelling is safe to put in a message.
    """
    hour = t.hour % 12 or 12
    suffix = "AM" if t.hour < 12 else "PM"
    return f"{hour}:{t.minute:02d} {suffix}" if t.minute else f"{hour} {suffix}"


def _tomorrow_opening(db: Session | None, base: datetime) -> datetime:
    """When the shop next opens after `base`'s day, in IST."""
    if db is not None:
        opens, _ = _get_hours(db)
    else:
        try:
            opens = time.fromisoformat(DEFAULT_OPEN)
        except ValueError:
            opens = time(8, 0)
    return datetime.combine(base.date() + timedelta(days=1), opens, tzinfo=IST)


def earliest_delivery_time(now: datetime | None = None,
                           db: Session | None = None,
                           custom: bool = False) -> datetime:
    """
    The soonest a customer may ask for, in IST.

    `db` is optional so that the callers which only know the clock keep
    working; pass it wherever the answer has to respect the shop's switches,
    which is everywhere a customer is shown or sold a time.

    `custom` is for a cake from the builder rather than off the menu: a longer
    floor, and no same-day at all once the cutoff has passed. It defaults to
    the menu rule because every caller that cannot see the cart is selling off
    the menu.
    """
    base = (now or datetime.now(IST)).astimezone(IST)
    hours = CUSTOM_MIN_LEAD_HOURS if custom else MENU_MIN_LEAD_HOURS
    floor = base + timedelta(hours=hours)

    # Ordered too late in the day for a built cake today. Pushed to the
    # opening rather than to "tomorrow 00:00", which is not a time anybody
    # can collect a cake.
    if custom and base.time() >= CUSTOM_SAME_DAY_CUTOFF:
        floor = max(floor, _tomorrow_opening(db, base))

    if db is not None and same_day_blocked(db, base.date()):
        return max(floor, _tomorrow_opening(db, base))
    return floor


def check_delivery_lead_time(requested: datetime | None,
                             db: Session | None = None,
                             custom: bool = False) -> None:
    """
    Refuse a delivery time the kitchen cannot meet.

    `custom` says the order contains a cake from the builder, which the
    caller knows and this module cannot: see order_service.create_order.
    """
    if requested is None:
        return
    moment = requested if requested.tzinfo else requested.replace(tzinfo=IST)
    moment = moment.astimezone(IST)
    now = datetime.now(IST)
    if moment < earliest_delivery_time(now=now, db=db, custom=custom):
        if db is not None and same_day_blocked(db, now.date()) and moment.date() <= now.date():
            raise HTTPException(
                status_code=422,
                detail=("We are fully booked today. The earliest we can have "
                        "your cake ready is tomorrow."),
            )
        # Said separately, because the two refusals have different answers.
        # "Choose a later time" is wrong advice after the cutoff - no time
        # later today will work - and sending someone back to the slot picker
        # to discover that one slot at a time is how an order gets abandoned.
        if custom and moment.date() <= now.date() and now.time() >= CUSTOM_SAME_DAY_CUTOFF:
            raise HTTPException(
                status_code=422,
                detail=(
                    "A cake designed from your own picture has to be ordered "
                    f"before {_clock_label(CUSTOM_SAME_DAY_CUTOFF)} to be "
                    "ready the same day. Please choose tomorrow or later."
                ),
            )
        hours = CUSTOM_MIN_LEAD_HOURS if custom else MENU_MIN_LEAD_HOURS
        what = "design and bake" if custom else "bake and decorate"
        raise HTTPException(
            status_code=422,
            detail=(
                f"We need about {hours} hours to {what} this. "
                "Please choose a later delivery time."
            ),
        )


# -- The rush surcharge ---------------------------------------------------
#
# A cake wanted sooner than a day away costs more to make, because it is made
# by pushing other work aside. Added Dec 2026; before it, urgency was free.
#
# The MONEY is not written here. It is read from the rush_rules table - the
# same three rows the admin panel has always edited at /admin/rush - so the
# shop can reprice urgency without a deploy. Only the CLOCK is written here,
# because a threshold is a promise about the kitchen's day, not a price.
#
# Those rows were dead weight until now. "Same Day" (Rs 300) and
# "Express (4hr)" (Rs 500) were per-item options the customer was supposed to
# pick, but no screen ever offered them: the builder sends the free row and
# the menu page sends the string "Standard (24hr+)". In twenty-one order
# lines, not one carried a paid rush. So the amounts are Shriya's own, and
# nobody has ever been charged them.
#
# Order-level, charged ONCE, like delivery and unlike the per-item rush_cost
# beside it - that one sits inside item_total and is multiplied by quantity,
# which would bill urgency twice for two cakes.

# Under this many hours, it is the express band. Above it but under a day,
# the same-day band. The gap is measured from the moment the order is placed
# to the moment the cake is wanted, which is the kitchen's real problem; the
# calendar date is not, because 11 PM to 1 AM is two dates and two hours.
RUSH_EXPRESS_UNDER_HOURS = 4
RUSH_SURCHARGE_UNDER_HOURS = 24

# Grace on the band boundary, and it only ever favours the customer.
#
# The checkout shows the surcharge before the customer commits, which means
# the page is quoting a figure that goes stale as the clock runs: a slot 24h
# 01m away is free, and ninety seconds later the same slot costs 300. Someone
# who reads "Total 2,400" and clicks must not be billed 2,700 because their
# click was in flight when the band changed. So the gap is measured from two
# minutes ago, which is longer than the page can be stale for, and the
# boundary is therefore always resolved the way the customer last saw it.
RUSH_BOUNDARY_GRACE_MINUTES = 2


def rush_bands(db: Session) -> list[dict]:
    """
    The surcharge ladder, tightest band first, as the website shows it.

    Built from whichever paid rush_rules rows are active, ranked by cost: the
    dearest is the express band, the cheapest the same-day band. Rank rather
    than name, because "Express (4hr)" is a label somebody may well rewrite,
    and matching on it would fail silently and charge nothing.

    One paid row active -> both bands charge it. None -> an empty ladder, and
    rush_charge_for returns 0. That is the honest reading of an admin having
    switched them off.
    """
    from app.models.pricing import RushRule

    paid = (
        db.query(RushRule)
        .filter(RushRule.is_active == True, RushRule.cost > 0)
        .order_by(RushRule.cost.desc())
        .all()
    )
    if not paid:
        return []
    express = float(paid[0].cost)
    same_day = float(paid[-1].cost)
    return [
        {"under_hours": RUSH_EXPRESS_UNDER_HOURS, "charge": round(express, 2)},
        {"under_hours": RUSH_SURCHARGE_UNDER_HOURS, "charge": round(same_day, 2)},
    ]


def rush_charge_for(db: Session,
                    delivery_time: datetime | None,
                    now: datetime | None = None) -> float:
    """
    What a cake wanted at `delivery_time` adds for being wanted that soon.

    No delivery time means nothing to measure against - the off-hours path
    schedules those itself - so it is free. A time already past is free too,
    rather than maximally expensive: a stale form is not a rush order, and
    charging 500 rupees for the website's own clock drift is indefensible.
    """
    if delivery_time is None:
        return 0.0
    bands = rush_bands(db)
    if not bands:
        return 0.0

    base = (now or datetime.now(IST)).astimezone(IST)
    wanted = delivery_time
    if wanted.tzinfo is None:
        wanted = wanted.replace(tzinfo=IST)
    else:
        wanted = wanted.astimezone(IST)

    # The true gap decides whether there is anything to charge for at all.
    if (wanted - base).total_seconds() <= 0:
        return 0.0

    # The graced gap decides WHICH band. Measuring from slightly earlier makes
    # the gap slightly longer, so a boundary only just crossed still reads as
    # the cheaper side of it.
    graced = base - timedelta(minutes=RUSH_BOUNDARY_GRACE_MINUTES)
    gap_hours = (wanted - graced).total_seconds() / 3600.0

    for band in bands:                      # tightest band first
        if gap_hours < band["under_hours"]:
            return band["charge"]
    return 0.0


def schedule_order_delivery(db: Session, requested_delivery_time: datetime | None) -> dict:
    """
    Determine the actual delivery scheduling for an order.
    
    Returns:
        {
            "delivery_time": datetime,    # when the order will be delivered
            "is_scheduled": bool,         # True if pushed to future
            "is_off_hours": bool,         # True if ordered outside hours
            "message": str,               # customer-facing message
        }
    """
    now_ist = datetime.now(IST)
    open_time, close_time = _get_hours(db)
    current_time = now_ist.time()
    is_open = _within_hours(current_time, open_time, close_time)

    # Customer requested a specific future time
    if requested_delivery_time:
        # Make timezone-aware if naive (assume IST)
        if requested_delivery_time.tzinfo is None:
            requested_delivery_time = requested_delivery_time.replace(tzinfo=IST)
        # If requested time is in the past, bump to next available
        if requested_delivery_time < now_ist:
            requested_delivery_time = get_next_available_time(db)

        return {
            "delivery_time": requested_delivery_time,
            "is_scheduled": True,
            "is_off_hours": not is_open,
            "message": f"Scheduled for delivery at {requested_delivery_time.strftime('%d %b, %I:%M %p')}.",
        }

    # No specific time requested — ASAP or next morning
    if is_open:
        return {
            "delivery_time": now_ist,
            "is_scheduled": False,
            "is_off_hours": False,
            "message": "Your order is being processed now!",
        }
    else:
        next_open = get_next_available_time(db)
        return {
            "delivery_time": next_open,
            "is_scheduled": True,
            "is_off_hours": True,
            "message": f"Order received! It will be confirmed tomorrow at {next_open.strftime('%I:%M %p')}.",
        }


# ── The dates and slots a customer may actually choose ──
#
# Derived here, from MIN_LEAD_HOURS and the shop's own opening hours, because
# the WhatsApp bot was deciding this for itself and getting a different answer
# from the website. The bot's earliest date was a hardcoded "Tomorrow", so a
# cake the website would sell for collection at 7 PM today could not be ordered
# for today at all over WhatsApp, and its three slots were offered whatever the
# hour - "Morning (8 AM - 12 PM)" was still on the menu at 9 PM for the
# following day only because the date had been pushed out a day to begin with.
#
# Named windows rather than a free time entry: a chat cannot validate "half
# seven-ish", and the kitchen works in halves of the day anyway. Each carries
# the hour the order is actually written down as.
DELIVERY_SLOTS = (
    {"key": 1, "label": "Morning (8 AM – 12 PM)", "hour": 10},
    {"key": 2, "label": "Afternoon (12 PM – 4 PM)", "hour": 14},
    {"key": 3, "label": "Evening (4 PM – 8 PM)", "hour": 18},
)

# How far ahead an order may be placed. Seven days matched the bot's old clamp.
MAX_DAYS_AHEAD = 7


def slots_for_date(db: Session, day: date, now: datetime | None = None) -> list[dict]:
    """
    The slots still bookable on `day`, soonest first.

    A slot survives two tests: its hour falls inside the shop's opening hours,
    and it is at least MIN_LEAD_HOURS away. The second is what lets today be
    offered at all, and what stops it being offered once it is too late - the
    same rule `check_delivery_lead_time` enforces when the order is submitted,
    so the bot cannot offer a time the API will then refuse with a 422.
    """
    opens, closes = _get_hours(db)
    earliest = earliest_delivery_time(now, db)

    available = []
    for slot in DELIVERY_SLOTS:
        at = datetime.combine(day, time(slot["hour"], 0), tzinfo=IST)
        if not (opens <= at.time() <= closes):
            continue
        if at < earliest:
            continue
        available.append({**slot, "at": at})
    return available


def delivery_date_options(db: Session, now: datetime | None = None) -> list[dict]:
    """
    The days a customer may choose, soonest first, each with its own slots.

    A day with no bookable slot left is not offered. Today therefore drops off
    the list by itself late in the evening instead of needing a rule of its own.
    """
    base = (now or datetime.now(IST)).astimezone(IST)
    options = []
    for offset in range(MAX_DAYS_AHEAD + 1):
        day = (base + timedelta(days=offset)).date()
        slots = slots_for_date(db, day, now=base)
        if not slots:
            continue
        if offset == 0:
            label = f"Today ({day.strftime('%d %b')})"
        elif offset == 1:
            label = f"Tomorrow ({day.strftime('%d %b')})"
        else:
            label = day.strftime("%a %d %b")
        options.append({"date": day, "label": label, "slots": slots})
    return options


# ── Where to collect a self-pickup order ──────────────
#
# Not a hardcoded address. The shop's own address is the shop's to set, it is
# the kind of thing that changes, and a wrong address printed confidently on a
# collection slip is worse than no address at all. So it is a site setting,
# editable in the admin panel, and every caller degrades to the phone number
# when it has not been filled in yet.
PICKUP_ADDRESS_KEYS = ("pickup_address", "store_address", "brand_address")


def pickup_details(db: Session) -> dict:
    """
    What a customer collecting an order needs to be told.

    Returns the address (or None), the hours they can come in, and a phone
    number to call. `line` is the ready-made sentence for WhatsApp and for the
    order page, so the two cannot drift apart.
    """
    address = _setting(db, PICKUP_ADDRESS_KEYS)
    phone = _setting(db, ("brand_phone",))
    opens, closes = _get_hours(db)
    hours = f"{opens.strftime('%I:%M %p').lstrip('0')} to {closes.strftime('%I:%M %p').lstrip('0')}"

    if address:
        line = f"Collect from {address} — open {hours}."
    elif phone:
        # No address on file. Say so plainly and give them a human, rather
        # than inventing a location or pretending there is nothing to collect.
        line = f"Please call {phone} for directions to the shop — open {hours}."
    else:
        line = f"The shop is open {hours}."

    return {"address": address, "phone": phone, "hours": hours, "line": line}
