"""
Pricing Engine — calculates the full price breakdown for any item + customization.

This module is the single authority on what an order costs. The checkout
preview, order creation and the WhatsApp flow all price through here, so a
quote and a charge cannot disagree.

Lookups are STRICT. A name that does not match an active rule is rejected
rather than silently priced at zero: `_lookup_or_zero` used to return 0.0 for
anything it could not find, so a client could drop a premium simply by
mis-typing it —

    exact:      size "5kg" + flavor "Belgian Chocolate"   -> Rs 7000
    mangled:    size "5kg " + flavor "belgian chocolate"  -> Rs 1000

Matching is case- and whitespace-insensitive so honest clients are unaffected;
an empty string still means "not selected" and legitimately costs nothing.

To add a new pricing dimension:
1. Create a new rule model in app/models/pricing.py
2. Add a lookup step in calculate_item_price() below
3. Add the cost to the breakdown
4. Register the admin CRUD route in app/api/routes/admin.py
"""

import re

from sqlalchemy import func
from sqlalchemy.orm import Session
from fastapi import HTTPException

from app.models.product import Product, PRICING_ROW_TAG
from app.models.product_option import ProductOption
from app.models.pricing import SizeRule, FlavorRule, DesignRule, AddonRule, RushRule
from app.models.delivery import DeliveryZone
from app.schemas import ItemCustomization, PriceBreakdown, PricingRequest, PricingResponse

# A customised cake starts at 1kg - there is not enough cake below that to
# carry a design. Lives here rather than in the Build a Cake route because
# this is where it is enforced; the route imports it so the list it offers and
# the rule it is held to cannot drift apart.
#
# It applies only to products tagged PRICING_ROW_TAG, which are the builder's
# four sponge rows and nothing else. The catalogue's own per-kg cakes are
# untouched and still sell at 500g.
MIN_CUSTOM_CAKE_KG = 1.0

# "500g" -> 0.5, "1kg" -> 1.0, "1.5kg" -> 1.5, "500gm" -> 0.5.
_SIZE_WEIGHT = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*(kgs?|gms?|g)\s*$", re.IGNORECASE)


def size_weight_kg(name: str | None) -> float | None:
    """
    The weight a size label names, in kilograms, or None if it names none.

    Read from the label rather than from the SizeRule's multiplier, which is a
    *price* multiplier. They agree in this shop today — 500g is priced at 0.5x
    — but the admin can edit a multiplier, and the day somebody discounts bulk
    by pricing 3kg at 2.6x, a weight read from multipliers starts being wrong
    without anything saying so.
    """
    found = _SIZE_WEIGHT.match(name or "")
    if not found:
        return None
    value = float(found.group(1))
    return value if found.group(2).lower().startswith("kg") else value / 1000.0

# The floor under every paid delivery zone.
#
# Delivery used to be priced per area with no common rule, from ₹50 to ₹150,
# which was below what any of those runs actually cost. The list is now a
# standard ladder with this as its bottom rung. Enforced on the way IN, by
# DeliveryZoneCreate, so the number stored, the number the checkout dropdown
# shows and the number charged are all the same one.
#
# Self pickup is a zone row charging 0 and is deliberately not held to this.
MIN_DELIVERY_CHARGE = 100.0

# The one delivery option that is not an area: the founder takes it herself,
# anywhere in the city, for a flat fee. Named here because checkout has to
# recognise it to give it its own card rather than burying it in the area
# dropdown, and because `lookup_delivery_charge` must keep treating it as an
# ordinary zone — it is the thing that makes the charge apply with no new
# plumbing anywhere else.
FOUNDER_DELIVERY_ZONE = "Hand-delivered by the founder"


def _normalise(name: str | None) -> str:
    """Collapse whitespace and case so 'belgian  chocolate ' matches its rule."""
    return " ".join((name or "").split()).strip().lower()


def _find_rule(db: Session, model, name: str, label: str):
    """
    Look up an active rule by name, tolerating case and spacing.

    Returns None when `name` is blank (the option was not chosen). Raises 400
    when a non-blank name matches nothing — pricing must never quietly discount.
    """
    wanted = _normalise(name)
    if not wanted:
        return None

    row = (
        db.query(model)
        .filter(
            func.lower(func.trim(model.name)) == wanted,
            model.is_active == True,
        )
        .first()
    )
    if row is None:
        raise HTTPException(
            status_code=400,
            detail=f"Unknown {label}: '{name}'. Choose one of the available options.",
        )
    return row


