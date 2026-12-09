"""
Build a Cake's design carousel: our own cakes, offered by photograph.

WHAT THERE WAS BEFORE
---------------------
Six design rules in the table — Basic Cream Finish (free), Photo Print (Rs
400), Semi-Custom (Rs 300), Full Custom (Rs 500), 2-tier (Rs 800), 3-tier (Rs
1,500) — a full admin CRUD screen for them, and a pricing engine that charges
for them. And not one of them was ever sellable, because the builder did this:

    const defaultDesign = options?.designs.find((d) => d.cost === 0)?.name

It picked the free one on the customer's behalf and never showed the list. The
five paid tiers were dead options: priced, administered, and unreachable. The
same shape as the rush ladder, which sat unsellable for the same reason until
the surcharge work (tests/test_rush_surcharge.py).

WHAT CHANGED
------------
A design rule now has an `image_url`, and the picture is what puts it on sale:

  * POST /uploads/design-image/{id} is admin-only and attaches the photograph.
  * GET /build-a-cake/options publishes image_url with every design.
  * The builder's carousel shows ONLY the designs that have a picture, so with
    none uploaded the page behaves exactly as it did. That is deliberate: the
    photographs are still being taken, and a Rs 1,500 tier with nothing to
    look at is a number nobody will agree to.
  * Picking one IS the customer's design reference. It has to be, because
    create_order refuses a custom cake with no reference_url — so a carousel
    that did not satisfy that rule could not produce an order at all.

Which is why app/core/uploads.py now accepts two URL shapes as a reference:
the customer's own staged photograph (ref_, 24 hex of randomness because the
URL is all that protects a picture off somebody's phone) and a design's
gallery photograph (design_N_, a catalogue picture with nothing to hide). What
that pattern is for is provenance, not secrecy: both shapes pin the whole
string to a name only this server writes.
"""

import io

import pytest

from app.models.order_attachment import AttachmentKind, OrderAttachment
from app.models.pricing import DesignRule, RushRule, SizeRule
from app.models.product import Product

from tests.conftest import auth


PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c4"
    "890000000a49444154789c6360000002000100ffff03000006000557bfabd400"
    "00000049454e44ae426082"
)


def _file(data=PNG, name="tiered.png", kind="image/png"):
    return {"file": (name, io.BytesIO(data), kind)}


@pytest.fixture
def designs(db):
    """The free finish and one paid tier, as production has them."""
    free = DesignRule(name="Basic Cream Finish", cost=0.0, is_active=True)
    tiered = DesignRule(name="Tiered Cake (2 tier)", cost=800.0, is_active=True)
    db.add_all([free, tiered])
    db.commit()
    db.refresh(free)
    db.refresh(tiered)
    return free, tiered


@pytest.fixture
def cake(db, designs):
    """
    The vanilla sponge, plus everything /build-a-cake/options insists on.

    Both sponge products have to be here: _sponge_products 503s the whole
    options call if either is missing, rather than returning a short list that
    would look deliberate.
    """
    product = Product(name="Vanilla Base Cake", category="vanilla-base",
                      base_price=2250.0, is_available=True)
    db.add_all([
        product,
        Product(name="Chocolate Base Cake", category="chocolate-base",
                base_price=2450.0, is_available=True),
        SizeRule(name="1kg", multiplier=1.0, is_active=True),
        RushRule(name="Standard (24hr+)", cost=0.0, is_active=True),
    ])
    db.commit()
    db.refresh(product)
    return product


def _upload(client, admin, design_id, **kw):
    return client.post(f"/uploads/design-image/{design_id}",
                       files=_file(**kw), headers=auth(admin))


# ─── PUTTING THE PICTURE ON ───────────────────────────


def test_an_admin_photographs_a_design(client, db, admin, designs):
    _, tiered = designs

    res = _upload(client, admin, tiered.id)
    assert res.status_code == 200, res.text

    url = res.json()["image_url"]
    assert url.startswith(f"/media/design_{tiered.id}_")
    assert url.endswith(".png")

    db.refresh(tiered)
    assert tiered.image_url == url


def test_a_customer_cannot_photograph_a_design(client, customer, designs):
    """
    The catalogue is the shop's. This is the one line between the open upload
    the builder uses for the customer's own picture and a write onto a
    priced row everybody sees.
    """
    _, tiered = designs
    res = client.post(f"/uploads/design-image/{tiered.id}",
                      files=_file(), headers=auth(customer))
    assert res.status_code in (401, 403), res.text


def test_an_anonymous_upload_is_refused(client, designs):
    _, tiered = designs
    res = client.post(f"/uploads/design-image/{tiered.id}", files=_file())
    assert res.status_code in (401, 403), res.text


