"""
WhatsApp Notification Dispatcher
==================================
Called after every order status change. This is the SINGLE owner of outbound
business-initiated WhatsApp messages — the event worker deliberately no longer
sends any (two pipelines used to double-message customers).

Every recipient is checked against their recorded opt-in first; see
app/services/wa_consent.py. Every send goes through the outbox
(app/services/wa_outbox.py) so a Meta failure leaves a retryable record rather
than a log line nobody reads.

Template names are not written here — they resolve through
app/services/wa_templates.py so the Meta-side names stay configurable.
"""

import logging

from sqlalchemy.orm import Session

from app.config import get_settings
from app.models.order import Order, OrderStatus
from app.models.user import User, UserRole
from app.services import wa_outbox
from app.services.order_service import _enrich_order
from app.services.wa_consent import may_message
from app.services.store_hours import to_ist

settings = get_settings()
logger = logging.getLogger(__name__)


def _consenting_admins(db: Session) -> list[User]:
    """Admins we're allowed to message."""
    return [
        a for a in db.query(User).filter(User.role == UserRole.ADMIN).all()
        if may_message(a)
    ]


def customer_status_phrase(order: Order) -> str:
    """
    What to tell a customer their order is doing, in their words.

    Two things this fixes, both of which the customer read on WhatsApp.

    ASSIGNED said "Assigned to baker". There is no baker — the shop makes
    these itself — so it was telling the customer about a person who does not
    exist. "With our kitchen" is true either way, which is the point: the
    customer does not care who is holding it, only that somebody is.

    And the map covered eight statuses out of thirteen. The five missing ones
    included every collection state, so a customer who asked where their
    pickup order was got the raw enum back: "Status: READY_FOR_PICKUP".
    PACKAGED said "Ready for delivery" to someone who was coming to fetch it.
    """
    status = order.status.value if hasattr(order.status, "value") else str(order.status)
    pickup = bool(getattr(order, "is_pickup", False))
    return {
        "RECEIVED": "Received — being confirmed",
        "CONFIRMED": "Confirmed",
        "ASSIGNED": "With our kitchen",
        "IN_PRODUCTION": "Being made",
        "QC": "Being checked",
        "AWAITING_APPROVAL": "Being checked",
        "PACKAGED": "Packed and ready to collect" if pickup else "Packed, about to go out",
        "READY_FOR_PICKUP": "Ready to collect",
        "COLLECTED": "Collected — thank you!",
        "NOT_COLLECTED": "Waiting for you at the shop",
        "OUT_FOR_DELIVERY": "On its way to you",
        "DELIVERED": "Delivered",
        "DELIVERY_FAILED": "We could not deliver it — we will be in touch",
        "CANCELLED": "Cancelled",
    }.get(status, status.replace("_", " ").capitalize())


def items_summary(order: Order) -> str:
    """
    Build a human-readable items string.

    Assembled from the parts that are actually present. Size used to default to
    "1kg", which printed a weight onto a fixed-price item - a brownie, a pack of
    six buns - that is not sold by weight, so the baker and the customer both
    read a size nobody chose. A blank flavour left a double space for the same
    reason.
    """
    parts = []
    for item in (order.items or []):
        c = item.customization or {}
        name = item.product.name if item.product else "Cake"
        bits = [b for b in (c.get("size"), c.get("flavor"), name) if b]
        parts.append(f"{' '.join(bits)} x{item.quantity}")
    return ", ".join(parts) or "Cake"


# The old name, kept because it is what the tests and the rest of this module
# call. The public one exists so the WhatsApp bot can use the same assembly
# rather than its own, which read size and flavour only and printed a bare
# space for anything the customer did not choose a flavour for.
_items_str = items_summary


