"""
The shop receives pictures, not links to pictures.

WHAT SHRIYA REPORTED
--------------------
She does not receive photographs of an order on WhatsApp. Two separate causes,
and the first is the larger one:

  * admin_proof_ready - the message sent when a finished cake is photographed -
    had sent nothing at all. Six attempts, every one refused with 132001
    because the template had never been created at Meta. She had never once
    received it.
  * Even when it did send, the photograph was a URL printed in the message
    body. Tapping it opens a browser. It is a link, not a picture.

She also asked for the order to reach whoever bakes it with the outside and the
inside photograph of the cake. Both pictures already existed - shot for the
October set - but only the website could find them: the mapping is a table in
the frontend repository, and products.image_url is NULL for all 64 products.

WHAT THESE PIN
--------------
That a template declaring an image header is sent with one, that the picture
is converted to something Meta accepts before it goes, that a missing picture
costs a picture rather than the message or the order, and that the photographs
are recorded so a retry replays them.
"""

import pytest

from app.models.order import OrderStatus
from app.models.whatsapp_message import WhatsAppMessage, WhatsAppMessageStatus
from app.services import wa_media, wa_notifications
from app.services.product_photos import INSIDE, OUTSIDE, for_product
from tests.conftest import auth, make_order, make_user


# ─── the photo table ────────────────────────────────────────────

def test_the_backend_can_name_both_pictures_of_a_cake():
    outside, inside = for_product("Belgian Chocolate Cake")
    assert outside == "/cakes/belgian-chocolate-cake.webp"
    assert inside == "/cakes/belgian-chocolate-cake-slice.webp"


def test_every_inside_picture_belongs_to_a_cake_that_has_an_outside_one():
    """A slice with no cake above it would be a photograph nobody can place."""
    orphans = sorted(set(INSIDE) - set(OUTSIDE))
    assert not orphans, f"inside pictures for products with no outside picture: {orphans}"


def test_an_unknown_product_simply_has_no_pictures():
    """27 of the 64 products have none. That is not a fault."""
    assert for_product("A Cake Nobody Has Photographed") == (None, None)
    assert for_product(None) == (None, None)
    assert for_product("") == (None, None)


# ─── conversion ─────────────────────────────────────────────────

@pytest.fixture
def uploads(tmp_path, monkeypatch):
    monkeypatch.setattr(wa_media.settings, "UPLOAD_DIR", str(tmp_path), raising=False)
    monkeypatch.setattr(wa_media.settings, "BACKEND_BASE_URL",
                        "https://api.example.test", raising=False)
    monkeypatch.setattr(wa_media.settings, "PUBLIC_SITE_URL",
                        "https://site.example.test", raising=False)
    return tmp_path


def _webp_bytes(size=(40, 30)):
    import io

    from PIL import Image

    buffer = io.BytesIO()
    Image.new("RGB", size, (200, 120, 60)).save(buffer, format="WEBP")
    return buffer.getvalue()


def _serve(monkeypatch, payload: bytes, status=200):
    class Reply:
        status_code = status
        headers = {"etag": "W/x1"}
        content = payload

        def raise_for_status(self):
            if status >= 400:
                raise RuntimeError(f"HTTP {status}")

    monkeypatch.setattr(wa_media.httpx, "get", lambda *a, **kw: Reply())


def test_a_webp_cake_becomes_a_jpeg_meta_will_accept(uploads, monkeypatch):
    """
    The whole feature rests on this. All 30 files in public/cakes and all 18 in
    public/bakes are WebP, and Meta refuses WebP for an image message.
    """
    _serve(monkeypatch, _webp_bytes())

    url = wa_media.jpeg_for_whatsapp("/cakes/anything.webp")

    assert url and url.startswith("https://api.example.test/media/wa/")
    assert url.endswith(".jpg")

    from PIL import Image
    on_disk = uploads / "wa" / url.rsplit("/", 1)[-1]
    with Image.open(on_disk) as picture:
        assert picture.format == "JPEG"
        assert picture.mode == "RGB"


