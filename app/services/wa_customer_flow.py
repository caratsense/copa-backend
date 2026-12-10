"""
Customer WhatsApp Flow — Professional, Conversational
"""

import json
import logging
import time
from datetime import date, datetime, timedelta
from typing import Optional

from app.db import SessionLocal
from app.models.product import Product
from app.models.pricing import SizeRule, FlavorRule
from app.models.delivery import DeliveryZone
from app.models.user import User
from app.models.order import Order
from app.services.gemini_parser import parse_message
from app.schemas import ItemCustomization
from app.services.pricing_engine import calculate_item_price
from app.services.store_hours import delivery_date_options, slots_for_date
from app.services import wa_escalation
from app.config import get_settings
settings = get_settings()
logger = logging.getLogger(__name__)
_memory: dict = {}
# Who has already been given the owner's contact, when there is no Redis.
# Timestamps rather than flags, so the window still expires in a bare process.
_escalated_memory: dict = {}
SITE = settings.WHATSAPP_TRACKING_BASE_URL.replace("/track", "") if settings.WHATSAPP_TRACKING_BASE_URL else "cakeoclock.co.in"


_client = None  # cached connection; tests replace this with a fake


def _get_redis():
    """
    The conversation-state store (db 2, keyed by phone).

    Cached in a module global so tests can replace it. Building a fresh client
    per call meant a live Redis carried `wa:{phone}` state across tests and
    across runs for the full hour of its TTL -- the same way the webhook
    dedupe store used to make this suite pass only when no Redis happened to
    be running.
    """
    global _client
    if _client is not None:
        return _client
    try:
        from app.core.redis_client import redis_client
        r = redis_client(db=2)
        r.ping()
        _client = r
        return _client
    except Exception:
        return None

# Bumped whenever the shape of a conversation changes. The key carries it, so
# a deploy leaves old conversations unreachable rather than resuming them
# against code that no longer understands them. The October category-first
# flow shipped without this, and anyone mid-order kept being served the old
# sixty-two-item list out of Redis for the next hour.
_STATE_VERSION = "v2"


def _state_key(phone: str) -> str:
    return f"wa:{_STATE_VERSION}:{phone}"


def _get_state(phone):
    r = _get_redis()
    if r:
        raw = r.get(_state_key(phone))
        return json.loads(raw) if raw else {"step": "IDLE"}
    return _memory.get(phone, {"step": "IDLE"})

def _set_state(phone, state):
    # Stamped on every write so the next message can tell a conversation that
    # is still going from one abandoned twenty minutes ago. See _is_stale.
    state = {**state, "touched_at": time.time()}
    r = _get_redis()
    if r: r.setex(_state_key(phone), 3600, json.dumps(state))
    else: _memory[phone] = state

def _clear_state(phone):
    r = _get_redis()
    if r: r.delete(_state_key(phone))
    else: _memory.pop(phone, None)


def _date_prompt(db, collecting: bool = False) -> tuple[str, list[dict]]:
    """
    The date question, built from the days the kitchen can actually meet.

    This was a constant reading "1. Tomorrow / 2. Day after tomorrow / 3. 3
    days from now". It never named a date, so there was nothing to check it
    against, and it ruled out same-day entirely while the website was selling
    it - five hours' notice is the whole rule, so a cake ordered at eleven in
    the morning can go out the same evening.

    Returns the text and the options behind it, so the reply can be resolved
    against the same list the customer was shown rather than re-derived.
    """
    options = delivery_date_options(db)
    if not options:
        return ("", [])
    # The shop is collection-only at the moment, and asking somebody who
    # is walking in to choose a "delivery date" is the same small lie as
    # telling them a rider is on the way. The dates are identical; only
    # the word for what happens on them changes.
    lines = [f"*{'Collection' if collecting else 'Delivery'} date:*\n"]
    for i, o in enumerate(options, 1):
        lines.append(f"{i}. {o['label']}")
    return ("\n".join(lines), options)


def is_collecting(address: str | None) -> bool:
    """Whether this order is being fetched rather than taken anywhere."""
    return (address or "").strip().lower() in ("self pickup", "pickup")


def _fulfilment_line(address: str | None) -> str:
    """
    How the order reaches the customer, on the summary they confirm.

    It read "Delivery: Self Pickup" — a line labelled Delivery whose own value
    says it is not one. Pulled out of the summary so it can be tested without
    driving an eight-step conversation to reach it, which is why it was wrong
    for as long as it was.
    """
    if is_collecting(address):
        return "Collection: from the shop\n"
    return f"Delivery: {address}\n"


def _slot_prompt(slots: list[dict]) -> str:
    """The time question for one date, listing only what is still bookable."""
    lines = ["*Preferred time:*\n"]
    for i, s in enumerate(slots, 1):
        lines.append(f"{i}. {s['label']}")
    return "\n".join(lines)


# Said when every slot for the next week is gone, which in practice means the
# shop is closed and it is late. Better than an empty numbered list.
NO_DATES = ("We're not taking orders for collection or delivery just now. "
            "Please try again tomorrow, or order online at ")


def _go_to_dates(db, phone: str, state: dict) -> str:
    """
    Ask for the date, and remember what was offered.

    Three steps arrive here - pickup, delivery with no zones configured, and
    delivery once a zone is chosen - so the list is built once and stored on
    the conversation. The reply is then resolved against what the customer was
    actually shown, which matters because the list shortens as the day goes on:
    deriving the date again from the number would land on a different day for
    anyone who answered slowly.
    """
    # Read off the conversation rather than passed in: eight call sites
    # reach this, and one of them forgetting the flag is how the wording
    # drifts back.
    from app.services.store_hours import delivery_enabled

    collecting = is_collecting(state.get("address")) or not delivery_enabled(db)
    text, options = _date_prompt(db, collecting)
    if not options:
        _clear_state(phone)
        return NO_DATES + SITE
    _set_state(phone, {**state, "step": "SELECT_DATE",
                       "date_options": [{"date": o["date"].isoformat(),
                                         "label": o["label"]} for o in options]})
    return text


def _is_per_kg(product: Optional[dict]) -> bool:
    """
    Whether this product is sold by weight, so a size applies to it.

    Defaults to "kg" for a product dict that carries no pricing_unit at all:
    conversations already parked in Redis when this shipped hold the older
    shape, and "kg" is both the column default and what those conversations
    were already being quoted.
    """
    return (product or {}).get("pricing_unit", "kg") == "kg"


def _options(product: Optional[dict]) -> list[dict]:
    """
    The sizes this particular product is sold in, or [] if it uses the global
    ones. Absent from conversations parked in Redis before this shipped, which
    read as "no options" - the behaviour those conversations already had.
    """
    return list((product or {}).get("options") or [])


def _needs_size(product: Optional[dict]) -> bool:
    """Whether to ask for a size at all: a per-kg cake, or anything with its
    own options - including a fixed-price tea cake sold as a loaf or a round."""
    return bool(_options(product)) or _is_per_kg(product)


def _price_label(product: dict) -> str:
    """
    The headline price.

    "Rs 2,000/kg" for a cake sold by weight, "Rs 400" for a fixed-price item,
    and for a product whose options carry their own prices, those prices - a
    1.3kg chiffon cake at Rs 2,400 is not Rs 2,400/kg, and quoting it that way
    would be a lie whichever size the customer then picked. The numbers here
    are read from the options, never worked out from a multiplier: what an
    option costs is the pricing engine's business, not this flow's.
    """
    priced = [o["price"] for o in _options(product) if o.get("price") is not None]
    if len(priced) == 1:
        return f"₹{priced[0]:,.0f}"
    if priced:
        return f"from ₹{min(priced):,.0f}"
    price = f"₹{product.get('base_price', 0):,.0f}"
    return f"{price}/kg" if _is_per_kg(product) else price