def _resolve_option(db: Session, product: Product, chosen: str):
    """
    The product option the customer picked, or None if this product has none.

    A product with options is priced only from them - the global SizeRule table
    is not consulted for it - so a size that is not one of its options is not
    selectable, and saying so is the whole mechanism. No product is named here;
    the rule is the same for every one of them.

    A blank choice is rejected rather than defaulted. These options are not
    proportional to each other: a tea cake is Rs 800 as a loaf and Rs 1,700 as
    a round, so guessing which one the customer meant is guessing what to
    charge them.
    """
    options = [o for o in (product.options or []) if o.is_active]
    if not options:
        return None

    wanted = _normalise(chosen)
    if wanted:
        for option in options:
            if _normalise(option.label) == wanted:
                return option

    available = ", ".join(o.label for o in options)
    if not wanted:
        raise HTTPException(
            status_code=400,
            detail=f"Choose a size for '{product.name}': {available}.",
        )
    raise HTTPException(
        status_code=400,
        detail=(
            f"'{chosen}' is not available for '{product.name}'. "
            f"Choose one of: {available}."
        ),
    )


def _cost_of(db: Session, model, name: str, cost_field: str, label: str) -> float:
    row = _find_rule(db, model, name, label)
    return float(getattr(row, cost_field)) if row else 0.0


def lookup_delivery_charge(db: Session, delivery_zone_name: str | None) -> float:
    """
    Charge for a delivery zone. Blank means pickup (free); an unrecognised zone
    is rejected rather than treated as free delivery.
    """
    wanted = _normalise(delivery_zone_name)
    if not wanted:
        return 0.0

    zone = (
        db.query(DeliveryZone)
        .filter(
            func.lower(func.trim(DeliveryZone.area_name)) == wanted,
            DeliveryZone.is_active == True,
        )
        .first()
    )
    if zone is None:
        raise HTTPException(
            status_code=400,
            detail=f"We don't deliver to '{delivery_zone_name}'. Please choose a listed delivery area.",
        )
    return float(zone.charge)