def test_an_oversized_photograph_is_brought_under_metas_limit(uploads, monkeypatch):
    """
    Nothing in the codebase resized anything. MAX_UPLOAD_MB is 10 and Meta
    refuses an image over 5MB, so a photograph off a newer phone could be
    saved happily and then refused at the one moment it mattered.
    """
    import io

    from PIL import Image

    # Noise, so it cannot be compressed away to nothing.
    import random
    random.seed(1)
    big = Image.new("RGB", (4000, 3000))
    big.putdata([(random.randrange(256), random.randrange(256), random.randrange(256))
                 for _ in range(4000 * 3000)])
    buffer = io.BytesIO()
    big.save(buffer, format="JPEG", quality=100)
    assert buffer.tell() > wa_media.MAX_BYTES, "the fixture must start over the limit"

    # A /media path is read from disk rather than fetched, which is the route a
    # photograph taken by the baker actually travels.
    (uploads / "huge.jpg").write_bytes(buffer.getvalue())

    url = wa_media.jpeg_for_whatsapp("/media/huge.jpg")

    assert url
    on_disk = uploads / "wa" / url.rsplit("/", 1)[-1]
    assert on_disk.stat().st_size <= wa_media.MAX_BYTES
    with Image.open(on_disk) as picture:
        assert max(picture.size) <= wa_media.MAX_EDGE


def test_the_conversion_happens_once(uploads, monkeypatch):
    calls = []
    payload = _webp_bytes()

    class Reply:
        status_code = 200
        headers = {"etag": "W/same"}
        content = payload

        def raise_for_status(self):
            pass

    def counted(*a, **kw):
        calls.append(1)
        return Reply()

    monkeypatch.setattr(wa_media.httpx, "get", counted)

    first = wa_media.jpeg_for_whatsapp("/cakes/x.webp")
    second = wa_media.jpeg_for_whatsapp("/cakes/x.webp")

    assert first == second
    # Fetched both times (to notice replaced art) but encoded only once.
    assert len(calls) == 2


def test_replaced_art_under_the_same_name_is_not_served_stale(uploads, monkeypatch):
    _serve(monkeypatch, _webp_bytes((40, 30)))
    first = wa_media.jpeg_for_whatsapp("/cakes/x.webp")

    class Changed:
        status_code = 200
        headers = {"etag": "W/different"}
        content = _webp_bytes((80, 60))

        def raise_for_status(self):
            pass

    monkeypatch.setattr(wa_media.httpx, "get", lambda *a, **kw: Changed())
    second = wa_media.jpeg_for_whatsapp("/cakes/x.webp")

    assert first != second, "a new picture must get a new name"


def test_a_picture_that_cannot_be_read_costs_only_the_picture(uploads, monkeypatch):
    _serve(monkeypatch, b"", status=404)
    assert wa_media.jpeg_for_whatsapp("/cakes/missing.webp") is None


def test_nonsense_is_refused_rather_than_raising(uploads, monkeypatch):
    _serve(monkeypatch, b"this is not an image")
    assert wa_media.jpeg_for_whatsapp("/cakes/not-an-image.webp") is None
    assert wa_media.jpeg_for_whatsapp(None) is None
    assert wa_media.jpeg_for_whatsapp("") is None


def test_a_path_cannot_escape_the_uploads_directory(uploads):
    assert wa_media.jpeg_for_whatsapp("/media/../../../etc/passwd") is None


# ─── what actually gets sent ────────────────────────────────────

@pytest.fixture
def shop(db):
    """An admin who has opted in, and a customer."""
    def opted(name, role, phone):
        user = make_user(db, name=name, role=role, phone=phone)
        user.whatsapp_opt_in = True
        db.commit()
        return user

    from app.models.user import UserRole
    return {
        "admin": opted("Shriya", UserRole.ADMIN, "919000000001"),
        "customer": opted("Shilpa", UserRole.CUSTOMER, "919000000002"),
    }


def add_cake(db, order, name: str, price: float = 2000.0):
    """
    Put a named cake on an order.

    make_order builds an order with no line items - every test that needs one
    adds its own - and the photographs are chosen by product name, so the name
    is the whole point here.
    """
    from app.models.order_item import OrderItem
    from app.models.product import Product

    product = Product(name=name, category="celebration", base_price=price,
                      pricing_unit="kg")
    db.add(product)
    db.flush()
    db.add(OrderItem(order_id=order.id, product_id=product.id, quantity=1,
                     price=price, customization={}))
    db.commit()
    db.refresh(order)
    return product