def _ask_for_size(phone: str, state: dict, product: dict) -> str:
    """
    Offer the product's own sizes, and only those.

    The global size list is not shown for these products, so a weight it does
    not sell in is not offered and cannot be picked. An explicitly priced
    option shows its price, because a Rs 800 loaf and a Rs 1,700 round are not
    the same choice; a per-kg option shows only its label, since its price
    comes from the kg rate in the header.
    """
    options = _options(product)
    lines = [f"*{product['name']}* — {_price_label(product)}\n\n*Select size:*\n"]
    for i, option in enumerate(options, 1):
        price = option.get("price")
        suffix = f" — ₹{price:,.0f}" if price is not None else ""
        lines.append(f"{i}. {option['label']}{suffix}")
    # Stored under the same key the size step already reads, so an option and a
    # global SizeRule are picked the same way.
    _set_state(phone, {
        **state, "step": "SELECT_SIZE", "product": product,
        "sizes": [{"name": o["label"], "price": o.get("price")} for o in options],
    })
    return "\n".join(lines)


def _ask_for_flavor(db, phone: str, state: dict, header: str) -> str:
    """
    Move the conversation to the flavour step.

    Shared because two steps now arrive here: a per-kg cake after its size, and
    a fixed-price product straight from the product list, which has no size to
    choose.

    Both routes pass through the guard below, which is why it lives here
    rather than at either call site.
    """
    # A product the kitchen does not make to order has no flavour to pick.
    # The bot offered all ten anyway — to a pack of buns, to a brownie, and to
    # the rupee test cake, which is where this was finally seen. Worse than
    # noise: several of those flavours carry a surcharge, so it invited the
    # customer to add ₹250 to something nobody would flavour, and the kitchen
    # would receive an instruction it cannot honour.
    #
    # Only the flavour is skipped. This jumped to the address as well, which
    # took the message step with it on the way past - but a message is piped
    # onto the cake after it is baked, so it applies to a fixed-price cake
    # exactly as much as to a made-to-order one, and the website asks every
    # customer for one. Going to CAKE_MESSAGE keeps the two front doors asking
    # the same questions.
    product = state.get("product") or {}
    if not product.get("is_customizable", True):
        _set_state(phone, {**state, "step": "CAKE_MESSAGE", "flavor": {}})
        return (f"{header}\n\n"
                "Would you like a message on the cake?\n"
                "Type your message or reply *skip*.")

    groups = _flavour_groups(db)
    if not groups:
        _set_state(phone, {**state, "step": "CAKE_MESSAGE", "flavor": {}})
        return (f"{header}\n\n"
                "Would you like a message on the cake?\n"
                "Type your message or reply *skip*.")

    lines = [f"{header}\n\n*Select flavor:*\n"]
    for i, (name, flavours) in enumerate(groups, 1):
        lines.append(f"{i}. {name} ({len(flavours)})")
    lines.append("\nTap one — or just type the flavour you want.")
    _set_state(phone, {**state, "step": "SELECT_FLAVOR_GROUP",
                       "flavor_groups": [name for name, _ in groups]})
    return "\n".join(lines)


# ── Flavours, in groups ─────────────────────────────────────────
#
# There are 34 active flavours and this step used to take the first ten of
# them. Not the ten best, or the ten cheapest - the first ten by id, which are
# all vanilla. Every chocolate flavour and all twelve Belgian ones were
# unreachable over WhatsApp: the Belgian surcharge was correct in the data and
# no customer could ever trigger it, because no customer could pick a Belgian
# flavour at all.
#
# Ten is also exactly what an interactive list holds, so the truncation cannot
# simply be removed. Groups first, then the flavours in one - the same shape
# the category menu already uses.
#
# Belgian is split out of the chocolate sponge it shares a column with: it is
# the one the customer pays extra for, and burying twelve of them inside
# nineteen chocolates is how it stayed invisible.
FLAVOUR_GROUPS = ("Vanilla", "Chocolate", "Belgian")

# A group with more than this many shows the rest behind "type the name",
# because a list cannot hold more.
FLAVOUR_ROWS = 9
TYPE_IT_INSTEAD = "Something else — type the name"


def _flavour_group_of(flavour) -> str:
    if "belgian" in (flavour.name or "").lower():
        return "Belgian"
    return "Chocolate" if (flavour.sponge or "").lower() == "chocolate" else "Vanilla"


def _flavour_groups(db) -> list[tuple[str, list[dict]]]:
    """The active flavours, grouped, empty groups dropped."""
    rows = db.query(FlavorRule).filter(FlavorRule.is_active == True).all()
    out = []
    for name in FLAVOUR_GROUPS:
        members = [{"id": f.id, "name": f.name, "extra_cost": f.extra_cost}
                   for f in rows if _flavour_group_of(f) == name]
        if members:
            out.append((name, members))
    return out


def _all_flavours(db) -> list[dict]:
    """Every active flavour, for matching a name somebody typed."""
    return [{"id": f.id, "name": f.name, "extra_cost": f.extra_cost}
            for f in db.query(FlavorRule).filter(FlavorRule.is_active == True).all()]


def _without_group_prefix(name: str, group: str) -> str:
    """
    Drop the part of the name the heading above it already says.

    Every Belgian flavour is called "Belgian Chocolate something", which spent
    eighteen of the twenty-four characters a row title has on a word printed
    at the top of the same list - and left "Belgian Chocolate Orange" and
    "Belgian Chocolate Orange Hazelnut Crumble" reading identically.

    Only a leading match is removed, so "Plain Chocolate" and "Plain Vanilla
    White Chocolate" keep their names. The full name still goes to the row's
    description and is still what a typed reply is matched against; this is
    the label, not the identity.
    """
    for prefix in (f"{group} Chocolate ", f"{group} "):
        if name.lower().startswith(prefix.lower()) and len(name) > len(prefix):
            return name[len(prefix):]
    return name


def _flavour_list_prompt(phone: str, state: dict, group: str,
                         flavours: list[dict]) -> str:
    """One group's flavours, trimmed to what a list can hold."""
    shown = flavours[:FLAVOUR_ROWS] if len(flavours) > FLAVOUR_ROWS else flavours
    lines = [f"*{group}*\n"]
    for i, f in enumerate(shown, 1):
        # The em dash is not decoration. send_list splits a label there to put
        # the name in the row title and the price in the line beneath it, so
        # "(+₹200)" written any other way is spent out of the 24 characters
        # the title has - which pushed "Belgian Chocolate Orange" and "Belgian
        # Chocolate Orange Hazelnut Crumble" into reading the same.
        cost = f" — +₹{f['extra_cost']:.0f}" if f["extra_cost"] > 0 else ""
        lines.append(f"{i}. {_without_group_prefix(f['name'], group)}{cost}")
    if len(flavours) > len(shown):
        lines.append(f"{len(shown) + 1}. {TYPE_IT_INSTEAD}")
    lines.append("\nReply with the number or the name. *0* goes back.")
    _set_state(phone, {**state, "step": "SELECT_FLAVOR",
                       "flavors": shown, "flavor_group": group,
                       "flavor_more": len(flavours) > len(shown)})
    return "\n".join(lines)


def _flavour_prompt_again(db, phone: str, state: dict) -> str:
    """Re-offer the groups, keeping everything already chosen."""
    groups = _flavour_groups(db)
    lines = ["*Select flavor:*\n"]
    for i, (name, flavours) in enumerate(groups, 1):
        lines.append(f"{i}. {name} ({len(flavours)})")
    lines.append("\nTap one — or just type the flavour you want.")
    _set_state(phone, {**state, "step": "SELECT_FLAVOR_GROUP",
                       "flavor_groups": [name for name, _ in groups]})
    return "\n".join(lines)


def _quote(db, product: dict, size: Optional[dict], flavor: dict, quantity: int = 1):
    """
    Price the conversation through the pricing engine, or None if it cannot.

    The summary used to work the total out for itself as
    (base_price + flavour) * size multiplier. That is not what the customer is
    charged: the engine multiplies only the base by the size and adds the
    flavour afterwards, so a 2kg Rs 1,000 cake with a Rs 2,000 flavour was
    quoted Rs 6,000 in chat and billed Rs 4,000. Asking the engine is the only
    way the quote and the charge cannot disagree - and it is also what makes a
    fixed-price product skip the size multiplier, since the engine already
    knows to.

    Delivery is deliberately not included, which matches what this summary has
    always shown; the charge for it is quoted from the real order at CONFIRM.
    """
    row = db.query(Product).filter(Product.id == product.get("id")).first()
    if row is None:
        return None
    return calculate_item_price(
        db=db,
        product=row,
        customization=ItemCustomization(
            size=(size or {}).get("name") or "",
            flavor=(flavor or {}).get("name") or "",
        ),
        quantity=quantity,
    )


