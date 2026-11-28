"""
A cake that is not baked below a certain weight must not be sellable below it.

THE PROBLEM
-----------
The size ladder is shop-wide. A per-kg product with no options of its own is
offered every weight the shop sells, because the ladder knows nothing about
any particular cake. That is wrong for the ones with a floor: a Basque
cheesecake is not baked at 500g, and offering it was offering something the
kitchen would have to refuse after the money had been taken.

WHY THE MENU FILTER IS NOT ENOUGH
---------------------------------
There is already a rule shaped exactly like this one — the Build a Cake sponge
rows, which do not go below 1kg — and the comment on it says why it lives in
the pricing engine rather than in the page: "that list is only a list: the
cart posts a size string, so without this a 500g custom cake remains orderable
by anyone who sends one". The same is true here. The menu filtering the ladder
is a courtesy to the customer; this is the part that makes it a rule.

READING THE WEIGHT
------------------
From the size's *name*, not its multiplier. They agree in this shop today —
500g is priced at 0.5x — but multiplier is a price multiplier, editable from
the admin Sizes tab, and bulk discounting would silently decouple the two.
"""

import pytest

from app.services.pricing_engine import size_weight_kg


# ── Reading a weight out of a label ──────────────────────────────────────


@pytest.mark.parametrize("label,expected", [
    # Every size the shop actually has, as of this being written.
    ("500g", 0.5),
    ("1kg", 1.0),
    ("1.5kg", 1.5),
    ("2kg", 2.0),
    ("2.5kg", 2.5),
    ("3kg", 3.0),
    ("3.5kg", 3.5),
    ("5kg", 5.0),
    # Spellings a human might type into the admin Sizes tab.
    ("500gm", 0.5),
    ("1 kg", 1.0),
    (" 2KG ", 2.0),
    ("1kgs", 1.0),
])
def test_it_reads_the_weight(label, expected):
    assert size_weight_kg(label) == pytest.approx(expected)


@pytest.mark.parametrize("label", ["", None, "half kg", "100", "large", "Tub"])
def test_a_label_naming_no_weight_reads_as_none(label):
    """
    None means "cannot tell", and the caller treats that as "do not block".
    Guessing would be worse than not knowing: a size the shop deliberately
    added would stop being sellable because this function could not parse it.
    """
    assert size_weight_kg(label) is None


def test_it_is_not_reading_the_price_multiplier(db):
    """
    The trap this exists to avoid.

    If somebody discounts bulk by pricing 3kg at 2.6x, a weight read from
    multipliers starts being wrong with nothing to say so.
    """
    from app.models.pricing import SizeRule

    row = SizeRule(name="3kg", multiplier=2.6, is_active=True)
    db.add(row)
    db.commit()

    assert size_weight_kg(row.name) == 3.0


# ── The rule itself ──────────────────────────────────────────────────────


@pytest.fixture
def ladder(db):
    from app.models.pricing import SizeRule

    for name, mult in [("500g", 0.5), ("1kg", 1.0), ("1.5kg", 1.5), ("2kg", 2.0)]:
        db.add(SizeRule(name=name, multiplier=mult, is_active=True))
    db.commit()


@pytest.fixture
def cheesecake(db, ladder):
    """A per-kg cake that is not baked under 1kg."""
    from app.models.product import Product

    p = Product(name="Basque Cheesecake", category="specialty", base_price=2500.0,
                pricing_unit="kg", is_available=True, tags=[], min_weight_kg=1.0)
    db.add(p)
    db.commit()
    db.refresh(p)
    return p


@pytest.fixture
def ordinary(db, ladder):
    """A per-kg cake with no floor — every existing product."""
    from app.models.product import Product

    p = Product(name="Vanilla Cake", category="vanilla-base", base_price=1200.0,
                pricing_unit="kg", is_available=True, tags=[])
    db.add(p)
    db.commit()
    db.refresh(p)
    return p


def _price(db, product, size):
    from app.schemas import ItemCustomization
    from app.services.pricing_engine import calculate_item_price

    return calculate_item_price(
        db, product=product,
        customization=ItemCustomization(size=size), quantity=1,
    )


def test_a_size_below_the_floor_is_refused(db, cheesecake):
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as caught:
        _price(db, cheesecake, "500g")
    assert caught.value.status_code == 400
    # The message has to name the cake and the floor; "invalid size" sends a
    # customer back to a list that still shows the size they just picked.
    assert "1kg" in str(caught.value.detail)
    assert "Basque" in str(caught.value.detail)


def test_the_floor_itself_is_allowed(db, cheesecake):
    """Off-by-one in the obvious direction: >= and not >."""
    assert _price(db, cheesecake, "1kg") is not None


def test_a_size_above_the_floor_is_allowed(db, cheesecake):
    assert _price(db, cheesecake, "2kg") is not None


def test_a_cake_with_no_floor_still_sells_at_500g(db, ordinary):
    """
    The catalogue's ordinary per-kg cakes are untouched. A rule that quietly
    applied to everything would withdraw half the menu's smallest size.
    """
    assert _price(db, ordinary, "500g") is not None


def test_an_unknown_size_label_does_not_blow_up(db, cheesecake):
    """
    An unparseable label means "cannot tell", and cannot-tell must not be
    treated as below the floor — that would reject a size the shop sells.
    """
    from fastapi import HTTPException

    try:
        _price(db, cheesecake, "")
    except HTTPException as e:
        # If it is refused at all it must be for some other reason, not ours.
        assert "starts at" not in str(e.detail)