@pytest.fixture
def photos_convert(monkeypatch):
    """Pretend every picture converts, and record which were asked for."""
    asked: list[str] = []

    def fake(source):
        if not source:
            return None
        asked.append(source)
        return "https://api.example.test/media/wa/" + str(abs(hash(source)))[:8] + ".jpg"

    monkeypatch.setattr("app.services.wa_media.jpeg_for_whatsapp", fake)
    return asked


def test_a_new_order_arrives_with_both_pictures(db, wa_secret, shop, photos_convert):
    order = make_order(db, shop["customer"], OrderStatus.CONFIRMED)
    add_cake(db, order, "Belgian Chocolate Cake")

    wa_notifications.notify_admins_order_photos(db, order)

    rows = (db.query(WhatsAppMessage)
              .filter_by(order_id=order.id, template_key="admin_order_photo").all())
    assert len(rows) == 2, "the outside and the inside"
    views = sorted(r.payload[2] for r in rows)
    assert views == ["inside - cut open", "outside"]
    assert all(r.payload[1] == "Belgian Chocolate Cake" for r in rows)
    assert all(r.status == WhatsAppMessageStatus.SENT for r in rows)


def test_each_picture_is_recorded_so_a_retry_replays_it(db, wa_secret, shop,
                                                        photos_convert):
    """
    The outbox resends from the row. An image template resent without its
    image is refused by Meta, so the picture has to be part of the record.
    """
    order = make_order(db, shop["customer"], OrderStatus.CONFIRMED)
    add_cake(db, order, "Belgian Chocolate Cake")

    wa_notifications.notify_admins_order_photos(db, order)

    rows = (db.query(WhatsAppMessage)
              .filter_by(order_id=order.id, template_key="admin_order_photo").all())
    assert all(r.header_media_url for r in rows)
    assert len({r.header_media_url for r in rows}) == 2, "a different picture each"


def test_a_cake_with_no_photographs_sends_nothing_and_breaks_nothing(
        db, wa_secret, shop, photos_convert):
    order = make_order(db, shop["customer"], OrderStatus.CONFIRMED)
    add_cake(db, order, "A Cake Nobody Has Photographed")

    wa_notifications.notify_admins_order_photos(db, order)

    assert (db.query(WhatsAppMessage)
              .filter_by(order_id=order.id, template_key="admin_order_photo").count() == 0)


def test_the_proof_photo_is_the_picture_rather_than_a_link(db, wa_secret, shop,
                                                           photos_convert):
    order = make_order(db, shop["customer"], OrderStatus.AWAITING_APPROVAL)
    order.proof_image = "/media/proof_1_abc.jpg"
    db.commit()

    wa_notifications.notify_admin_proof_ready(db, order)

    row = (db.query(WhatsAppMessage)
             .filter_by(order_id=order.id, template_key="admin_proof_ready").one())
    assert row.header_media_url, "the photograph travels as the message's picture"
    assert "/media/proof_1_abc.jpg" in photos_convert
    # The URL is gone from the text: the body is the order and its items only.
    assert len(row.payload) == 2
    assert not any("http" in p for p in row.payload)


def test_a_proof_photo_that_cannot_be_prepared_still_tells_the_shop(
        db, wa_secret, shop, monkeypatch):
    """
    Degrade to the link, never to silence.

    This was wrong once. When the picture could not be prepared the message was
    skipped with a reason, which meant an unreadable file - a camera format
    Pillow does not know, a truncated upload - cost Shriya the one notification
    that says a cake is waiting to be approved. That is the complaint being
    fixed, not an acceptable way to fail it.
    """
    monkeypatch.setattr("app.services.wa_media.jpeg_for_whatsapp", lambda s: None)
    monkeypatch.setattr(wa_notifications.settings, "BACKEND_BASE_URL",
                        "https://api.example.test", raising=False)
    order = make_order(db, shop["customer"], OrderStatus.AWAITING_APPROVAL)
    order.proof_image = "/media/broken.jpg"
    db.commit()

    wa_notifications.notify_admin_proof_ready(db, order)

    row = (db.query(WhatsAppMessage)
             .filter_by(order_id=order.id, template_key="admin_proof_ready_link").one())
    assert row.status == WhatsAppMessageStatus.SENT
    assert row.payload[2] == "https://api.example.test/media/broken.jpg"
    assert not row.header_media_url
    # And the image template was not attempted: Meta refuses one with no image.
    assert (db.query(WhatsAppMessage)
              .filter_by(order_id=order.id, template_key="admin_proof_ready").count() == 0)