def _catalogue(db) -> list[dict]:
    """
    Everything a customer can actually order, in menu order.

    Two kinds of row are deliberately left out, because neither is a thing
    anyone can buy:

      pricing rows  — "Vanilla Base Cake", "Chocolate Premium Cake" and the
                      other two. They are the per-kg rates the Build a Cake
                      page quotes from, hidden from the website since October,
                      and the bot was still offering all four at the top of
                      its order list. A customer who picked one was buying a
                      price band.
      placeholders  — a product the kitchen has added but not priced. The ₹1
                      it sits at is an internal stand-in, and quoting it is
                      worse than not offering it.

    The section each product belongs to comes with it, because the order flow
    asks which part of the menu first; a flat list of fifty-eight cakes is not
    a question anyone can answer on a phone.
    """
    rows = db.query(Product).filter(Product.is_available == True).all()
    out = []
    for p in rows:
        if p.is_pricing_row or p.is_placeholder:
            continue
        # The internal test cake, and anything else tagged the same way. It is
        # a real row at a real ₹1 so payments can be exercised end to end,
        # which is exactly why it must never be offered: the bot was showing
        # customers a thirteenth category called "Internal Testing" holding a
        # cake they could have bought for a rupee.
        if INTERNAL_TAG in (p.tags or []):
            continue
        # Sold out, by count or by the switch. The website greys a sold-out
        # cake and leaves it on the menu, which is the right answer for a page
        # somebody is reading - it says the shop normally has this. A WhatsApp
        # list row cannot be greyed: every row it shows is a row the customer
        # can tap, and tapping this one would price a cake the shop has just
        # said it cannot make, then fail at the end of the conversation. So
        # here it comes off the list, the same way a hidden category does.
        if p.is_sold_out:
            continue
        section = p.section
        # A category hidden on the website is hidden here too. When Chocolate
        # Celebration Cakes was switched off in the admin, the site stopped
        # showing its six cakes and the bot carried on selling them — the two
        # disagreed about what was on the menu, which is exactly what "the bot
        # is not synchronised with the site" means.
        if section is not None and not section.is_active:
            continue
        out.append({
            "id": p.id, "name": p.name, "base_price": p.base_price,
            "pricing_unit": p.pricing_unit,
            # Only the tags that answer a question a customer actually asks.
            # The rest - "belgian", "bestseller", "weight-500g" - are how the
            # shop files a cake, and feeding the lot to the assistant gave it
            # sixty words of noise per row to hallucinate from.
            #
            # Without these it had no dietary information whatsoever, so
            # "do you have anything eggless?" was answered by guessing. It
            # guessed no.
            "tags": [t for t in (p.tags or [])
                     if t in ("eggless", "contains-egg", "sugar-free",
                              "contains-alcohol")],
            # Carried so the flow can stop offering a flavour list for
            # something the kitchen does not flavour to order.
            "is_customizable": bool(p.is_customizable),
            "options": [{"label": o.label, "price": o.price}
                        for o in p.options if o.is_active],
            "section": section.name if section else "More",
            "section_sort": section.sort_order if section else 999,
        })
    out.sort(key=lambda p: (p["section_sort"], p["section"], p["name"]))
    return out


# Products carrying this are internal and never offered. See _catalogue.
INTERNAL_TAG = "internal"


# ── The three groups the order flow opens with ────────────────────
#
# WhatsApp caps an interactive list at ten rows across all its sections, and
# the shop has thirteen categories. So the opening menu could not be a list at
# all — it fell through to plain text, and the first thing every customer saw
# was a numbered wall with nothing on it to tap.
#
# Three groups fit in buttons, which is also the one interactive type Meta
# allows a photograph on, and every list underneath them is well inside ten.
#
# The last group deliberately names nothing. It is the catch-all, so a section
# added to the catalogue tomorrow appears there instead of vanishing from the
# bot because nobody remembered to edit this list.
GROUPS: list[tuple[str, tuple[str, ...]]] = [
    ("Cakes", (
        "Chocolate Celebration Cakes",
        "Vanilla Celebration Cakes",
        "Cheesecakes",
        "Tea Cakes",
        "Dog Cakes",
        "Signature Collection",
    )),
    ("Bakes & Desserts", (
        "Desserts & Pudding Tubs",
        "Brownies",
        "Cookies",
        "Breads & Bun Collection",
        "Healthy Collection",
    )),
    ("Gifting & More", ()),
]


def _categories_for(products: list[dict], group: str) -> list[tuple[str, list[dict]]]:
    """The (category, products) pairs inside one group, in menu order."""
    spoken_for = {name for _, names in GROUPS for name in names}
    wanted = dict(GROUPS).get(group)
    if wanted is None:
        return []
    return [
        (name, items) for name, items in _by_section(products)
        if (name in wanted if wanted else name not in spoken_for)
    ]


def _live_groups(products: list[dict]) -> list[tuple[str, list[tuple[str, list[dict]]]]]:
    """Only the groups with something in them today."""
    out = []
    for group, _ in GROUPS:
        pairs = _categories_for(products, group)
        if pairs:
            out.append((group, pairs))
    return out


def _group_prompt(products: list[dict]) -> tuple[str, list[str]]:
    """The question that starts an order: three taps, not thirteen."""
    groups = _live_groups(products)
    lines = ["*What are you looking for?*\n"]
    for i, (group, _pairs) in enumerate(groups, 1):
        # No count here. A button title is capped at 20 characters and
        # "Bakes & Desserts (28)" is 21, so the count pushed the name itself
        # off the end of the button: "Bakes & Desserts (2…".
        lines.append(f"{i}. {group}")
    lines.append("\nTap one — or just type the cake you want.")
    return "\n".join(lines), [group for group, _ in groups]


def _by_section(products: list[dict]) -> list[tuple[str, list[dict]]]:
    """The catalogue grouped into the categories the menu already uses."""
    grouped: dict[str, list[dict]] = {}
    for p in products:
        grouped.setdefault(p["section"], []).append(p)
    return list(grouped.items())


def _category_prompt(pairs: list[tuple[str, list[dict]]],
                     group: str) -> tuple[str, list[str]]:
    """
    The question that starts an order, and the categories it offers.

    WhatsApp got the whole catalogue as one numbered list — sixty-two lines,
    which is four screens of scrolling before the first question. The menu is
    category-first on the website for the same reason it should be here: a
    dozen choices is a question, sixty is a document.
    """
    lines = [f"*{group}*\n"]
    for i, (name, items) in enumerate(pairs, 1):
        lines.append(f"{i}. {name} ({len(items)})")
    lines.append("\nReply with a number. *0* goes back.")
    return "\n".join(lines), [name for name, _ in pairs]


def _product_prompt(phone: str, state: dict, category: str,
                    items: list[dict]) -> str:
    """List one category's products and wait for a choice."""
    lines = [f"*{category}*\n"]
    for i, p in enumerate(items, 1):
        lines.append(f"{i}. {p['name']} — {_price_label(p)}")
    lines.append("\nReply with the number or the name. *0* goes back.")
    _set_state(phone, {**state, "step": "SELECT_PRODUCT",
                       "products": items, "category": category})
    return "\n".join(lines)


def _match_product(products: list[dict], text: str) -> Optional[dict]:
    """
    The product this text names, or None.

    Exact name first, then a whole-name containment, so "biscoff cookie" does
    not land on "Biscoff Cheesecake" just because it was earlier in the list.
    """
    wanted = (text or "").strip().lower()
    if len(wanted) < 3:
        return None
    for p in products:
        if p["name"].lower() == wanted:
            return p
    for p in products:
        if wanted in p["name"].lower():
            return p
    return None


