"""
Outbound WhatsApp: who gets told what, and what happens when Meta misbehaves.

The governing rule throughout: a notification problem must never corrupt or
roll back an order transition that has already been committed.
"""

import pytest

from app.config import get_settings
from app.models.order import OrderStatus
from app.models.user import UserRole
from app.models.whatsapp_message import WhatsAppMessage, WhatsAppMessageStatus
from app.services import wa_outbox, wa_templates

from tests.conftest import auth, make_order, make_user

settings = get_settings()


def templates_sent(db, order_id=None):
    q = db.query(WhatsAppMessage)
    if order_id:
        q = q.filter(WhatsAppMessage.order_id == order_id)
    return q.order_by(WhatsAppMessage.id.asc()).all()


def keys_sent(db, order_id=None, status=WhatsAppMessageStatus.SENT):
    return [m.template_key for m in templates_sent(db, order_id) if m.status == status]


@pytest.fixture
def staffed(db):
    """An admin, a baker, a rider and a customer, all opted in."""
    def opted(name, role, phone):
        u = make_user(db, name, role, phone=phone)
        u.whatsapp_opt_in = True
        db.commit()
        return u

    return {
        "admin": opted("Shriya", UserRole.ADMIN, "+919554444462"),
        "baker": opted("Baker", UserRole.BAKER, "+919111111111"),
        "rider": opted("Rider", UserRole.RIDER, "+919333333333"),
        "customer": opted("Priya", UserRole.CUSTOMER, "+919222222222"),
    }


# ─── 21-23. THE RIGHT PERSON GETS THE RIGHT MESSAGE ──

def test_assignment_notifies_the_baker(client, db, wa_secret, staffed):
    """
    Assignment used to write order.status directly, so the baker template
    existed but could never fire.
    """
    order = make_order(db, staffed["customer"], OrderStatus.CONFIRMED)
    res = client.post(f"/admin/orders/{order.id}/assign-baker",
                      headers=auth(staffed["admin"]),
                      json={"staff_id": staffed["baker"].id})
    assert res.status_code == 200

    sent = [m for m in templates_sent(db, order.id) if m.template_key == "baker_new_order"]
    assert len(sent) == 1
    assert sent[0].recipient.endswith("9111111111")
    assert sent[0].status == WhatsAppMessageStatus.SENT


def test_admin_assign_buttons_accept_an_empty_body(client, db, wa_secret, staffed):
    """The admin UI posts `{}`; this returned 422 and both buttons were dead."""
    order = make_order(db, staffed["customer"], OrderStatus.CONFIRMED)
    res = client.post(f"/admin/orders/{order.id}/assign-baker",
                      headers=auth(staffed["admin"]), json={})
    assert res.status_code == 200, res.text


def test_out_for_delivery_notifies_the_customer(client, db, wa_secret, staffed):
    """The proposal promised this and the dispatcher had no branch for it."""
    order = make_order(db, staffed["customer"], OrderStatus.PACKAGED, staffed["rider"])
    res = client.post(f"/orders/{order.id}/rider-pickup", headers=auth(staffed["rider"]))
    assert res.status_code == 200

    assert "order_out_for_delivery" in keys_sent(db, order.id)
    row = next(m for m in templates_sent(db, order.id)
               if m.template_key == "order_out_for_delivery")
    assert row.recipient.endswith("9222222222"), "went to the wrong number"


def test_baker_starting_work_is_not_told_to_redo_it(client, db, wa_secret, staffed):
    """IN_PRODUCTION fired the rework template on both routes into it."""
    order = make_order(db, staffed["customer"], OrderStatus.ASSIGNED, baker=staffed["baker"])
    res = client.post(f"/baker/orders/{order.id}/start-baking", headers=auth(staffed["baker"]))
    assert res.status_code == 200

    assert "order_rework" not in keys_sent(db, order.id)


def test_quality_check_rejection_does_send_rework(client, db, wa_secret, staffed):
    order = make_order(db, staffed["customer"], OrderStatus.AWAITING_APPROVAL,
                       baker=staffed["baker"])
    from app.schemas import StatusUpdate
    from app.services.order_service import update_order_status

    update_order_status(db, order.id, StatusUpdate(status="IN_PRODUCTION"), rework=True)
    assert "order_rework" in keys_sent(db, order.id)