def cake_messages(order: Order) -> str:
    """
    What has to be written on the cakes, and anything else the kitchen was
    told — which is what the baker's template asks for and never got.

    Slot 3 of baker_new_order is labelled "Cake message" in the console and
    was handed `order.notes`: the box the customer fills in at checkout about
    the order as a whole. So a cake with "Happy Birthday Aarav" to pipe on it
    reached the kitchen as "Cake message: None", while a note about keeping it
    chilled arrived labelled as the words to write in icing. Both halves
    wrong, in the one field where being wrong gets baked into the cake.

    The message comes first because it is the part that goes on with a piping
    bag. The note keeps its own word in front of it, so it reads as a note
    whatever the template calls this line.
    """
    items = order.items or []
    said = []
    for item in items:
        message = ((item.customization or {}).get("message") or "").strip()
        if not message:
            continue
        if len(items) > 1:
            name = item.product.name if item.product else "Cake"
            said.append(f'{name}: "{message}"')
        else:
            said.append(f'"{message}"')
    note = (order.notes or "").strip()
    if note:
        said.append(f"Note: {note}")
    return " | ".join(said) or "None"


def scheduled_for(order: Order) -> str:
    """
    Delivery time, rendered in IST.

    delivery_time is a timezone-aware column and Postgres hands it back in UTC,
    so formatting it directly printed the wrong clock time: a 4:00 PM IST slot
    came out as "10:30 AM" (16:00 minus the 5:30 offset) in the message the
    customer actually reads.
    """
    if not order.delivery_time:
        return "ASAP"
    return to_ist(order.delivery_time).strftime("%d %b, %I:%M %p")


_delivery_str = scheduled_for


def when_str(order: Order) -> str:
    """
    When the order is due, and which kind of due it is.

    The three messages that cover both ways of getting a cake — the customer's
    confirmation, the shop's copy of it, and the baker's — were handed a bare
    timestamp, and their Meta templates label it "Delivery:". Every order this
    shop has taken has been a collection, so every one of those messages has
    told somebody their cake would be delivered. The customer's copy is the
    one that matters: they were being told the wrong thing about the thing
    they had just paid for.

    The word belongs with the time, not in the template, because only the
    order knows which it is. Templates that are already about one or the other
    — ready to collect, out for delivery — keep the bare time: they have said
    which it is in their own first line.
    """
    kind = "Collection" if order.is_pickup else "Delivery"
    return f"{kind} — {scheduled_for(order)}"


def _maps_link(address: str) -> str:
    """Google Maps link. URL-encoded — a raw space swap breaks on & and #."""
    if not address or address == "Self Pickup":
        return ""
    from urllib.parse import quote_plus
    return f"https://www.google.com/maps/search/?api=1&query={quote_plus(address)}"


def _tracking_link(order: Order) -> str:
    base = settings.WHATSAPP_TRACKING_BASE_URL or ""
    return f"{base}?id={order.id}" if base else ""


def _money(value) -> str:
    """
    Template amounts as rupees-and-paise.

    These used to be int()-truncated, so a customer whose order came to 1499.50
    was quoted 1499 in the very message that confirms what they will pay.
    """
    try:
        return f"{float(value or 0):.2f}"
    except (TypeError, ValueError):
        return "0.00"