def _choose_product(db, phone: str, state: dict, selected: dict) -> str:
    """
    Take a chosen product and ask the next question about it.

    Reached from the product list and from someone naming a cake at the
    category step, which is why it is a function rather than the tail of one
    branch: the two routes have to put the conversation in the same place.
    """
    # This product sells in its own sizes. Offer those and nothing else - the
    # global list is not consulted for it, which is how a cake that is not
    # sold under 1kg stops offering 500g.
    if _options(selected):
        return _ask_for_size(phone, state, selected)

    # A fixed-price product with no options has no size to ask about -
    # base_price is its price - so it goes straight to the flavour step.
    # Asking a customer whether they want 500g or 5kg of a pack of six buns is
    # a question with no answer.
    if not _is_per_kg(selected):
        return _ask_for_flavor(
            db, phone, {**state, "product": selected, "size": None},
            header=f"*{selected['name']}* — {_price_label(selected)}",
        )

    sizes = [{"id": s.id, "name": s.name, "multiplier": s.multiplier}
             for s in db.query(SizeRule).filter(SizeRule.is_active == True).all()]
    lines = [f"*{selected['name']}* — {_price_label(selected)}\n\n*Select size:*\n"]
    for i, s in enumerate(sizes, 1):
        lines.append(f"{i}. {s['name']}")
    _set_state(phone, {**state, "step": "SELECT_SIZE", "product": selected, "sizes": sizes})
    return "\n".join(lines)


# How long a half-finished order stays resumable. Long enough to find your
# address or ask someone what to write on the cake; short enough that a
# question hours later is not read as the next answer in it.
STALE_AFTER_SECONDS = 20 * 60


def _is_stale(state: dict) -> bool:
    """Whether this conversation has been sitting unanswered too long."""
    touched = state.get("touched_at")
    if not touched:
        # Written before this field existed. Treat as current: one resumed
        # order is a smaller harm than dropping a live one.
        return False
    return (time.time() - touched) > STALE_AFTER_SECONDS


def _orders_to_cancel(db, user: Optional[User]):
    """
    This customer's open orders, newest first, and which of them they may
    still call off themselves.

    Scoped to the sender, like the status lookup beside it: an order id is a
    small number and a bot that cancelled by id alone would let any WhatsApp
    number call off a stranger's cake.
    """
    from app.models.order import OrderStatus
    from app.services.order_service import why_not_cancellable

    if user is None:
        return [], []
    closed = (OrderStatus.CANCELLED, OrderStatus.DELIVERED, OrderStatus.COLLECTED)
    live = (
        db.query(Order)
        .filter(Order.user_id == user.id, Order.status.notin_(closed))
        .order_by(Order.id.desc())
        .limit(10)
        .all()
    )
    return live, [o for o in live if why_not_cancellable(o) is None]


def _describe_for_cancelling(order) -> str:
    """One line: what it is, what it cost, when it is wanted."""
    from app.services.wa_notifications import items_summary, scheduled_for

    return (f"{items_summary(order)}\n"
            f"₹{order.total_price:,.0f} · {scheduled_for(order)}")


def _offer_to_cancel_a_placed_order(db, phone: str, user: Optional[User]) -> str:
    """
    What "cancel my order" means when there is no conversation to stop.

    It used to mean nothing: the bot answered "Nothing to cancel" to a
    customer looking straight at an order they wanted rid of, because the only
    thing CANCEL_ORDER could do was throw away a half-finished chat.
    """
    from app.services.order_service import why_not_cancellable

    live, cancellable = _orders_to_cancel(db, user)

    if not live:
        return ("You have no open orders to cancel.\n\n"
                "Reply *1* whenever you would like to order something.")

    if not cancellable:
        # They do have orders - just none this bot may touch. Say which, and
        # why, rather than "no": "nothing to cancel" to someone holding a paid
        # order reads as the shop losing it.
        lines = ["These are your open orders:", ""]
        for o in live:
            lines.append(f"*#{o.id}* — {_describe_for_cancelling(o)}")
            lines.append(f"   {why_not_cancellable(o)}")
            lines.append("")
        return "\n".join(lines).rstrip()

    if len(cancellable) == 1:
        o = cancellable[0]
        _set_state(phone, {"step": "CANCEL_CONFIRM", "cancel_order_id": o.id})
        return (f"Cancel *order #{o.id}*?\n\n"
                f"{_describe_for_cancelling(o)}\n\n"
                f"Reply *yes* to cancel it. Anything else leaves it as it is.")

    lines = ["Which order would you like to cancel?", ""]
    for o in cancellable:
        lines.append(f"*{o.id}* — {_describe_for_cancelling(o)}")
        lines.append("")
    lines.append("Reply with the order number.")
    _set_state(phone, {"step": "CANCEL_WHICH",
                       "cancellable": [o.id for o in cancellable]})
    return "\n".join(lines)


def _cancel_it(db, phone: str, order_id: int, user: Optional[User]) -> str:
    """
    Actually call the order off, through the same path the website uses.

    Re-read and re-checked here rather than trusting the id carried in the
    conversation state: minutes can pass between the question and the answer,
    and in that time the kitchen may have started it or the customer may have
    paid on the website.
    """
    from app.schemas import StatusUpdate
    from app.services.order_service import update_order_status, why_not_cancellable

    _set_state(phone, {"step": "IDLE"})
    order = (db.query(Order)
             .filter(Order.id == order_id, Order.user_id == user.id)
             .first() if user else None)
    if order is None:
        return f"We couldn't find order #{order_id} on your account."

    refusal = why_not_cancellable(order)
    if refusal:
        return f"*Order #{order.id}* can't be cancelled.\n\n{refusal}"

    # Through update_order_status, so the cancellation releases the stock,
    # emits its event, broadcasts and notifies exactly as the website's does.
    update_order_status(db, order.id, StatusUpdate(
        status="CANCELLED", reason="Cancelled by the customer over WhatsApp"))
    return (f"*Order #{order.id}* has been cancelled.\n\n"
            f"Nothing has been charged. Reply *1* whenever you'd like to order again.")


# What the bot is waiting for at each step, for when something interrupts and
# the customer needs putting back where they were.
_STEP_QUESTION = {
    "SELECT_GROUP": "what you are looking for",
    "SELECT_CATEGORY": "which part of the menu you are after",
    "SELECT_PRODUCT": "which cake you would like",
    "SELECT_SIZE": "the size",
    "SELECT_FLAVOR_GROUP": "which kind of flavour",
    "SELECT_FLAVOR": "the flavour",
    "CAKE_MESSAGE": "the message for the cake (or *skip*)",
    "DELIVERY_ADDRESS": "your delivery address",
    "SELECT_AREA": "your area, by number",
    "SELECT_DATE": "the delivery date, by number",
    "SELECT_TIME": "the delivery time, by number",
    "CONFIRM": "*confirm* to place the order",
    "AWAITING_STATUS_ID": "your order number",
    "CANCEL_WHICH": "which order number to cancel",
    "CANCEL_CONFIRM": "*yes* if you want that order cancelled",
}


def _answer_without_losing_the_order(db, phone: str, state: dict, step: str,
                                     reason: str, user: Optional[User]) -> str:
    """
    Answer something that needs a person, mid-order, without eating the answer
    the step was waiting for and without throwing the order away.
    """
    if reason.startswith("a cake over"):
        head = (f"A cake that size is quoted by hand rather than priced online, "
                f"so I'll pass this on and someone will come back to you.")
    elif reason == "a problem with an order":
        head = "I'm sorry — I'll pass this to someone who can sort it out."
    else:
        head = "Of course — I'll pass this on and someone will get back to you."

    # Staff are the people this would be passed to; see handle_customer_message.
    from app.models.user import UserRole
    is_staff = user is not None and user.role in (
        UserRole.ADMIN, UserRole.BAKER, UserRole.RIDER)
    if not is_staff:
        line = wa_escalation.contact_line(db, reason)
        if line and not _escalation_already_sent(phone):
            _mark_escalation_sent(phone)
            head += line

    waiting_for = _STEP_QUESTION.get(step)
    if waiting_for:
        head += (f"\n\nYour order is still here — I was waiting for "
                 f"{waiting_for}. Reply *cancel* to start again.")
    else:
        # Nothing in progress, so there is nothing to put them back into.
        # Somewhere to go beats a dead end while they wait for a call.
        head += f"\n\nIn the meantime, everything we bake is at {SITE}/menu."
    return head