def test_rider_assigned_after_packaging_is_notified(client, db, wa_secret, staffed):
    """No PACKAGED transition is coming, so nothing used to tell them."""
    order = make_order(db, staffed["customer"], OrderStatus.PACKAGED)
    res = client.post(f"/admin/orders/{order.id}/assign-rider",
                      headers=auth(staffed["admin"]),
                      json={"staff_id": staffed["rider"].id})
    assert res.status_code == 200

    assert "rider_new_delivery" in keys_sent(db, order.id)


def test_rider_is_not_notified_twice_on_the_packaged_transition(client, db, wa_secret, staffed):
    order = make_order(db, staffed["customer"], OrderStatus.AWAITING_APPROVAL,
                       rider=staffed["rider"], baker=staffed["baker"])
    from app.schemas import StatusUpdate
    from app.services.order_service import update_order_status

    update_order_status(db, order.id, StatusUpdate(status="PACKAGED"))
    assert keys_sent(db, order.id).count("rider_new_delivery") == 1


def test_no_message_reaches_a_recipient_without_opt_in(client, db, wa_secret, staffed):
    staffed["customer"].whatsapp_opt_in = False
    db.commit()

    order = make_order(db, staffed["customer"], OrderStatus.PACKAGED, staffed["rider"])
    client.post(f"/orders/{order.id}/rider-pickup", headers=auth(staffed["rider"]))

    row = next(m for m in templates_sent(db, order.id)
               if m.template_key == "order_out_for_delivery")
    assert row.status == WhatsAppMessageStatus.SKIPPED
    assert "opt-in" in (row.last_error or "")


def test_delivered_notifies_customer_and_admin(client, db, wa_secret, staffed):
    order = make_order(db, staffed["customer"], OrderStatus.OUT_FOR_DELIVERY, staffed["rider"])
    client.post(f"/orders/{order.id}/rider-delivered", headers=auth(staffed["rider"]))

    keys = keys_sent(db, order.id)
    assert "order_delivered" in keys
    assert "order_delivered_admin" in keys


# ─── 24-28. FAILURE HANDLING ─────────────────────────

def test_meta_failure_does_not_corrupt_the_order_status(client, db, wa_secret, staffed, monkeypatch):
    from app.services import whatsapp_sender

    monkeypatch.setattr(whatsapp_sender, "_send",
                        lambda payload: {"error": {"message": "Template does not exist", "code": 132001}})

    order = make_order(db, staffed["customer"], OrderStatus.PACKAGED, staffed["rider"])
    res = client.post(f"/orders/{order.id}/rider-pickup", headers=auth(staffed["rider"]))

    assert res.status_code == 200
    db.refresh(order)
    assert order.status == OrderStatus.OUT_FOR_DELIVERY, "a Meta error rolled back a real transition"

    failed = [m for m in templates_sent(db, order.id) if m.status == WhatsAppMessageStatus.FAILED]
    assert failed, "failure was not recorded anywhere"
    assert "132001" in (failed[0].last_error or "") or "Template" in (failed[0].last_error or "")


def test_network_timeout_does_not_corrupt_the_order_status(client, db, wa_secret, staffed, monkeypatch):
    import httpx
    from app.services import whatsapp_sender

    def boom(payload):
        raise httpx.ReadTimeout("Meta timed out")

    monkeypatch.setattr(whatsapp_sender, "_send", boom)

    order = make_order(db, staffed["customer"], OrderStatus.PACKAGED, staffed["rider"])
    res = client.post(f"/orders/{order.id}/rider-pickup", headers=auth(staffed["rider"]))

    assert res.status_code == 200
    db.refresh(order)
    assert order.status == OrderStatus.OUT_FOR_DELIVERY