def _send(db, order, template_key, recipient, params, event_type, role, allowed,
          skip_reason: str | None = None, header_image: str | None = None):
    """
    One notification: skipped-with-reason, or attempted and recorded.

    `skip_reason` is for when the caller knows something this function cannot:
    that there is nobody in the role at all. "No phone number on record" reads
    like a broken staff account, and a shop with no baker would have collected
    one of those against every order it made itself.
    """
    # Order matters: `allowed` already folds in "has a phone number", so
    # checking it first would report a missing number as a consent problem and
    # send whoever reads the outbox looking in the wrong place.
    reason = skip_reason
    if reason:
        pass
    elif not settings.WHATSAPP_ENABLED:
        reason = "WHATSAPP_ENABLED is false"
    # Checked before the phone number and the opt-in, because a muted order is
    # a decision somebody made rather than a problem to go and fix. Reporting
    # it as "no phone number on record" would send whoever reads the outbox
    # looking for a broken customer record that is perfectly fine.
    #
    # Customer messages only. The kitchen, the riders and the shop's own
    # admins still hear about a muted order, because silencing the customer
    # must not also silence the people who have to make their cake.
    elif role == "customer" and order is not None and getattr(order, "messages_muted", False):
        reason = "messages muted for this order"
    elif not recipient:
        reason = "no phone number on record"
    elif not allowed:
        reason = "no opt-in on record"

    wa_outbox.queue_and_send(
        db,
        template_key=template_key,
        recipient=recipient or "",
        params=params,
        order_id=order.id if order else None,
        recipient_role=role,
        event_type=event_type,
        skip_reason=reason,
        header_image=header_image,
    )


def notify_baker_assigned(db: Session, order: Order) -> None:
    """
    Tell a baker an order is theirs.

    Split out so a mid-flight reassignment can notify the new baker without a
    status change (see assignment_engine.apply_baker_assignment_status).
    """
    _enrich_order(order)
    baker = order.baker
    _send(
        db, order, "baker_new_order",
        baker.phone if baker else "",
        # Slot 3 is labelled "Cake message" in the console; see cake_messages
        # for what it used to be handed. Slot 4 says which kind it is too: a
        # cake being collected at 8:30 and one being driven across Lucknow for
        # 8:30 are different deadlines.
        [str(order.id), _items_str(order), cake_messages(order), when_str(order)],
        OrderStatus.ASSIGNED.value, "baker",
        may_message(baker) and bool(baker and baker.phone),
        # Nothing has gone wrong when there is nobody to tell: the shop is
        # making this one itself, which is its normal way of working until it
        # hires. Said plainly so the outbox is not a column of red.
        skip_reason=None if order.assigned_baker_id
        else "no baker on this order — the shop is making it in-house",
    )


def notify_customer_picture(db: Session, order: Order, count: int) -> None:
    """
    Tell the shop a customer has sent a picture of the cake they want.

    Customers can attach pictures to their own order now. Before that they
    could not, and their reference reached the kitchen as a filename written
    into the text piped onto the cake, or not at all.

    What it did not come with was anybody being told. The picture lands in the
    order's brief and is seen only if somebody opens that order — which, for a
    shop that reads WhatsApp rather than a dashboard, means often not until
    after the cake is made.

    Admin only. The customer knows what they sent.
    """
    _enrich_order(order)
    for admin in _consenting_admins(db):
        _send(
            db, order, "admin_customer_sent_picture", admin.phone,
            [str(order.id), order.customer_name or "Customer", str(count)],
            "customer_picture", "admin", True,
        )


def notify_admin_proof_ready(db: Session, order: Order) -> None:
    """
    Tell the shop a finished cake is waiting to be looked at.

    Sent when the photo is uploaded rather than when the order reaches
    AWAITING_APPROVAL, because the photo is the thing being checked and it is
    now what gates the approval. The two usually happen seconds apart; when
    they do not, this is the one that matters.
    """
    _enrich_order(order)
    # The photograph itself, as the message's image header. It used to be the
    # URL printed in the body, which meant tapping a link and waiting for a
    # browser to show a cake that could have been in the chat. Converted on
    # the way out because the camera may have produced something larger than
    # Meta will carry; see wa_media.
    from app.services.wa_media import jpeg_for_whatsapp

    # Not converted when nothing will be sent: preparing a picture reads a file
    # and may fetch one, and there is no sense paying for that to then skip the
    # message. It also keeps the test suite off the network.
    enabled = bool(settings.WHATSAPP_ENABLED)
    photo = jpeg_for_whatsapp(order.proof_image) if enabled else None

    # Degrade to the link, never to silence. An unreadable file or a camera
    # format Pillow does not know must not cost the message: "a cake is waiting
    # to be approved" is the point of it, and the picture is how that is best
    # delivered rather than the reason to deliver it.
    base = (settings.BACKEND_BASE_URL or "").rstrip("/")
    link = f"{base}{order.proof_image}" if (order.proof_image and base) else ""

    for admin in _consenting_admins(db):
        if photo:
            _send(
                db, order, "admin_proof_ready", admin.phone,
                [str(order.id), _items_str(order)],
                "BAKE_PROOF_UPLOADED", "admin", bool(admin.phone),
                header_image=photo,
            )
        else:
            _send(
                db, order, "admin_proof_ready_link", admin.phone,
                [str(order.id), _items_str(order), link],
                "BAKE_PROOF_UPLOADED", "admin", bool(admin.phone),
            )