def _escalation_already_sent(phone: str) -> bool:
    """Whether this person has already been given the contact recently."""
    r = _get_redis()
    if r:
        return bool(r.get(f"wa:esc:{phone}"))
    sent_at = _escalated_memory.get(phone)
    if sent_at is None:
        return False
    return (time.time() - sent_at) < wa_escalation.REPEAT_AFTER_SECONDS


def _mark_escalation_sent(phone: str) -> None:
    r = _get_redis()
    if r:
        r.setex(f"wa:esc:{phone}", wa_escalation.REPEAT_AFTER_SECONDS, "1")
    else:
        _escalated_memory[phone] = time.time()


def handle_customer_message(phone: str, message: str, user: Optional[User]) -> str:
    """
    The reply, plus the owner's contact when the question has earned it.

    The decision is made here, around the whole conversation rather than
    inside one of its branches, so a customer asking about a 5kg cake gets the
    same answer whether they asked in passing, mid-order, or while the bot was
    waiting for a delivery date.
    """
    reply = _reply_to_customer(phone, message, user)

    # Staff reach this path too, now that a message which is not a command is
    # answered rather than met with the command list. They must not be handed
    # the owner's number: they are the shop, and for Shriya herself it would be
    # her own number coming back.
    from app.models.user import UserRole
    if user is not None and user.role in (UserRole.ADMIN, UserRole.BAKER, UserRole.RIDER):
        return reply

    db = SessionLocal()
    try:
        return wa_escalation.augment(
            phone, message, reply, db,
            _escalation_already_sent, _mark_escalation_sent,
        )
    finally:
        db.close()