def test_failed_notifications_can_be_retried(client, db, wa_secret, staffed, monkeypatch):
    from app.services import whatsapp_sender

    monkeypatch.setattr(whatsapp_sender, "_send", lambda p: {"error": {"message": "transient"}})
    order = make_order(db, staffed["customer"], OrderStatus.PACKAGED, staffed["rider"])
    client.post(f"/orders/{order.id}/rider-pickup", headers=auth(staffed["rider"]))
    assert any(m.status == WhatsAppMessageStatus.FAILED for m in templates_sent(db, order.id))

    # Meta recovers.
    monkeypatch.setattr(whatsapp_sender, "_send",
                        lambda p: {"messages": [{"id": "wamid.RETRY"}]})
    result = wa_outbox.retry_pending(db)

    assert result["sent"] >= 1
    assert "order_out_for_delivery" in keys_sent(db, order.id)


def test_retry_gives_up_after_max_attempts(client, db, wa_secret, staffed, monkeypatch):
    from app.services import whatsapp_sender

    monkeypatch.setattr(whatsapp_sender, "_send", lambda p: {"error": {"message": "permanent"}})
    order = make_order(db, staffed["customer"], OrderStatus.PACKAGED, staffed["rider"])
    client.post(f"/orders/{order.id}/rider-pickup", headers=auth(staffed["rider"]))

    for _ in range(6):
        wa_outbox.retry_pending(db)

    rows = [m for m in templates_sent(db, order.id) if m.template_key == "order_out_for_delivery"]
    assert rows and rows[0].attempts <= wa_outbox.MAX_ATTEMPTS, "retried past the cap"


def test_missing_template_configuration_fails_cleanly(db):
    with pytest.raises(KeyError) as exc:
        wa_templates.get("no_such_template")
    assert "Known keys" in str(exc.value)


def test_invalid_phone_number_is_recorded_not_raised(client, db, wa_secret, staffed):
    staffed["customer"].phone = ""
    db.commit()

    order = make_order(db, staffed["customer"], OrderStatus.PACKAGED, staffed["rider"])
    res = client.post(f"/orders/{order.id}/rider-pickup", headers=auth(staffed["rider"]))
    assert res.status_code == 200

    row = next(m for m in templates_sent(db, order.id)
               if m.template_key == "order_out_for_delivery")
    assert row.status == WhatsAppMessageStatus.SKIPPED
    assert "phone" in (row.last_error or "")


# ─── TEMPLATE REGISTRY ───────────────────────────────

def test_every_template_key_resolves_to_a_meta_name():
    for key, tpl in wa_templates.TEMPLATES.items():
        assert tpl.meta_name, f"{key} has no Meta name"
        assert tpl.language, f"{key} has no language"
        assert tpl.recipient and tpl.trigger


def test_template_names_are_overridable_without_a_code_change(monkeypatch):
    monkeypatch.setattr(settings, "WHATSAPP_TEMPLATE_NAMES",
                        '{"order_delivered": {"name": "coc_delivered_v3", "language": "en_US"}}')
    wa_templates._reset_cache_for_tests()

    tpl = wa_templates.get("order_delivered")
    assert tpl.meta_name == "coc_delivered_v3"
    assert tpl.language == "en_US"
    # Untouched keys keep their defaults.
    assert wa_templates.get("order_confirmation").meta_name == "order_confirmation"


def test_malformed_template_override_falls_back_to_defaults(monkeypatch):
    monkeypatch.setattr(settings, "WHATSAPP_TEMPLATE_NAMES", "{not valid json")
    wa_templates._reset_cache_for_tests()
    assert wa_templates.get("order_delivered").meta_name == "order_delivered"


def test_handover_table_lists_every_template():
    rows = wa_templates.describe_all()
    assert len(rows) == len(wa_templates.TEMPLATES)
    for row in rows:
        assert row["body_placeholders"] == len(row["variables"])


# ─── THE MOMENTS THAT WENT UNSAID ────────────────────
# Both found by walking a real order against what actually left the building:
# the customer heard nothing from "confirmed" until "ready", and a picture a
# customer attached to their own order told nobody it had arrived.


def test_the_customer_is_told_when_the_cake_is_started(client, db, wa_secret, staffed):
    """
    Confirmation to ready can be more than a day on a cake ordered ahead, and
    the shop said nothing in between.
    """
    order = make_order(db, staffed["customer"], OrderStatus.ASSIGNED,
                       baker=staffed["baker"])
    res = client.patch(f"/orders/{order.id}/status",
                       json={"status": "IN_PRODUCTION"},
                       headers=auth(staffed["admin"]))
    assert res.status_code == 200, res.text

    assert "order_in_production" in keys_sent(db, order.id)