# At most this many cakes on one order get their pictures sent. Sixteen of the
# seventeen orders placed so far have a single cake on them and the other has
# three, so this is a guard against a future trolley-load rather than a limit
# anybody is expected to meet.
PHOTO_PRODUCT_LIMIT = 2


def notify_admins_order_photos(db: Session, order: Order) -> None:
    """
    Send the shop the pictures of the cakes on a new order.

    Shriya asked for the order to arrive with the outside and the inside
    photograph, so whoever bakes it can see what they are making rather than
    reading a product name and remembering. Both pictures already existed -
    the decorated cake, and the cake cut open with a slice lifted out, shot
    for the October set - but only the website had ever been able to find
    them: the mapping is a table in the frontend and products.image_url is
    empty for all 64 products. app/services/product_photos.py is that table,
    copied here, which is what lets this function exist at all.

    One picture per message, because a WhatsApp template header holds one.
    A cake with no photograph on file is skipped silently: 27 of the 64
    products have none, and an order for one of those is not a fault.
    """
    from app.services.product_photos import for_product
    from app.services.wa_media import jpeg_for_whatsapp

    admins = _consenting_admins(db)
    if not admins or not settings.WHATSAPP_ENABLED:
        return

    seen: set[str] = set()
    for item in (order.items or []):
        name = (item.product.name if item.product else "") or ""
        if not name or name in seen:
            continue
        seen.add(name)
        if len(seen) > PHOTO_PRODUCT_LIMIT:
            break

        outside, inside = for_product(name)
        for view, source in (("outside", outside), ("inside - cut open", inside)):
            picture = jpeg_for_whatsapp(source)
            if not picture:
                continue
            for admin in admins:
                _send(
                    db, order, "admin_order_photo", admin.phone,
                    [str(order.id), name, view],
                    "ORDER_PHOTO", "admin", bool(admin.phone),
                    header_image=picture,
                )


def notify_rider_assigned(db: Session, order: Order) -> None:
    """
    Tell a rider a delivery is theirs.

    Also split out: a rider assigned to an already-PACKAGED order used to be
    told nothing, because the only trigger was the PACKAGED transition itself.
    """
    _enrich_order(order)
    rider = order.rider
    address = order.delivery_address or "Self Pickup"
    _send(
        db, order, "rider_new_delivery",
        rider.phone if rider else "",
        [
            str(order.id), order.customer_name or "Customer",
            order.user.phone if order.user else "",
            address, _maps_link(address), _money(order.total_price),
        ],
        OrderStatus.PACKAGED.value, "rider",
        may_message(rider) and bool(rider and rider.phone),
    )