def _reply_to_customer(phone: str, message: str, user: Optional[User]) -> str:
    state = _get_state(phone)
    step = state.get("step", "IDLE")

    # An order someone walked away from is not a conversation they are still
    # having. The state used to live a full hour and simply resume, so a
    # question asked later was answered as though it were the next thing in a
    # half-finished order — the delivery-address step took "cake above 3.5kg"
    # as the address and put it on the order.
    if step != "IDLE" and _is_stale(state):
        _clear_state(phone)
        state, step = {"step": "IDLE"}, "IDLE"

    db = SessionLocal()

    try:
        # Three things are answered before anything else, because whatever
        # they land on would otherwise swallow them: a cake over the size the
        # shop can price, a complaint, and someone asking for a person.
        #
        # This used to be skipped at IDLE, on the reasoning that there was no
        # step to protect. There is something worse. "cake above 3.5kg" sent
        # to an idle conversation was read by the model as "they want to
        # order", and the bot answered a question it cannot answer with the
        # whole catalogue and its prices - useless, and the opposite of
        # passing it to a person. Checked in code, before the model, so it
        # holds whatever the model makes of the sentence.
        interrupt = wa_escalation.reason_to_interrupt(message)
        if interrupt:
            return _answer_without_losing_the_order(db, phone, state, step, interrupt, user)

        products = _catalogue(db)
        context = {"step": step, "products": products, "db": db}
        action = parse_message(message, "customer", context)
        act = action.get("action", "UNKNOWN")

        # ─── CANCEL ──────────────────────────
        # Before the steps, not after them. Every step that cannot read what
        # the customer typed answers "pick one of these" — including when what
        # they typed was *cancel*, which is the word the bot itself tells them
        # to use to get out. It sat at the bottom of this function where only a
        # step that had already fallen through could reach it.
        # Answering the "cancel which one?" and "are you sure?" questions,
        # before the general cancel below, which would otherwise read the
        # answer as a fresh request and ask again.
        if step == "CANCEL_WHICH":
            offered = state.get("cancellable") or []
            picked = action.get("order_id")
            if act == "CANCEL_PICK" and picked in offered:
                return _cancel_it(db, phone, picked, user)
            if act in ("CANCEL_ORDER", "SKIP"):
                _set_state(phone, {"step": "IDLE"})
                return "Left as they are. Nothing has been cancelled."
            return ("Please reply with one of these order numbers: "
                    + ", ".join(str(i) for i in offered))

        if step == "CANCEL_CONFIRM":
            oid = state.get("cancel_order_id")
            if act == "CONFIRM_ORDER":
                return _cancel_it(db, phone, oid, user)
            # Only an explicit yes cancels. Cancelling a cake is not something
            # to do on an ambiguous reply - and "cancel" typed here is just as
            # likely to mean "cancel this question".
            _set_state(phone, {"step": "IDLE"})
            return (f"*Order #{oid}* has NOT been cancelled.\n\n"
                    f"Reply *cancel order* if you change your mind.")

        if act == "CANCEL_ORDER":
            # One word, two quite different things.
            #
            # Mid-conversation it means "stop this, I do not want to go on
            # answering questions". The bot itself tells people to type cancel
            # to get out of a step, so that has to stay instant and
            # unconditional.
            #
            # At IDLE it means the order they have already placed - and this
            # could not do it at all. It answered "Nothing to cancel" to a
            # customer looking straight at an order they wanted rid of, which
            # is how the shop ended up taking cancellations by hand.
            if step != "IDLE":
                _clear_state(phone)
                return ("Cancelled — nothing was ordered.\n\n"
                        "Reply *1* to start again, or *cancel order* if you meant "
                        "an order you have already placed.")
            return _offer_to_cancel_a_placed_order(db, phone, user)

        # ─── WELCOME ─────────────────────────
        if act == "WELCOME" or (step == "IDLE" and act == "UNKNOWN"):
            _set_state(phone, {"step": "IDLE"})
            # What the shop is actually doing this week, not what it does in
            # general. Promising delivery across Lucknow while the kitchen is
            # taking collection only is the first sentence a new customer
            # reads, and it is the one they will quote back.
            from app.services.store_hours import delivery_enabled
            how = ("delivered across Lucknow" if delivery_enabled(db)
                   else "ready to collect from our Lucknow kitchen")
            ask = ("our cakes, pricing, or delivery" if delivery_enabled(db)
                   else "our cakes, pricing, or collection")
            return (
                f"Welcome to Cake O' Clock.\n\n"
                f"We offer premium handcrafted cakes with 40+ flavors, {how}.\n\n"
                f"How can I assist you?\n\n"
                f"1. Place an order\n"
                f"2. Track an order\n"
                f"3. View our menu\n\n"
                f"You can also ask me anything about {ask}.\n\n"
                f"{SITE}"
            )

        # ─── CONVERSATIONAL (AI answered a question) ───
        if act == "CONVERSATIONAL":
            reply = action.get("reply", "")
            if reply:
                # Answering a question mid-order used to leave the customer
                # with no idea the order was still open, or what it was
                # waiting for — the next thing they typed went into whatever
                # step they had forgotten they were on.
                waiting_for = _STEP_QUESTION.get(step)
                if waiting_for:
                    reply += (f"\n\nBack to your order — I was waiting for "
                              f"{waiting_for}. Reply *cancel* to start again.")
                return reply

        # ─── VIEW MENU ───────────────────────
        if act == "VIEW_MENU":
            # The categories and how much is in each, not every product. The
            # whole catalogue printed into a chat window is something nobody
            # reads; the website renders it properly, and the link is here.
            lines = ["*Our Menu*\n"]
            for name, items in _by_section(products):
                lines.append(f"· {name} ({len(items)})")
            lines.append(f"\nSee it all, with photographs: {SITE}/menu")
            lines.append("\nReply *order* to start, or name a category to see what is in it.")
            return "\n".join(lines)

        # ─── CHECK STATUS ────────────────────
        if act == "CHECK_STATUS":
            _set_state(phone, {"step": "AWAITING_STATUS_ID"})
            return "Please share your order number."

        if act == "STATUS_ORDER_ID":
            oid = action.get("order_id")
            _set_state(phone, {"step": "IDLE"})
            if oid:
                # Scoped to the sender. This used to look up by id alone, so any
                # WhatsApp number could read any customer's items, amount and
                # status just by guessing an order number.
                order = (
                    db.query(Order)
                    .filter(Order.id == oid, Order.user_id == user.id)
                    .first()
                    if user else None
                )
                if order:
                    from app.services.order_service import _enrich_order
                    from app.services.wa_notifications import (
                        customer_status_phrase, items_summary, scheduled_for,
                    )
                    _enrich_order(order)
                    # Both of these were written out by hand here and were
                    # wrong in the same two ways the notification templates
                    # once were. The items line read size and flavour only, so
                    # a brownie - which has neither - came back as a bare
                    # space. And the status map named a baker, missed every
                    # collection state, and told someone coming to fetch their
                    # cake it was "Ready for delivery".
                    items = items_summary(order)
                    status = customer_status_phrase(order)
                    collecting = order.is_pickup
                    return (
                        f"*Order #{order.id}*\n\n"
                        f"Items: {items}\n"
                        f"Amount: ₹{order.total_price:,.0f}\n"
                        f"{'Collection' if collecting else 'Delivery'}: "
                        f"{scheduled_for(order)}\n"
                        f"Status: {status}\n\n"
                        f"Track online: {SITE}/track?id={order.id}"
                    )
                # Deliberately identical whether the order is missing or
                # simply someone else's — otherwise this confirms which order
                # numbers exist.
                return f"We couldn't find order #{oid} on your account. Please check the number."
            return "Please enter a valid order number."

        # ─── START ORDER ─────────────────────
        if act == "START_ORDER":
            prompt, groups = _group_prompt(products)
            _set_state(phone, {"step": "SELECT_GROUP", "groups": groups})
            return prompt

        # ─── SELECT GROUP ────────────────────
        # Three choices, so this one goes out as buttons.
        if step == "SELECT_GROUP":
            groups = state.get("groups") or []
            typed = message.strip()
            choice = int(typed) if typed.isdigit() else (
                action.get("value") if act == "SELECT_OPTION" else None)
            chosen = None
            if isinstance(choice, int) and 1 <= choice <= len(groups):
                chosen = groups[choice - 1]
            if chosen is None:
                for name in groups:
                    if name.lower() == typed.lower():
                        chosen = name
                        break

            if chosen is not None:
                pairs = _categories_for(products, chosen)
                # A group holding a single category is a tap that asks
                # nothing. Go straight to what is in it.
                if len(pairs) == 1:
                    name, items = pairs[0]
                    return _product_prompt(phone, {**state, "group": chosen},
                                           name, items)
                prompt, categories = _category_prompt(pairs, chosen)
                _set_state(phone, {"step": "SELECT_CATEGORY",
                                   "group": chosen, "categories": categories})
                return prompt

            # Somebody who already knows what they want types the cake, not
            # the part of the menu it lives in.
            named = (action.get("name") if act == "SELECT_PRODUCT_BY_NAME" else None) or typed
            direct = _match_product(products, named)
            if direct is not None:
                return _choose_product(db, phone, state, direct)

            prompt, _ = _group_prompt(products)
            return "Sorry, I did not catch that.\n\n" + prompt

        # ─── SELECT CATEGORY ─────────────────
        if step == "SELECT_CATEGORY":
            categories = state.get("categories") or []
            group = state.get("group") or ""
            groups = dict(_by_section(products))
            typed = message.strip()

            # Back to the three groups, the same way 0 steps back out of a
            # product list. Without it the only way out of the wrong group is
            # to cancel the order.
            if typed == "0" or typed.lower() in ("back", "menu", "categories"):
                prompt, names = _group_prompt(products)
                _set_state(phone, {"step": "SELECT_GROUP", "groups": names})
                return prompt

            # The number, read straight from the message. This step only picks
            # which part of the menu to show, but reading "3" out of a language
            # model when the digit is right there is a dependency with nothing
            # to gain from it.
            choice = int(typed) if typed.isdigit() else (
                action.get("value") if act == "SELECT_OPTION" else None)
            chosen = None
            if isinstance(choice, int) and 1 <= choice <= len(categories):
                chosen = categories[choice - 1]
            if chosen is None:
                for name in categories:
                    if name.lower() == typed.lower():
                        chosen = name
                        break
            if chosen is not None:
                return _product_prompt(phone, state, chosen, groups.get(chosen, []))

            # Somebody who already knows what they want types the cake, not
            # the category it lives in. Both the model's reading and the raw
            # text are tried, so "tiramisu cake" works whether or not the
            # model classified it as a product name.
            named = (action.get("name") if act == "SELECT_PRODUCT_BY_NAME" else None) or typed
            direct = _match_product(products, named)
            if direct is not None:
                return _choose_product(db, phone, state, direct)

            prompt, _ = _category_prompt(_categories_for(products, group), group)
            return "Sorry, I did not catch that.\n\n" + prompt

        # ─── SELECT PRODUCT ──────────────────
        if step == "SELECT_PRODUCT":
            # Rebuilt from the catalogue as it is right now, not from the copy
            # saved into the conversation when the list was printed. A cake
            # taken off sale, repriced or moved mid-conversation would
            # otherwise still be orderable at its old price for the hour the
            # state lives. The saved copy is the fallback for a category that
            # no longer exists.
            category = state.get("category")
            live = dict(_by_section(products)).get(category) if category else None
            prods = live if live else state.get("products", products)
            typed = message.strip()

            # Back to the categories. The list the customer is looking at is
            # one of a dozen, and without this the only way out of the wrong
            # one is to cancel the order.
            if typed == "0" or typed.lower() in ("back", "menu", "categories"):
                group = state.get("group") or ""
                pairs = _categories_for(products, group)
                # No group on the state means the customer arrived by naming a
                # cake outright, so there is no category list to go back to.
                if len(pairs) > 1:
                    prompt, categories = _category_prompt(pairs, group)
                    _set_state(phone, {"step": "SELECT_CATEGORY",
                                       "group": group, "categories": categories})
                    return prompt
                prompt, names = _group_prompt(products)
                _set_state(phone, {"step": "SELECT_GROUP", "groups": names})
                return prompt

            selected = None
            # The digit first, for the same reason as the category step.
            if typed.isdigit() and 1 <= int(typed) <= len(prods):
                selected = prods[int(typed) - 1]
            elif act == "SELECT_OPTION":
                idx = action.get("value", 0) - 1
                if 0 <= idx < len(prods): selected = prods[idx]
            if selected is None:
                name = action.get("name", "") if act == "SELECT_PRODUCT_BY_NAME" else typed
                # Within this category first, then the whole catalogue: asking
                # for a brownie while looking at the breads is a customer who
                # knows what they want, not a mistake.
                selected = _match_product(prods, name) or _match_product(products, name)
            if not selected:
                return (f"Please pick one of 1 to {len(prods)}, or type the cake's name. "
                        f"*0* goes back to the categories.")

            return _choose_product(db, phone, state, selected)

        # ─── SELECT SIZE ─────────────────────
        if step == "SELECT_SIZE":
            sizes = state.get("sizes", [])
            selected = None
            if act == "SELECT_OPTION":
                idx = action.get("value", 0) - 1
                if 0 <= idx < len(sizes): selected = sizes[idx]
            elif act == "SELECT_SIZE_BY_NAME":
                name = action.get("name", "").lower()
                for s in sizes:
                    if name in s["name"].lower(): selected = s; break
            if not selected:
                return f"Please select a size (1 to {len(sizes)})."

            return _ask_for_flavor(db, phone, {**state, "size": selected},
                                   header=f"Size: *{selected['name']}*")

        # ─── SELECT FLAVOR GROUP ─────────────
        # Three groups, so this goes out as buttons.
        if step == "SELECT_FLAVOR_GROUP":
            names = state.get("flavor_groups") or []
            typed = message.strip()
            choice = int(typed) if typed.isdigit() else (
                action.get("value") if act == "SELECT_OPTION" else None)

            chosen = None
            if isinstance(choice, int) and 1 <= choice <= len(names):
                chosen = names[choice - 1]
            else:
                for name in names:
                    if name.lower() == typed.lower():
                        chosen = name
                        break

            if chosen is not None:
                members = dict(_flavour_groups(db)).get(chosen, [])
                return _flavour_list_prompt(phone, state, chosen, members)

            # Somebody who knows the flavour types it rather than hunting for
            # the group it lives in. Matched against EVERY flavour, not the
            # group's, because they have not picked a group yet.
            named = (action.get("name") if act == "SELECT_FLAVOR_BY_NAME" else None) or typed
            for f in _all_flavours(db):
                if named and named.lower() in f["name"].lower():
                    _set_state(phone, {**state, "step": "CAKE_MESSAGE", "flavor": f})
                    return ("Would you like a message on the cake?\n"
                            "Type your message or reply *skip*.")

            return ("Sorry, I did not catch that.\n\n"
                    + _flavour_prompt_again(db, phone, state))

        # ─── SELECT FLAVOR ───────────────────
        if step == "SELECT_FLAVOR":
            flavors = state.get("flavors", [])
            typed = message.strip()

            # Back to the groups.
            if typed == "0" or typed.lower() in ("back", "flavours", "flavors"):
                return _flavour_prompt_again(db, phone, state)

            selected = None
            if act == "SELECT_OPTION" or typed.isdigit():
                idx = (int(typed) if typed.isdigit() else action.get("value", 0)) - 1
                if 0 <= idx < len(flavors):
                    selected = flavors[idx]
                elif idx == len(flavors) and state.get("flavor_more"):
                    # They tapped "Something else - type the name". A list
                    # cannot hold this group, so the rest are reached by name.
                    return (f"Type the flavour you would like, and I will find it."
                            f"\nFor example: *{flavors[0]['name']}*."
                            if flavors else "Type the flavour you would like.")

            if selected is None:
                # Matched against every flavour and not just the nine on
                # screen: the whole point of the "type the name" row is that
                # the rest of the group is reachable.
                name = ((action.get("name") if act == "SELECT_FLAVOR_BY_NAME" else None)
                        or typed).lower()
                if name:
                    pool = flavors + [f for f in _all_flavours(db) if f not in flavors]
                    for f in pool:
                        if name in f["name"].lower():
                            selected = f
                            break

            if not selected:
                return (f"I did not find that flavour. Reply with a number, "
                        f"or type the name. *0* goes back.")

            _set_state(phone, {**state, "step": "CAKE_MESSAGE", "flavor": selected})
            return "Would you like a message on the cake?\nType your message or reply *skip*."

        # ─── CAKE MESSAGE ────────────────────
        if step == "CAKE_MESSAGE":
            cake_msg = "" if act == "SKIP" else message.strip()
            state = {**state, "cake_message": cake_msg}

            # Collection only? Then there is no address to ask for.
            #
            # Asking anyway and refusing the answer is the worst of both: the
            # customer types their street, waits, and is told it was never an
            # option. The same switch the website reads decides it here, so
            # the two cannot disagree about whether the shop delivers.
            from app.services.store_hours import delivery_enabled
            if not delivery_enabled(db):
                return ("We are collection only at the moment — your cake will be "
                        "ready to pick up from the shop.\n\n"
                        + _go_to_dates(db, phone, {**state, "address": "Self Pickup"}))

            _set_state(phone, {**state, "step": "DELIVERY_ADDRESS"})
            return "Please share your delivery address with a landmark.\nFor self-pickup, reply *pickup*."

        # ─── ADDRESS ─────────────────────────
        if step == "DELIVERY_ADDRESS":
            addr = message.strip()
            is_pickup = addr.upper() in ("PICKUP", "SELF PICKUP")

            # Delivery switched off while this customer was mid-conversation.
            # Their state still says to ask for an address; the shop no longer
            # has one to deliver to. Collection, rather than a dead end.
            from app.services.store_hours import delivery_enabled
            if not delivery_enabled(db) and not is_pickup:
                return ("We have just stopped taking deliveries for now — "
                        "collection only.\n\n"
                        + _go_to_dates(db, phone, {**state, "address": "Self Pickup"}))

            # A question is never an address: this step takes whatever arrives,
            # which is how "cake above 3.5kg" became the delivery address and
            # reached the order summary as one. Questions are caught earlier —
            # the CONVERSATIONAL branch answers them and re-asks — and anything
            # the shop cannot price is caught before that, in code.
            if is_pickup:
                return _go_to_dates(db, phone, {**state, "address": "Self Pickup"})

            # Which area? The conversation never asked, so every WhatsApp
            # order was created with no zone at all - and a blank zone means
            # "pickup" to the pricing engine, so delivery was free on all of
            # them. Passing the value through was not enough on its own;
            # nothing ever set it.
            zones = (
                db.query(DeliveryZone)
                .filter(DeliveryZone.is_active == True)
                .order_by(DeliveryZone.area_name)
                .all()
            )
            if not zones:
                # Nothing configured to deliver to. Carry on rather than
                # trapping the customer in a step they cannot answer.
                return _go_to_dates(db, phone, {**state, "address": addr})

            _set_state(phone, {
                **state, "step": "SELECT_AREA", "address": addr,
                "zone_options": [z.area_name for z in zones],
            })
            listing = "\n".join(
                f"{i}. {z.area_name} - Rs {z.charge:,.0f}"
                for i, z in enumerate(zones, 1)
            )
            return "*Which area are we delivering to?*\n\n" + listing + "\n\nReply with the number."

        # ─── AREA ────────────────────────
        if step == "SELECT_AREA":
            options = state.get("zone_options") or []
            typed = message.strip()

            # Read the number straight from the message rather than relying on
            # the shared parser: this step decides what the customer is charged
            # for delivery, so it must not depend on a language-model fallback
            # to work out that "2" means the second option.
            choice = int(typed) if typed.isdigit() else None
            if choice is None and act == "SELECT_OPTION":
                choice = action.get("value")
            if choice is None:
                # Accept the area name as well as its number.
                lowered = typed.lower()
                for i, name in enumerate(options, 1):
                    if name.strip().lower() == lowered:
                        choice = i
                        break
            try:
                choice = int(choice)
            except (TypeError, ValueError):
                choice = 0
            if not 1 <= choice <= len(options):
                listing = "\n".join(f"{i}. {n}" for i, n in enumerate(options, 1))
                return "Please pick your area by number:\n\n" + listing

            return _go_to_dates(db, phone, {**state,
                                            "delivery_zone": options[choice - 1]})

        # ─── DATE ────────────────────────────
        if step == "SELECT_DATE":
            offered = state.get("date_options") or []
            if not offered:
                # As above: an in-flight conversation that was asked the old
                # hardcoded question. Ask again from a real list.
                return _go_to_dates(db, phone, state)

            val = action.get("value", 0) if act == "SELECT_OPTION" else 0
            # Out of range is re-asked rather than clamped. `max(1, min(val, 7))`
            # silently turned a 9 into a week away and a 0 into tomorrow, so a
            # mistyped number booked a date nobody picked and the summary was
            # the first the customer heard of it.
            if not 1 <= val <= len(offered):
                listing = "\n".join(f"{i}. {o['label']}"
                                    for i, o in enumerate(offered, 1))
                return f"Please pick a date by number:\n\n{listing}"

            chosen = offered[val - 1]
            day = date.fromisoformat(chosen["date"])
            slots = slots_for_date(db, day)
            if not slots:
                # The last slot on that day went while the customer was
                # choosing. Re-ask from a freshly built list.
                return _go_to_dates(db, phone, state)

            _set_state(phone, {**state, "step": "SELECT_TIME",
                               "delivery_date": chosen["date"],
                               "delivery_date_display": day.strftime("%d %b %Y"),
                               "time_options": [{"label": s["label"], "hour": s["hour"]}
                                                for s in slots]})
            return _slot_prompt(slots)

        # ─── TIME → SUMMARY ──────────────────
        if step == "SELECT_TIME":
            offered = state.get("time_options") or []
            if not offered:
                # A conversation that reached this step before the slots were
                # computed up front - one already in flight across a deploy -
                # has a date but no list. Rebuild it from that date rather
                # than re-asking with nothing in it.
                try:
                    offered = [{"label": s["label"], "hour": s["hour"]}
                               for s in slots_for_date(
                                   db, date.fromisoformat(state["delivery_date"]))]
                except (KeyError, TypeError, ValueError):
                    offered = []
                if not offered:
                    return _go_to_dates(db, phone, state)

            val = action.get("value", 0) if act == "SELECT_OPTION" else 0
            # Was `.get(val, 14)`, so anything unrecognised became the
            # afternoon - including a slot that had already been filtered out
            # for being too soon, which is how an order could be booked inside
            # the five hours the kitchen needs.
            if not 1 <= val <= len(offered):
                return f"Please pick a time by number:\n\n" + "\n".join(
                    f"{i}. {o['label']}" for i, o in enumerate(offered, 1))

            hours = offered[val - 1]["hour"]
            time_label = offered[val - 1]["label"]

            product = state.get("product", {})
            size = state.get("size") or {}
            flavor = state.get("flavor", {})
            addr = state.get("address", "")
            cake_msg = state.get("cake_message", "")
            ddate_display = state.get("delivery_date_display", state.get("delivery_date", ""))
            quantity = state.get("quantity", 1)

            breakdown = _quote(db, product, size, flavor, quantity)
            if breakdown is None:
                # The product went away mid-conversation. Saying so beats
                # quoting a number for something that can no longer be ordered.
                _clear_state(phone)
                return ("That item is no longer available. "
                        "Reply *1* to start a new order.")
            total = breakdown.line_total

            summary = (
                f"*Order Summary*\n\n"
                f"Cake: {product.get('name', 'Cake')}\n"
            )
            # Only a per-kg cake has one. Printing "Size: 1kg" against a
            # brownie invented a weight the customer never chose and we do not
            # sell it by. Gated on the product as well as on the state, so a
            # stale size left over from an earlier choice cannot put a weight
            # back on a fixed-price line.
            if size.get("name") and _needs_size(product):
                summary += f"Size: {size['name']}\n"
            # Same gate as the size line above. A fixed-price product is never
            # asked for a flavour, so printing one states a choice the customer
            # did not make - the summary read "Flavor: Classic" against the
            # rupee test cake, naming a flavour the shop does not sell.
            if flavor.get("name"):
                summary += f"Flavor: {flavor['name']}\n"
            if cake_msg:
                summary += f"Message: \"{cake_msg}\"\n"
            summary += (
                _fulfilment_line(addr)
                + f"Date: {ddate_display} — {time_label}\n\n"
                f"*Total: ₹{total:,.0f}*\n\n"
                f"Reply *confirm* to place this order.\n"
                f"Reply *cancel* to start over."
            )
            _set_state(phone, {**state, "step": "CONFIRM", "time_hours": hours, "time_label": time_label, "total": total})
            return summary

        # ─── CONFIRM ─────────────────────────
        if step == "CONFIRM" and act == "CONFIRM_ORDER":
            if not user:
                _clear_state(phone)
                return "Please share your name to create an account."

            product = state.get("product", {})
            size = state.get("size") or {}
            flavor = state.get("flavor", {})
            quantity = state.get("quantity", 1)
            addr = state.get("address", "Self Pickup")
            cake_msg = state.get("cake_message", "")
            ddate = state.get("delivery_date", "")
            time_hours = state.get("time_hours", 14)

            try:
                from app.schemas import OrderCreate, OrderItemCreate
                from app.services.order_service import create_order
                order_data = OrderCreate(
                    user_id=user.id,
                    # Without this the pricing engine sees no zone and charges
                    # nothing for delivery, so every WhatsApp order shipped free.
                    delivery_zone=state.get("delivery_zone"),
                    items=[OrderItemCreate(product_id=product.get("id", 1), quantity=quantity,
                        # Blank size for a fixed-price product. The default
                        # used to be "1kg", which the engine reads as a real
                        # SizeRule - harmless at a 1.0 multiplier, but it wrote
                        # a weight onto the order line for something never sold
                        # by weight, and every staff screen then showed it.
                        # `or ""` rather than a default flavour name. "Classic"
                        # sat here as a fallback that nothing could reach while
                        # the bot asked every customer to pick a flavour. Once
                        # fixed-price products skipped that step the fallback
                        # became live, and there is no FlavorRule called
                        # Classic - so the engine refused the whole order with
                        # "Unknown flavour: 'Classic'" and the customer was told
                        # we couldn't process it. Blank is the value the engine
                        # documents for "not chosen", and it is what _quote has
                        # always sent, which is why the quote succeeded and only
                        # the order failed.
                        customization={"size": size.get("name") or "", "flavor": (flavor or {}).get("name") or "",
                            # The WhatsApp conversation never asks about design
                            # or rush, so it must not assert values for them.
                            # Both were hardcoded to zero-cost rule names, which
                            # priced the same as "not selected" but broke
                            # outright on any deployment missing those rules.
                            "design": "", "addons": [], "rush": ""})],
                    # Recorded as what it is. The address was simply dropped
                    # before, which left the order indistinguishable from a
                    # delivery whose address had failed to save — so the
                    # kitchen packed it, a rider was assigned, and the customer
                    # was told their cake was out for delivery when they were
                    # the one coming to fetch it.
                    fulfilment="PICKUP" if addr == "Self Pickup" else "DELIVERY",
                    delivery_address=addr if addr != "Self Pickup" else None,
                    delivery_time=f"{ddate}T{time_hours:02d}:00:00",
                    notes=cake_msg or None,
                )
                order = create_order(db, order_data)
                _clear_state(phone)

                # Quote what the pricing engine actually charged, not the running
                # total from the chat state. Those could differ — the state total
                # never included delivery, so the customer was told one number and
                # the order carried another.
                amount = float(order.total_price or 0)

                # The order is NOT paid. It used to say "Confirmed" with an
                # amount and no payment step at all, which read as settled while
                # nothing had been collected and no payment link existed. Hand
                # off to the existing web checkout instead of pretending
                # WhatsApp can take money.
                # A collection has to say where to collect from. The bot used
                # to take "pickup" and then never mention it again — the
                # customer was given a payment link and left to guess where
                # the shop was.
                if order.is_pickup:
                    from app.services.store_hours import pickup_details
                    how = f"Collection: {pickup_details(db)['line']}\n"
                else:
                    how = f"Delivery to: {addr}\n"

                # Named, not just added. The amount already contains it -
                # it is read off order.total_price - but an unexplained few
                # hundred rupees over the menu price is a complaint, and the
                # website itemises it.
                rush_line = (
                    f"(includes Rs {float(order.rush_charge):,.0f} short-notice charge)\n"
                    if float(order.rush_charge or 0) > 0 else ""
                )

                return (
                    f"*Order #{order.id} created*\n\n"
                    f"Amount: Rs {amount:,.2f}\n"
                    f"{rush_line}"
                    f"Payment: pending\n"
                    f"{how}\n"
                    f"Complete your payment to confirm the order:\n"
                    f"{SITE}/orders?order_id={order.id}\n\n"
                    f"We'll start baking once payment is received. "
                    f"You'll get updates on this number."
                )
            except Exception as e:
                logger.error(f"[WA ORDER] Failed: {e}")
                _clear_state(phone)
                return f"We couldn't process your order at the moment. Please try again or order online at {SITE}"

        # ─── UNKNOWN ─────────────────────────
        reply = action.get("reply", "")
        if reply: return reply

        return (
            f"I can help you with:\n"
            f"1. Place an order\n"
            f"2. Track an order\n"
            f"3. View our menu\n\n"
            f"Or ask me anything about our cakes and services."
        )
    finally:
        db.close()