def test_a_design_that_does_not_exist_is_a_404(client, admin):
    res = _upload(client, admin, 9999)
    assert res.status_code == 404, res.text


def test_the_bytes_decide_the_extension(client, admin, designs):
    """
    Same rule as every other upload: /media is served by StaticFiles, which
    types a file by its extension, so a ".png" full of markup would come back
    as a live document on the API's own origin.
    """
    _, tiered = designs
    res = _upload(client, admin, tiered.id,
                  data=b"<html>not a picture</html>", name="cake.png")
    assert res.status_code == 400, res.text


def test_replacing_a_photograph_keeps_the_old_file(client, db, admin, designs):
    """
    The new picture gets a new name, so an order placed against last month's
    photograph still shows the cake that was actually ordered.
    """
    _, tiered = designs
    first = _upload(client, admin, tiered.id).json()["image_url"]
    second = _upload(client, admin, tiered.id).json()["image_url"]

    assert first != second
    db.refresh(tiered)
    assert tiered.image_url == second

    import os

    from app.config import get_settings
    upload_dir = get_settings().UPLOAD_DIR
    assert os.path.isfile(os.path.join(upload_dir, first.rsplit("/", 1)[-1]))


# ─── WHAT THE BUILDER IS TOLD ─────────────────────────


def test_options_publishes_the_picture(client, admin, designs, cake):
    _, tiered = designs
    url = _upload(client, admin, tiered.id).json()["image_url"]

    res = client.get("/build-a-cake/options")
    assert res.status_code == 200, res.text
    by_name = {d["name"]: d for d in res.json()["designs"]}

    assert by_name["Tiered Cake (2 tier)"]["image_url"] == url
    assert by_name["Tiered Cake (2 tier)"]["cost"] == 800.0


def test_a_design_with_no_picture_is_published_with_none(client, designs, cake):
    """
    Not omitted — published as null. The carousel filters on this field, and a
    missing key would have it rendering a card with a broken picture.
    """
    res = client.get("/build-a-cake/options")
    by_name = {d["name"]: d for d in res.json()["designs"]}

    assert set(by_name) == {"Basic Cream Finish", "Tiered Cake (2 tier)"}
    assert all(d["image_url"] is None for d in by_name.values())


def test_nothing_is_offered_before_the_photographs_arrive(client, designs, cake):
    """
    The shell, stated as a test. Shipping the carousel ahead of the pictures
    must not change the page: with no image_url anywhere there is nothing for
    it to show, and the builder goes on choosing the free finish.
    """
    res = client.get("/build-a-cake/options")
    with_pictures = [d for d in res.json()["designs"] if d["image_url"]]
    assert with_pictures == []


def test_switching_a_design_off_takes_it_out_of_the_carousel(client, db, admin, designs, cake):
    """
    The photograph does not override the Active toggle. Both have to say yes.
    """
    _, tiered = designs
    _upload(client, admin, tiered.id)

    res = client.patch(f"/admin/designs/{tiered.id}/toggle", headers=auth(admin))
    assert res.status_code == 200, res.text

    names = [d["name"] for d in client.get("/build-a-cake/options").json()["designs"]]
    assert "Tiered Cake (2 tier)" not in names


def test_taking_the_picture_off_keeps_the_price_and_the_rule(client, db, admin, designs):
    """
    How a design comes off the carousel without being deleted: PATCH the
    picture away. The rule, its price and every order placed against it stay.
    """
    _, tiered = designs
    _upload(client, admin, tiered.id)

    res = client.patch(
        f"/admin/designs/{tiered.id}",
        json={"name": tiered.name, "cost": 800.0, "image_url": None},
        headers=auth(admin),
    )
    assert res.status_code == 200, res.text
    assert res.json()["image_url"] is None
    assert res.json()["cost"] == 800.0

    db.refresh(tiered)
    assert tiered.image_url is None
    assert tiered.is_active is True


def test_editing_a_price_does_not_wipe_the_picture(client, db, admin, designs):
    """
    The admin rules screen sends name and cost only. PATCH is exclude_unset,
    so a price correction must leave the photograph where it is — otherwise
    fixing a typo silently takes the design off sale.
    """
    _, tiered = designs
    url = _upload(client, admin, tiered.id).json()["image_url"]

    res = client.patch(
        f"/admin/designs/{tiered.id}",
        json={"name": tiered.name, "cost": 850.0},
        headers=auth(admin),
    )
    assert res.status_code == 200, res.text
    assert res.json()["image_url"] == url
    assert res.json()["cost"] == 850.0


# ─── THE PRICE, AND THE ORDER ─────────────────────────