def test_a_rework_does_not_tell_the_customer_it_is_being_made(client, db, wa_secret, staffed):
    """
    A rework reaches the same status by a different road: the cake failed its
    check and is being done again. "Being made now" a second time reads as
    either a mistake or a confession.
    """
    order = make_order(db, staffed["customer"], OrderStatus.AWAITING_APPROVAL,
                       baker=staffed["baker"])
    res = client.patch(f"/orders/{order.id}/status",
                       json={"status": "IN_PRODUCTION", "reason": "piping is wrong"},
                       headers=auth(staffed["admin"]))
    assert res.status_code == 200, res.text

    sent = keys_sent(db, order.id)
    assert "order_rework" in sent
    assert "order_in_production" not in sent


def test_a_picture_from_the_customer_tells_the_shop(client, db, wa_secret, staffed):
    """
    Customers can attach pictures to their own order now. Nothing announced
    it, so the picture was seen only if somebody opened that order — which for
    a shop that works off WhatsApp can be after the cake is made.
    """
    import io

    png = bytes.fromhex(
        "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c4"
        "890000000a49444154789c6360000002000100ffff03000006000557bfabd400"
        "00000049454e44ae426082"
    )
    order = make_order(db, staffed["customer"], OrderStatus.RECEIVED)

    res = client.post(f"/orders/{order.id}/attachments/photo",
                      files={"file": ("ref.png", io.BytesIO(png), "image/png")},
                      headers=auth(staffed["customer"]))
    assert res.status_code == 201, res.text

    assert "admin_customer_sent_picture" in keys_sent(db, order.id)


def test_a_picture_from_the_office_tells_nobody(client, db, wa_secret, staffed):
    """The shop does not need telling about its own upload."""
    import io

    png = bytes.fromhex(
        "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c4"
        "890000000a49444154789c6360000002000100ffff03000006000557bfabd400"
        "00000049454e44ae426082"
    )
    order = make_order(db, staffed["customer"], OrderStatus.RECEIVED)

    client.post(f"/orders/{order.id}/attachments/photo",
                files={"file": ("ref.png", io.BytesIO(png), "image/png")},
                headers=auth(staffed["admin"]))

    assert "admin_customer_sent_picture" not in keys_sent(db, order.id)


# ─── SAYING WHICH KIND OF ORDER IT IS ────────────────
# Every order the shop has taken has been a collection, and the three
# templates that cover both ways of getting a cake labelled their timestamp
# "Delivery:". The customer's confirmation was telling people their cake
# would be delivered to them.


def _payload(db, order_id, key):
    row = [m for m in templates_sent(db, order_id) if m.template_key == key]
    assert row, f"{key} was never sent for order {order_id}"
    return row[0].payload


def test_a_collection_is_not_called_a_delivery(client, db, wa_secret, staffed):
    order = make_order(db, staffed["customer"], OrderStatus.RECEIVED,
                       fulfilment="PICKUP")
    client.patch(f"/orders/{order.id}/status", json={"status": "CONFIRMED"},
                 headers=auth(staffed["admin"]))

    for key in ("order_confirmation", "admin_new_order"):
        when = _payload(db, order.id, key)[4]
        assert when.startswith("Collection"), f"{key} said {when!r}"
        assert "Delivery" not in when


def test_a_delivery_still_says_delivery(client, db, wa_secret, staffed):
    """The fix is not "never say delivery" — it is "say which one"."""
    order = make_order(db, staffed["customer"], OrderStatus.RECEIVED,
                       fulfilment="DELIVERY")
    client.patch(f"/orders/{order.id}/status", json={"status": "CONFIRMED"},
                 headers=auth(staffed["admin"]))

    assert _payload(db, order.id, "order_confirmation")[4].startswith("Delivery")