def calculate_item_price(
    db: Session,
    product: Product,
    customization: ItemCustomization,
    quantity: int = 1,
    delivery_zone_name: str | None = None,
) -> PriceBreakdown:
    """Calculate the full price breakdown for a single order line."""

    if quantity < 1:
        # Defence in depth; the schema also constrains this. A zero or negative
        # quantity produced a free or negative line total.
        raise HTTPException(status_code=400, detail="Quantity must be at least 1")

    base_price = product.base_price

    # ── Size ──
    # Size is a pricing dimension only for per-kg products. For a fixed-price
    # item - a brownie, a loaf, a pack of six buns - base_price IS the price,
    # so a size cannot be allowed to multiply it: a Rs 400 brownie ordered at
    # "2kg" would have been billed Rs 800.
    #
    # A size sent for a fixed-price product is ignored rather than rejected.
    # Every existing client sends one unconditionally (the product page
    # hardcodes "1kg", the builder defaults to it, the WhatsApp flow always
    # asks), so rejecting would break checkout for these products the moment
    # the first one is created. Ignoring is safe by construction - the
    # multiplier is the literal 1.0 and no SizeRule is ever consulted - and
    # this can be tightened to a 400 once those callers stop sending a size.
    #
    # A product may instead carry its own options - the weights and shapes that
    # particular product is sold in. Those replace the global SizeRule table
    # for it entirely, which is how a cake that is not sold under 1kg stops
    # offering 500g without the engine knowing which cake it is.
    option = _resolve_option(db, product, customization.size)
    if option is not None:
        option_label = option.label
        size_adjusted = option.price_for(base_price)
        # Reported for the breakdown only. An option priced outright has no
        # multiplier to report, so it shows as 1.0 against its own price.
        size_multiplier = float(option.multiplier) if option.multiplier is not None else 1.0
    elif product.pricing_unit == "kg":
        option_label = _normalise(customization.size) and customization.size or ""
        size_row = _find_rule(db, SizeRule, customization.size, "size")
        # The builder's sponge rows are not sold under 1kg. /build-a-cake/options
        # already stops offering the smaller sizes, but that list is only a
        # list: the cart posts a size string, so without this a 500g custom
        # cake remains orderable by anyone who sends one.
        if (size_row is not None
                and PRICING_ROW_TAG in (product.tags or [])
                and float(size_row.multiplier) < MIN_CUSTOM_CAKE_KG):
            raise HTTPException(
                status_code=400,
                detail=(f"A customised cake starts at {MIN_CUSTOM_CAKE_KG:g}kg. "
                        f"Choose 1kg or larger."),
            )
        # This cake's own floor. Same reasoning as the rule above it: the menu
        # already stops offering the smaller sizes, but the cart posts a size
        # string, so without this a 500g Basque cheesecake remains orderable
        # by anyone who sends one — and the first anybody would know of it is
        # the kitchen being handed an order it cannot bake.
        floor = float(product.min_weight_kg or 0)
        if floor > 0:
            ordered = size_weight_kg(customization.size)
            if ordered is None:
                # No size named. That prices as 1kg, so it is only a problem
                # for a cake whose floor is above 1kg.
                if floor > 1.0:
                    raise HTTPException(
                        status_code=400,
                        detail=(f"'{product.name}' starts at {floor:g}kg. "
                                f"Choose a size of {floor:g}kg or larger."),
                    )
            elif ordered < floor - 1e-9:
                raise HTTPException(
                    status_code=400,
                    detail=(f"'{product.name}' starts at {floor:g}kg, so it is not "
                            f"made in {customization.size}."),
                )
        size_multiplier = float(size_row.multiplier) if size_row else 1.0
        size_adjusted = round(base_price * size_multiplier, 2)
    else:
        option_label = ""
        size_multiplier = 1.0
        size_adjusted = round(base_price * size_multiplier, 2)

    # ── Flavor ──
    flavor_cost = _cost_of(db, FlavorRule, customization.flavor, "extra_cost", "flavour")

    # ── Design ──
    design_cost = _cost_of(db, DesignRule, customization.design, "cost", "design")

    # ── Addons (multiple) ──
    addon_details: dict[str, float] = {}
    addon_total = 0.0
    for addon_name in customization.addons:
        cost = _cost_of(db, AddonRule, addon_name, "cost", "addon")
        addon_details[addon_name] = cost
        addon_total += cost

    # ── Rush ──
    rush_cost = _cost_of(db, RushRule, customization.rush, "cost", "rush option")
    # The backstop. /build-a-cake/options stops offering a paid rush while
    # same-day is blocked, but that endpoint returns a list and the cart posts
    # a name, so a page loaded before the block went on could still buy one.
    # The bot cannot reach this: its conversation never asks about rush and
    # always sends an empty string.
    from app.services.store_hours import rush_is_sellable
    if rush_cost > 0 and not rush_is_sellable(db, rush_cost):
        raise HTTPException(
            status_code=422,
            detail=("We are not taking same-day orders at the moment, so that "
                    "rush option is not available. The earliest is tomorrow."),
        )

    # ── Delivery ──
    # Reported here for display only. Delivery is charged ONCE per order (see
    # lookup_delivery_charge + create_order) — folding it into item_total would
    # bill it per line AND multiply it by quantity.
    delivery_charge = lookup_delivery_charge(db, delivery_zone_name)

    # ── Totals ──
    item_total = round(size_adjusted + flavor_cost + design_cost + addon_total + rush_cost, 2)
    line_total = round(item_total * quantity, 2)

    return PriceBreakdown(
        base_price=base_price,
        option_label=option_label,
        size_multiplier=size_multiplier,
        size_adjusted=size_adjusted,
        flavor_cost=flavor_cost,
        design_cost=design_cost,
        addon_cost=addon_total,
        addon_details=addon_details,
        rush_cost=rush_cost,
        delivery_charge=delivery_charge,
        item_total=item_total,
        quantity=quantity,
        line_total=line_total,
    )


def calculate_price(db: Session, request: PricingRequest) -> PricingResponse:
    """Public entry point — validates product exists and returns pricing."""
    product = db.query(Product).filter(Product.id == request.product_id).first()
    if not product:
        raise HTTPException(status_code=404, detail=f"Product {request.product_id} not found")

    breakdown = calculate_item_price(
        db=db,
        product=product,
        customization=request.customization,
        quantity=request.quantity,
        delivery_zone_name=request.delivery_zone,
    )
    return PricingResponse(breakdown=breakdown, total=breakdown.line_total)