def test_a_trolley_load_does_not_become_a_wall_of_messages(db, wa_secret, shop,
                                                           photos_convert, monkeypatch):
    order = make_order(db, shop["customer"], OrderStatus.CONFIRMED)
    for cake in ("Belgian Chocolate Cake", "Tiramisu Cake",
                 "Basque Cheesecake", "Biscoff Cheesecake"):
        add_cake(db, order, cake)

    wa_notifications.notify_admins_order_photos(db, order)

    rows = (db.query(WhatsAppMessage)
              .filter_by(order_id=order.id, template_key="admin_order_photo").count())
    assert rows <= wa_notifications.PHOTO_PRODUCT_LIMIT * 2


# ─── the sender ─────────────────────────────────────────────────

def test_the_picture_becomes_a_header_component(monkeypatch, wa_secret):
    """
    Meta refuses an image template sent without its image, so the header has
    to reach the payload - and before the header component existed, there was
    no way for it to.
    """
    from app.services import whatsapp_sender as wa

    sent: dict = {}
    monkeypatch.setattr(wa, "_send", lambda payload: sent.update(payload) or {"ok": 1})

    wa.send_template("919000000001", "admin_order_photo", ["55", "A Cake", "outside"],
                     header_image="https://api.example.test/media/wa/x.jpg")

    components = sent["template"]["components"]
    assert components[0]["type"] == "header", "the picture goes above the text"
    assert components[0]["parameters"][0]["image"]["link"].endswith("/x.jpg")
    assert components[1]["type"] == "body"
    assert [p["text"] for p in components[1]["parameters"]] == ["55", "A Cake", "outside"]


def test_without_a_picture_nothing_changes(monkeypatch, wa_secret):
    from app.services import whatsapp_sender as wa

    sent: dict = {}
    monkeypatch.setattr(wa, "_send", lambda payload: sent.update(payload) or {"ok": 1})

    wa.send_template("919000000001", "order_confirmation", ["Shilpa", "55"])

    assert [c["type"] for c in sent["template"]["components"]] == ["body"]


def test_a_retry_replays_the_picture(monkeypatch, wa_secret):
    """The outbox resends from the recorded row, image included."""
    from app.services import whatsapp_sender as wa

    sent: dict = {}
    monkeypatch.setattr(wa, "_send", lambda payload: sent.update(payload) or {"ok": 1})

    wa.send_template_raw("919000000001", "admin_order_photo", "en", ["55", "A Cake", "inside"],
                         header_image="https://api.example.test/media/wa/y.jpg")

    assert sent["template"]["components"][0]["type"] == "header"


def test_a_refused_image_template_falls_back_to_the_picture(monkeypatch, wa_secret):
    """
    Falling back to text that mentions a photograph nobody can see is worse
    than falling back to the photograph with that text as its caption.
    """
    from app.services import whatsapp_sender as wa

    monkeypatch.setattr(wa, "_send", lambda payload: {"error": {"code": 132001}})
    as_image: dict = {}

    def fake_image(to, url, caption=""):
        as_image.update({"to": to, "url": url, "caption": caption})
        return {"messages": [{"id": "wamid.X"}]}

    monkeypatch.setattr(wa, "send_image", fake_image)

    wa.send_template("919000000001", "admin_order_photo", ["55", "A Cake", "outside"],
                     header_image="https://api.example.test/media/wa/z.jpg")

    assert as_image["url"].endswith("/z.jpg")
    assert "55" in as_image["caption"], "the template's own wording becomes the caption"


# ─── drift ──────────────────────────────────────────────────────

def test_the_photo_table_matches_the_frontend():
    """
    product_photos.py is generated from the frontend's map. If somebody adds
    cake photography there and does not regenerate, the new cake simply
    arrives without pictures - quiet, and quietly wrong.

    Skipped when the frontend is not checked out beside this repository, which
    is the case in CI.
    """
    from scripts.sync_product_photos import SOURCE, build, TARGET

    if not SOURCE.exists():
        pytest.skip("the frontend repository is not beside this one")

    import io
    assert build() == io.open(TARGET, encoding="utf-8").read(), (
        "product_photos.py is stale - run: python -m scripts.sync_product_photos"
    )