def test_the_baker_is_told_which_kind_too(client, db, wa_secret, staffed):
    """
    A cake collected at 8:30 and one driven across Lucknow for 8:30 are
    different deadlines in the kitchen.
    """
    order = make_order(db, staffed["customer"], OrderStatus.CONFIRMED,
                       fulfilment="PICKUP")
    client.post(f"/admin/orders/{order.id}/assign-baker",
                headers=auth(staffed["admin"]),
                json={"staff_id": staffed["baker"].id})

    assert _payload(db, order.id, "baker_new_order")[3].startswith("Collection")


def test_the_time_itself_is_unchanged(client, db, wa_secret, staffed):
    """Still IST, still the slot the customer booked."""
    order = make_order(db, staffed["customer"], OrderStatus.RECEIVED,
                       fulfilment="PICKUP")
    client.patch(f"/orders/{order.id}/status", json={"status": "CONFIRMED"},
                 headers=auth(staffed["admin"]))

    from app.services.wa_notifications import scheduled_for
    db.refresh(order)
    assert _payload(db, order.id, "order_confirmation")[4].endswith(scheduled_for(order))


def test_the_pickup_templates_keep_the_bare_time(client, db, wa_secret, staffed):
    """
    "Ready to collect" has already said which kind it is in its first line.
    Repeating it in the slot would read as a stutter.
    """
    order = make_order(db, staffed["customer"], OrderStatus.PACKAGED,
                       fulfilment="PICKUP")
    client.patch(f"/orders/{order.id}/status", json={"status": "READY_FOR_PICKUP"},
                 headers=auth(staffed["admin"]))

    slot = _payload(db, order.id, "order_ready_for_pickup")[3]
    assert "Collection" not in slot and "Delivery" not in slot


# ─── WHAT THE BAKER IS TOLD TO WRITE ─────────────────
# Slot 3 of baker_new_order is labelled "Cake message" in the Meta console and
# was handed order.notes — the checkout box about the order as a whole. So the
# words to pipe on in icing never reached the kitchen, and a note about
# keeping it chilled arrived labelled as those words.


def test_the_baker_is_told_what_to_write_on_the_cake(client, db, wa_secret, staffed):
    from app.models.order_item import OrderItem
    from app.models.product import Product

    product = Product(name="Chocolate Truffle", category="chocolate-celebration",
                      base_price=2000.0, is_available=True)
    db.add(product)
    db.commit()

    order = make_order(db, staffed["customer"], OrderStatus.CONFIRMED)
    db.add(OrderItem(order_id=order.id, product_id=product.id, quantity=1,
                     price=2000.0,
                     customization={"size": "1kg", "message": "Happy Birthday Aarav"}))
    order.notes = ""
    db.commit()

    client.post(f"/admin/orders/{order.id}/assign-baker",
                headers=auth(staffed["admin"]),
                json={"staff_id": staffed["baker"].id})

    said = _payload(db, order.id, "baker_new_order")[2]
    assert "Happy Birthday Aarav" in said, said


def test_a_checkout_note_is_not_passed_off_as_the_icing(client, db, wa_secret, staffed):
    """
    It keeps its own word in front of it, so it reads as a note whatever the
    template calls that line.
    """
    order = make_order(db, staffed["customer"], OrderStatus.CONFIRMED)
    order.notes = "Please keep it chilled"
    db.commit()

    client.post(f"/admin/orders/{order.id}/assign-baker",
                headers=auth(staffed["admin"]),
                json={"staff_id": staffed["baker"].id})

    said = _payload(db, order.id, "baker_new_order")[2]
    assert said.startswith("Note:"), said
    assert "chilled" in said


def test_nothing_to_say_still_says_none(client, db, wa_secret, staffed):
    """The slot cannot go empty — Meta refuses the whole message for that."""
    order = make_order(db, staffed["customer"], OrderStatus.CONFIRMED)
    order.notes = None
    db.commit()

    client.post(f"/admin/orders/{order.id}/assign-baker",
                headers=auth(staffed["admin"]),
                json={"staff_id": staffed["baker"].id})

    assert _payload(db, order.id, "baker_new_order")[2] == "None"