def dispatch_notifications(db: Session, order: Order, new_status: str,
                           rework: bool = False, previous: str | None = None,
                           reason: str | None = None):
    """
    Send WhatsApp notifications for a status change.

    `rework` distinguishes the two ways an order reaches IN_PRODUCTION: a baker
    starting work, and an admin rejecting it at quality check. Both used to send
    the rework template, so a baker was told to redo a cake the instant they
    started it.

    `previous` is the status it came from, and is what that distinction is
    really made of. The flag has to be remembered by every caller — the reject
    route sets it, the WhatsApp staff reply sets it, and the plain status
    endpoint takes it from the request body, where it defaults to false. One
    caller forgetting used to be harmless; now it would tell a customer their
    cake is being made at the moment it was sent back to be remade. A cake
    arriving here from AWAITING_APPROVAL is a redo whatever anybody passed.

    `reason` is why, for the one transition where that is the whole message. A
    failed delivery cannot be recorded without one, and "we could not deliver
    it" with nothing after it is barely worth sending.
    """
    _enrich_order(order)
    items = _items_str(order)
    # Says "Collection — …" or "Delivery — …". The template around it must not
    # name one of the two; see when_str.
    delivery = when_str(order)

    customer = order.user
    baker = order.baker
    rider = order.rider
    customer_ok = may_message(customer) and bool(customer and customer.phone)
    baker_ok = may_message(baker) and bool(baker and baker.phone)
    rider_ok = may_message(rider) and bool(rider and rider.phone)
    customer_phone = customer.phone if customer else ""

    try:
        # ─── CONFIRMED → customer + admin ─────────────
        if new_status == OrderStatus.CONFIRMED.value:
            _send(db, order, "order_confirmation", customer_phone,
                  [order.customer_name or "Customer", str(order.id), items,
                   _money(order.total_price), delivery],
                  new_status, "customer", customer_ok)
            for admin in _consenting_admins(db):
                _send(db, order, "admin_new_order", admin.phone,
                      [str(order.id), f"{order.customer_name or 'Customer'} ({customer_phone})",
                       items, _money(order.total_price), delivery],
                      new_status, "admin", True)
            # ...and then the cake itself, one picture per message.
            notify_admins_order_photos(db, order)

        # ─── ASSIGNED → baker ────────────────────────
        elif new_status == OrderStatus.ASSIGNED.value:
            notify_baker_assigned(db, order)

        # ─── IN_PRODUCTION → customer, and the baker only on rework ───
        elif new_status == OrderStatus.IN_PRODUCTION.value:
            redo = rework or previous == OrderStatus.AWAITING_APPROVAL.value
            if redo:
                _send(db, order, "order_rework",
                      baker.phone if baker else "", [str(order.id)],
                      new_status, "baker", baker_ok,
                      skip_reason=None if order.assigned_baker_id
                      else "no baker on this order — sent back to the shop itself")
            else:
                # The customer heard nothing between "confirmed" and "ready",
                # which on a cake ordered a day or more ahead is a long silence
                # about something they are anxious about. This is the middle.
                #
                # Not on a rework: that is the same cake being made again after
                # it failed its check, and "being made now" a second time reads
                # as either a mistake or a confession.
                _send(db, order, "order_in_production", customer_phone,
                      [order.customer_name or "Customer", str(order.id)],
                      new_status, "customer", customer_ok)
            # A baker starting their own order needs no message; they just acted.

        # ─── AWAITING_APPROVAL → admin (quality check) ─
        elif new_status == OrderStatus.AWAITING_APPROVAL.value:
            for admin in _consenting_admins(db):
                _send(db, order, "admin_approval_needed", admin.phone,
                      [str(order.id), items, _money(order.total_price)],
                      new_status, "admin", True)

        # ─── PACKAGED → rider, if one is already assigned ─
        elif new_status == OrderStatus.PACKAGED.value:
            if order.assigned_rider_id:
                notify_rider_assigned(db, order)

        # ─── OUT_FOR_DELIVERY → customer ─────────────
        # The proposal promised this one and the dispatcher never had a branch
        # for it, so customers were never told their cake had left the bakery.
        elif new_status == OrderStatus.OUT_FOR_DELIVERY.value:
            _send(db, order, "order_out_for_delivery", customer_phone,
                  [order.customer_name or "Customer", str(order.id),
                   order.rider_name or "Your rider", _tracking_link(order)],
                  new_status, "customer", customer_ok)

        # ─── READY_FOR_PICKUP → customer ─────────────
        # The collection equivalent of "out for delivery", and the message that
        # was missing entirely: a customer who chose to collect was told their
        # cake was on its way to them, by a rider, to an address they had never
        # given. This one tells them where to come and until when.
        elif new_status == OrderStatus.READY_FOR_PICKUP.value:
            from app.services.store_hours import pickup_details
            details = pickup_details(db)
            _send(db, order, "order_ready_for_pickup", customer_phone,
                  [order.customer_name or "Customer", str(order.id),
                   details["line"], _delivery_str(order)],
                  new_status, "customer", customer_ok)

        # ─── COLLECTED → customer ────────────────────
        elif new_status == OrderStatus.COLLECTED.value:
            _send(db, order, "order_collected", customer_phone,
                  [order.customer_name or "Customer", str(order.id)],
                  new_status, "customer", customer_ok)

        # ─── NOT_COLLECTED → customer + admin ────────
        # The slot passed and the cake is still here. Nobody was told anything
        # before, because the state did not exist: a pickup that nobody came
        # for simply sat in the kitchen looking like an open delivery.
        elif new_status == OrderStatus.NOT_COLLECTED.value:
            from app.services.store_hours import pickup_details
            details = pickup_details(db)
            _send(db, order, "order_not_collected", customer_phone,
                  [order.customer_name or "Customer", str(order.id), details["line"]],
                  new_status, "customer", customer_ok)
            for admin in _consenting_admins(db):
                _send(db, order, "order_not_collected_admin", admin.phone,
                      [str(order.id), order.customer_name or "Customer",
                       order.user.phone if order.user else ""],
                      new_status, "admin", True)

        # ─── DELIVERED → customer + admin ────────────
        elif new_status == OrderStatus.DELIVERED.value:
            _send(db, order, "order_delivered", customer_phone,
                  [order.customer_name or "Customer", str(order.id)],
                  new_status, "customer", customer_ok)
            for admin in _consenting_admins(db):
                _send(db, order, "order_delivered_admin", admin.phone,
                      [str(order.id), order.customer_name or "Customer"],
                      new_status, "admin", True)

        # ─── DELIVERY_FAILED → customer + admin ────────
        # Nobody was told at all before this branch existed. The rider marks
        # the attempt failed, the order moves, the dashboard counts it — and
        # the customer, sitting at home waiting for a cake, finds out only if
        # they think to ask. The reason is required at the transition, so there
        # is always one to pass on.
        elif new_status == OrderStatus.DELIVERY_FAILED.value:
            why = (reason or "").strip() or "We could not complete the delivery."
            _send(db, order, "order_delivery_failed", customer_phone,
                  [order.customer_name or "Customer", str(order.id), why],
                  new_status, "customer", customer_ok)
            for admin in _consenting_admins(db):
                _send(db, order, "order_delivery_failed_admin", admin.phone,
                      [str(order.id), order.customer_name or "Customer", why],
                      new_status, "admin", True)

        # ─── CANCELLED → customer + assigned staff ───
        elif new_status == OrderStatus.CANCELLED.value:
            _send(db, order, "order_cancelled", customer_phone,
                  [order.customer_name or "Customer", str(order.id)],
                  new_status, "customer", customer_ok)
            if order.assigned_baker_id:
                _send(db, order, "order_cancelled_staff",
                      baker.phone if baker else "", [str(order.id)],
                      new_status, "baker", baker_ok)
            if order.assigned_rider_id:
                _send(db, order, "order_cancelled_staff",
                      rider.phone if rider else "", [str(order.id)],
                      new_status, "rider", rider_ok)

    except Exception as e:
        # The order transition is already committed; notification trouble must
        # never surface to whoever moved the order.
        logger.error(f"[WA DISPATCH] Error for order #{order.id}: {e}")