def test_picking_a_tier_costs_what_the_rule_says(client, designs, cake):
    body = {
        "product_id": cake.id,
        "quantity": 1,
        "customization": {"size": "1kg", "flavor": "", "design": "Tiered Cake (2 tier)",
                          "addons": [], "rush": "Standard (24hr+)"},
    }
    res = client.post("/pricing/calculate", json=body)
    assert res.status_code == 200, res.text
    assert res.json()["breakdown"]["design_cost"] == 800.0
    assert res.json()["total"] == 2250.0 + 800.0


def test_the_tier_is_charged_once_per_cake_not_per_kilo(client, db, designs, cake):
    """
    A design is flat work, not an ingredient: it is added to the item total
    after the size multiplier, so a 2kg cake does not pay twice for the
    stacking.
    """
    db.add(SizeRule(name="2kg", multiplier=2.0, is_active=True))
    db.commit()

    def total(size):
        return client.post("/pricing/calculate", json={
            "product_id": cake.id, "quantity": 1,
            "customization": {"size": size, "flavor": "", "design": "Tiered Cake (2 tier)",
                              "addons": [], "rush": "Standard (24hr+)"},
        }).json()["total"]

    assert total("1kg") == 2250.0 + 800.0
    assert total("2kg") == 4500.0 + 800.0


def _order_body(product_id, design, reference_url):
    return {
        "fulfilment": "PICKUP",
        "payment_method": "ONLINE",
        "delivery_address": "Flat 1, Lucknow",
        "items": [{"product_id": product_id, "quantity": 1, "customization": {
            "size": "1kg", "flavor": "", "design": design, "addons": [],
            "rush": "Standard (24hr+)", "message": "",
            "reference_url": reference_url,
        }}],
    }


def test_our_own_photograph_is_accepted_as_the_reference(client, db, admin, customer, designs, cake):
    """
    The whole carousel depends on this. create_order refuses a custom cake
    with no reference_url, and the customer who picks one of our cakes has no
    upload of their own — so the design's own picture has to be a reference
    the schema will take.
    """
    _, tiered = designs
    url = _upload(client, admin, tiered.id).json()["image_url"]

    res = client.post("/orders", json=_order_body(cake.id, tiered.name, url),
                      headers=auth(customer))
    assert res.status_code == 201, res.text
    order_id = res.json()["id"]

    photos = db.query(OrderAttachment).filter(
        OrderAttachment.order_id == order_id,
        OrderAttachment.kind == AttachmentKind.PHOTO,
    ).all()
    assert len(photos) == 1
    assert photos[0].file_url == url

    notes = db.query(OrderAttachment).filter(
        OrderAttachment.order_id == order_id,
        OrderAttachment.kind == AttachmentKind.NOTE,
    ).all()
    assert notes == [], "the picture is there; nobody should be asked for it on WhatsApp"


def test_the_order_is_charged_for_the_tier(client, db, admin, customer, designs, cake):
    _, tiered = designs
    url = _upload(client, admin, tiered.id).json()["image_url"]

    res = client.post("/orders", json=_order_body(cake.id, tiered.name, url),
                      headers=auth(customer))
    assert res.status_code == 201, res.text
    assert res.json()["total_price"] == 2250.0 + 800.0


def test_a_url_we_did_not_write_is_still_refused(client, customer, cake):
    """
    Widening the pattern widened it by one shape, not into a hole. Anything
    outside the two names this server writes is still rejected before it
    reaches the order.
    """
    for bad in [
        "/media/product_1_a1b2c3d4.jpg",          # a real file, wrong kind
        "/media/design_1_a1b2c3d4.svg",           # an extension StaticFiles would serve live
        "/media/design_x_a1b2c3d4.jpg",           # no id
        "/media/../etc/passwd",
        "https://example.com/cake.jpg",
    ]:
        res = client.post("/orders", json=_order_body(cake.id, "Basic Cream Finish", bad),
                          headers=auth(customer))
        assert res.status_code == 422, f"{bad} was accepted: {res.text}"


def test_a_design_photograph_that_has_gone_leaves_a_note_not_a_refusal(
    client, db, customer, designs, cake,
):
    """
    Same rule as a missing staged reference, and for the same reason: the last
    thing between a customer and a placed order must never be a photograph.
    """
    _, tiered = designs
    missing = f"/media/design_{tiered.id}_deadbeef.jpg"

    res = client.post("/orders", json=_order_body(cake.id, tiered.name, missing),
                      headers=auth(customer))
    assert res.status_code == 201, res.text

    notes = db.query(OrderAttachment).filter(
        OrderAttachment.order_id == res.json()["id"],
        OrderAttachment.kind == AttachmentKind.NOTE,
    ).all()
    assert len(notes) == 1
    assert "did not reach us" in notes[0].body