def test_two_cakes_with_two_messages_say_which_is_which(client, db, wa_secret, staffed):
    from app.models.order_item import OrderItem
    from app.models.product import Product

    a = Product(name="Chocolate Truffle", category="c", base_price=2000.0, is_available=True)
    b = Product(name="Vanilla Sponge", category="v", base_price=1800.0, is_available=True)
    db.add_all([a, b])
    db.commit()

    order = make_order(db, staffed["customer"], OrderStatus.CONFIRMED)
    db.add_all([
        OrderItem(order_id=order.id, product_id=a.id, quantity=1, price=2000.0,
                  customization={"message": "For Aarav"}),
        OrderItem(order_id=order.id, product_id=b.id, quantity=1, price=1800.0,
                  customization={"message": "For Meera"}),
    ])
    order.notes = ""
    db.commit()

    client.post(f"/admin/orders/{order.id}/assign-baker",
                headers=auth(staffed["admin"]),
                json={"staff_id": staffed["baker"].id})

    said = _payload(db, order.id, "baker_new_order")[2]
    assert "Chocolate Truffle" in said and "For Aarav" in said
    assert "Vanilla Sponge" in said and "For Meera" in said


# ─── DELIVERY_FAILED → customer + admin ─────────────────────────
# The customer template sat APPROVED at Meta for months with zero sends,
# because dispatch had no DELIVERY_FAILED branch: a rider marking a failed
# attempt told nobody, and the customer learned of it only by asking.


def test_delivery_failed_tells_customer_and_admin(client, db, wa_secret, staffed):
    order = make_order(db, staffed["customer"], OrderStatus.OUT_FOR_DELIVERY,
                       staffed["rider"])

    r = client.post(f"/orders/{order.id}/delivery-failed",
                    json={"reason": "Nobody was at the address"},
                    headers=auth(staffed["rider"]))
    assert r.status_code == 200

    keys = keys_sent(db, order.id)
    assert "order_delivery_failed" in keys
    assert "order_delivery_failed_admin" in keys


def test_the_riders_reason_reaches_both_messages(client, db, wa_secret, staffed):
    """The reason is the whole message; losing it sends "we failed" with no why."""
    order = make_order(db, staffed["customer"], OrderStatus.OUT_FOR_DELIVERY,
                       staffed["rider"])

    client.post(f"/orders/{order.id}/delivery-failed",
                json={"reason": "Nobody answered the door at Vivek Khand"},
                headers=auth(staffed["rider"]))

    rows = (db.query(WhatsAppMessage)
              .filter(WhatsAppMessage.order_id == order.id,
                      WhatsAppMessage.template_key.in_(
                          ["order_delivery_failed", "order_delivery_failed_admin"]))
              .all())
    assert len(rows) == 2
    for row in rows:
        assert "Nobody answered the door at Vivek Khand" in list(row.payload)


def test_a_muted_order_still_tells_the_admin_about_the_failure(
        client, db, wa_secret, staffed):
    """
    Muting is for the customer's phone, not the shop's. A failed delivery on a
    muted order is still a cake coming back to the kitchen.
    """
    order = make_order(db, staffed["customer"], OrderStatus.OUT_FOR_DELIVERY,
                       staffed["rider"])
    order.messages_muted = True
    db.commit()

    client.post(f"/orders/{order.id}/delivery-failed",
                json={"reason": "Address does not exist"},
                headers=auth(staffed["rider"]))

    customer_row = (db.query(WhatsAppMessage)
                      .filter_by(order_id=order.id,
                                 template_key="order_delivery_failed").one())
    assert customer_row.status == WhatsAppMessageStatus.SKIPPED
    assert "muted" in (customer_row.last_error or "")
    assert "order_delivery_failed_admin" in keys_sent(db, order.id)


def test_a_blank_reason_is_refused_at_the_transition(client, db, wa_secret, staffed):
    order = make_order(db, staffed["customer"], OrderStatus.OUT_FOR_DELIVERY,
                       staffed["rider"])

    r = client.post(f"/orders/{order.id}/delivery-failed",
                    json={"reason": "   "}, headers=auth(staffed["rider"]))

    assert r.status_code == 422
    assert keys_sent(db, order.id) == set() or "order_delivery_failed" not in keys_sent(db, order.id)
