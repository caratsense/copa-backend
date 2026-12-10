"""
Order Service — create orders, update statuses, payments, coupons.

Enhanced with:
- Coupon/discount application
- Payment status management
- WebSocket broadcast on status changes
- Customer order history & tracking
"""

from datetime import datetime, timedelta, timezone
from sqlalchemy.orm import Session
from fastapi import HTTPException

from app.core.broadcast import broadcast_sync
from app.core.uploads import staged_reference_file
from app.models.product import Product
from app.models.order import Order, OrderStatus, PaymentStatus, VALID_TRANSITIONS
from app.models.order_attachment import AttachmentKind, OrderAttachment
from app.models.order_item import OrderItem
from app.models.user import User
from app.models.delivery import DeliveryZone
from app.models.coupon import Coupon
from app.models.extra import Extra
from app.models.pricing import AddonRule
from app.schemas import OrderCreate, StatusUpdate, PaymentUpdate
from app.services.pricing_engine import calculate_item_price, lookup_delivery_charge
from app.services.store_hours import rush_charge_for
from app.services import stock_service
from app.services.event_service import emit_event


def _apply_coupon(db: Session, coupon_code: str, subtotal: float) -> tuple[float, str | None]:
    """Validate and apply a coupon. Returns (discount_amount, error_message)."""
    coupon = db.query(Coupon).filter(
        Coupon.code == coupon_code.upper().strip(),
        Coupon.is_active == True,
    ).first()

    if not coupon:
        return 0.0, "Invalid coupon code"

    if coupon.expires_at and coupon.expires_at < datetime.now(timezone.utc):
        return 0.0, "Coupon has expired"

    if coupon.max_uses and coupon.used_count >= coupon.max_uses:
        return 0.0, "Coupon usage limit reached"

    if subtotal < coupon.min_order_value:
        return 0.0, f"Minimum order value is ₹{coupon.min_order_value}"

    discount = coupon.calculate_discount(subtotal)
    coupon.used_count += 1
    return discount, None


def _try_broadcast(order_id: int, event_type: str, data: dict):
    """Best-effort WebSocket broadcast — doesn't fail the request."""
    broadcast_sync({
        "type": event_type,
        "order_id": order_id,
        **data,
    })


def _lock_order(db: Session, order_id: int) -> Order | None:
    """SELECT ... FOR UPDATE where the database supports it."""
    q = db.query(Order).filter(Order.id == order_id)
    try:
        return q.with_for_update().first()
    except Exception:
        return q.first()


# The two states in which nothing has been started yet. Once a baker has been
# assigned the ingredients are out and the cake is somebody's afternoon.
CANCELLABLE_STATUSES = (OrderStatus.RECEIVED, OrderStatus.CONFIRMED)


def why_not_cancellable(order: Order) -> str | None:
    """
    Why this customer may not call this order off, or None if they may.

    The rules live here rather than in the route because WhatsApp now asks the
    same question as the website and has to get the same answer. Written out
    twice they would drift, and the direction they drift in is the dangerous
    one: the bot taking a paid cake off the board, or a cake the kitchen has
    already started.

    The wording is the customer's, not a developer's, because both callers
    show it to them unchanged.
    """
    if order.payment_status == PaymentStatus.PAID:
        return ("This order is already paid for, so cancelling it means a refund. "
                "Please contact the shop and we'll sort it out for you.")
    if order.status not in CANCELLABLE_STATUSES:
        return ("We've already started making this one, so it can't be cancelled "
                "here. Please contact the shop.")
    return None


def is_payable(order: Order) -> bool:
    """
    Whether this order may consume ingredients and a baker's time.

    Cash on delivery has been withdrawn, so every new order must be paid for
    before it consumes ingredients. Orders placed while COD still existed are
    grandfathered - refusing them here would strand in-flight work that the
    bakery has already committed to.
    """
    method = (order.payment_method or "ONLINE").upper()
    if method == "COD":
        return True        # legacy rows only; COD orders can no longer be created
    return order.payment_status == PaymentStatus.PAID


def _attach_design_reference(
    db: Session, order: Order, product: Product, url: str, customer: User | None,
) -> None:
    """
    Claim the picture the customer staged in Build a Cake onto their order.

    This is the second half of a two-step upload, and the step that makes the
    picture actually reach whoever bakes the cake. The first half is POST
    /uploads/design-reference, which happens on the builder page before this
    order exists; `url` is what it returned, carried through the cart. The
    file is already on disk and already validated — there is nothing to move
    here, only a row saying which order it belongs to.

    It lands in the order's brief as a photo, beside the pictures and notes
    staff add, because that is the one list the kitchen already reads. The
    caption names the cake: an order of three cakes with two references is
    otherwise two pictures with nothing saying which is which.

    A reference whose file has gone leaves a note instead of a broken picture,
    and NEVER refuses the order. That direction is deliberate and was learned
    the hard way: the last thing to stand between a customer and a placed
    order on account of a photograph cost a real sale. A note that says to ask
    for the picture is recoverable; a refused order is not.
    """
    author = dict(
        author_id=customer.id if customer else None,
        # Copied rather than joined, like every other attachment: the brief has
        # to keep saying who sent this after the account is gone.
        author_name=customer.name if customer else None,
        author_role=(
            customer.role.value if customer and hasattr(customer.role, "value")
            else (customer.role if customer else None)
        ),
    )
    if staged_reference_file(url):
        db.add(OrderAttachment(
            order_id=order.id, kind=AttachmentKind.PHOTO, file_url=url,
            body=f"Design reference from the customer — {product.name}",
            **author,
        ))
        return
    db.add(OrderAttachment(
        order_id=order.id, kind=AttachmentKind.NOTE,
        body=(
            f"The customer chose a design reference for {product.name}, but the "
            "picture did not reach us. Please ask them to send it on WhatsApp."
        ),
        **author,
    ))


def create_order(db: Session, data: OrderCreate) -> Order:
    """Full order creation with pricing, coupons, store hours scheduling, and events."""

    from app.services.store_hours import schedule_order_delivery

    # ── Resolve delivery zone ──
    delivery_zone_id = None
    if data.delivery_zone:
        zone = db.query(DeliveryZone).filter(
            DeliveryZone.area_name == data.delivery_zone,
            DeliveryZone.is_active == True,
        ).first()
        if zone:
            delivery_zone_id = zone.id

    # ── Schedule delivery based on store hours ──
    # Refused here, not adjusted. schedule_order_delivery quietly moves a time
    # in the past to the next available slot, which is how an order placed at
    # 6 PM for "today, 2 PM" was accepted and confirmed for a time nobody
    # chose. Every cake is baked to order; tomorrow is the earliest.
    from app.services.store_hours import check_delivery_lead_time

    # The pickup-only gate is deliberately NOT here. It lives on the checkout
    # route, and the conversation handles it for WhatsApp.
    #
    # Putting it here looked stronger - one guard covering every caller - and
    # it is worse. The bot builds its orders through this function inside a
    # try/except that clears the customer's state and tells them to order
    # online: raising here would throw away the cake, the size, the flavour,
    # the message, the date and the slot they had just spent five minutes
    # choosing, say nothing about why, and send them to a website that would
    # refuse them too. The bot never reaches this point with a delivery while
    # the switch is off, because it stops offering delivery at all.
    #
    # tests/test_pickup_only.py pins this on purpose. If it starts failing,
    # the gate has slipped back into the service.
    # How much notice this order needs depends on what is in it: a cake from
    # the builder is designed from the customer's picture and takes longer
    # than one off the menu, and after the early-afternoon cutoff it cannot be
    # done today at all. store_hours cannot see the cart, so the answer is
    # worked out here and passed in.
    #
    # One query for the whole cart rather than a lookup per line: the items
    # are each loaded again below anyway, and this has to run before the order
    # row exists.
    has_custom = False
    item_ids = [i.product_id for i in data.items]
    if item_ids:
        has_custom = any(
            p.is_pricing_row
            for p in db.query(Product).filter(Product.id.in_(item_ids)).all()
        )
    check_delivery_lead_time(data.delivery_time, db, custom=has_custom)

    schedule = schedule_order_delivery(db, data.delivery_time)

    # ── Create order shell ──
    #
    # RECEIVED, not CONFIRMED. The order is written before the customer has
    # been anywhere near the payment page, and "CONFIRMED" is a promise to
    # both sides: the customer reads it as "we are making your cake" and the
    # bakery reads it as a sale. Abandoning checkout left a row saying exactly
    # that, with "Payment: Pending" beside it — the account page showed two
    # orders marked CONFIRMED that nobody had paid for and nobody was baking.
    #
    # Nothing downstream moved on those orders (is_payable already gated the
    # baker, the notifications and the ASSIGNED transition), so this is the
    # label catching up with the behaviour. It becomes CONFIRMED the moment
    # the money lands — below for an order that is already payable, and in
    # payments._release_for_production for one that settles later.
    order = Order(
        user_id=data.user_id,
        status=OrderStatus.RECEIVED,
        total_price=0.0,
        subtotal=0.0,
        discount=0.0,
        fulfilment=data.fulfilment,
        delivery_address=data.delivery_address,
        delivery_time=schedule["delivery_time"],
        # A cake being collected has no zone and no delivery to charge for.
        # Forced here rather than trusted from the caller: a PICKUP order that
        # arrived carrying a zone used to be charged for a delivery nobody made.
        delivery_zone_id=None if data.fulfilment == "PICKUP" else delivery_zone_id,
        notes=data.notes,
    )
    db.add(order)
    db.flush()

    # ── Price each item ──
    #
    # The customer is looked up once, and only when a picture is actually
    # waiting to be claimed, because every attachment it creates has to carry
    # the name of whoever sent it.
    customer = None
    if any(i.customization.reference_url for i in data.items):
        customer = db.query(User).filter(User.id == data.user_id).first()

    subtotal = 0.0
    for item_data in data.items:
        product = db.query(Product).filter(Product.id == item_data.product_id).first()
        if not product:
            raise HTTPException(status_code=404, detail=f"Product {item_data.product_id} not found")
        if not product.is_available:
            raise HTTPException(status_code=400, detail=f"Product '{product.name}' is currently unavailable")

        # A built cake needs a picture of what it should look like.
        #
        # Required since Dec 2026: a custom cake made from a written
        # description alone came out wrong too often. The Build a Cake page
        # refuses to add one to the cart without a reference, but the page is
        # not the rule - a stale tab, a replayed cart or anything posting
        # straight at this endpoint would otherwise slip through - so the
        # condition is enforced where the order is actually made.
        #
        # Scoped to pricing rows, which are the builder's sponges and nothing
        # else. Cakes off the menu are photographed already and must keep
        # ordering without one.
        #
        # The test is "did they give us a reference", NOT "is the file still
        # on disk" - and the difference matters enough to spell out, because
        # tightening this into a file check would undo a lesson paid for in a
        # real lost sale. See _attach_design_reference: a reference whose file
        # has gone leaves a note for the kitchen and lets the order through.
        # The customer did their part; refusing them for our missing file
        # punishes the wrong person, and they have no way to fix it. Someone
        # who supplied nothing is still on the page and can.
        if product.is_pricing_row and not item_data.customization.reference_url:
            raise HTTPException(
                status_code=400,
                detail=(
                    "A design reference picture is needed for a custom cake. "
                    "Please add one on the Build a Cake page and try again."
                ),
            )

        # Reserve the cake itself, before anything is priced. A sold-out
        # product used to price and sell perfectly well: is_available is a
        # different switch - it takes a product off the menu - and nothing
        # consulted a count, because products did not have one to consult.
        stock_service.take(
            db, stock_service.KIND_PRODUCT, product, item_data.quantity,
            order_id=order.id,
        )

        breakdown = calculate_item_price(
            db=db,
            product=product,
            customization=item_data.customization,
            quantity=item_data.quantity,
            delivery_zone_name=data.delivery_zone,
        )

        order_item = OrderItem(
            order_id=order.id,
            product_id=item_data.product_id,
            quantity=item_data.quantity,
            customization=item_data.customization.model_dump(),
            price=breakdown.line_total,
            price_breakdown=breakdown.model_dump(),
        )
        db.add(order_item)
        subtotal += breakdown.line_total

        # The picture of what this cake has to look like, if they sent one.
        if item_data.customization.reference_url:
            _attach_design_reference(
                db, order, product, item_data.customization.reference_url, customer,
            )

        # The add-ons the customer ticked. Resolved by name because the order
        # line stores names, not ids, and AddonRule.name is unique.
        #
        # This was `addon.stock = max(0, addon.stock - quantity)` with no check
        # in front of it, so the last topper could be sold twice and the count
        # floored at zero without telling anybody. See stock_service.take.
        for addon_name in item_data.customization.addons:
            addon = db.query(AddonRule).filter(AddonRule.name == addon_name).first()
            if addon is not None:
                stock_service.take(
                    db, stock_service.KIND_ADDON, addon, item_data.quantity,
                    order_id=order.id,
                )

    items_subtotal = round(subtotal, 2)

    # ── Price extras (balloons, candles, gift wrap…) ──
    # Priced from the DB by id; the client never sends amounts.
    extras_total = 0.0
    extras_snapshot: list[dict] = []
    if data.extras:
        rows = db.query(Extra).filter(
            Extra.id.in_(set(data.extras)),
            Extra.is_active == True,
        ).all()
        found = {e.id for e in rows}
        missing = set(data.extras) - found
        if missing:
            raise HTTPException(
                status_code=400,
                detail=f"These extras are unavailable: {sorted(missing)}",
            )
        for e in rows:
            # One of each: data.extras is de-duplicated into a set above, so a
            # balloon bundle counts once however many times it was sent.
            stock_service.take(db, stock_service.KIND_EXTRA, e, 1, order_id=order.id)
            price = float(e.price or 0.0)
            extras_total += price
            extras_snapshot.append({"id": e.id, "name": e.name, "price": price})

    # ── Delivery charge — once per order, not per line ──
    delivery_charge = lookup_delivery_charge(db, data.delivery_zone)

    # ── Rush surcharge — also once per order ──
    # Measured against order.delivery_time, the SCHEDULED time, not the time
    # the form asked for. An order placed at midnight is moved to the next
    # opening by schedule_order_delivery; charging the gap it was typed with
    # would bill a rush fee for a cake the shop itself postponed.
    rush_charge = rush_charge_for(db, order.delivery_time)

    order.extras = extras_snapshot
    order.extras_total = round(extras_total, 2)
    order.delivery_charge = round(delivery_charge, 2)
    order.rush_charge = round(rush_charge, 2)
    order.subtotal = round(
        items_subtotal + extras_total + delivery_charge + rush_charge, 2
    )

    # ── Apply coupon ──
    # Discount is computed against the cake subtotal only — coupons don't
    # discount delivery or party extras.
    discount = 0.0
    if data.coupon_code:
        discount, error = _apply_coupon(db, data.coupon_code, items_subtotal)
        if error:
            raise HTTPException(status_code=400, detail=f"Coupon error: {error}")
        order.coupon_code = data.coupon_code.upper().strip()

    order.discount = round(discount, 2)
    order.total_price = round(order.subtotal - discount, 2)

    # ── Emit event ──
    emit_event(db, order.id, "ORDER_CREATED", {
        "user_id": data.user_id,
        "items_subtotal": items_subtotal,
        "extras_total": order.extras_total,
        "delivery_charge": order.delivery_charge,
        "rush_charge": order.rush_charge,
        "subtotal": order.subtotal,
        "discount": order.discount,
        "total_price": order.total_price,
        "item_count": len(data.items),
        "is_off_hours": schedule.get("is_off_hours", False),
        "is_scheduled": schedule.get("is_scheduled", False),
        "schedule_message": schedule.get("message", ""),
    })

    emit_event(db, order.id, "STATUS_CHANGED", {
        "from": "NEW",
        "to": "CONFIRMED",
    })

    db.commit()
    db.refresh(order)

    # create_order writes CONFIRMED directly rather than transitioning into it,
    # so dispatch_notifications never ran for a new order: no customer
    # confirmation and no admin new-order alert for anything placed on the web.
    #
    # Only for an order that is actually going ahead. An ONLINE order at this
    # point has not been paid — the customer has not even reached PayU yet —
    # and announcing "Order received" to them and to the admin for a checkout
    # that is then abandoned is worse than saying nothing: the customer thinks
    # they have bought a cake and the bakery thinks it has sold one. The
    # confirmation is sent from the payment callback instead, once the money is
    # actually in (see payments._release_for_production).
    #
    # Sent BEFORE auto-assignment on purpose. Assignment now transitions the
    # order to ASSIGNED through the service, which fires its own notification;
    # dispatching afterwards would read the new status and send the baker a
    # second copy.
    if is_payable(order):
        # Payable at creation means a legacy COD row: there is nothing to wait
        # for, so it is confirmed here rather than from the payment callback.
        order.status = OrderStatus.CONFIRMED
        db.commit()
        db.refresh(order)
        try:
            from app.services.wa_notifications import dispatch_notifications
            dispatch_notifications(db, order, OrderStatus.CONFIRMED.value)
        except Exception as e:
            import logging
            logging.getLogger(__name__).error(f"[WA] Confirmation dispatch failed for order {order.id}: {e}")

    # ── Auto-assign baker if store is open AND the order is payable ──
    # Off-hours orders stay in CONFIRMED queue — the scheduler assigns them at
    # opening. Unpaid ONLINE orders also stay put: assignment happens when the
    # payment settles (see payments._release_for_production), so an abandoned
    # checkout is never baked.
    if not schedule.get("is_off_hours", False) and is_payable(order):
        try:
            from app.services.assignment_engine import auto_assign_baker
            order = auto_assign_baker(db, order.id)
        except Exception:
            pass  # no bakers available — stays in CONFIRMED queue

    _try_broadcast(order.id, "ORDER_CREATED", {
        "status": order.status.value,
        "total": order.total_price,
        "is_off_hours": schedule.get("is_off_hours", False),
        "message": schedule.get("message", ""),
    })
    return order


def update_order_status(db: Session, order_id: int, data: StatusUpdate, rework: bool = False) -> Order:
    """
    Update order status with lifecycle validation + auto-assignment + WebSocket broadcast.

    `rework=True` marks an IN_PRODUCTION transition as a quality-check
    rejection rather than a baker starting work. Both reach the same status,
    but only one of them should tell the baker to redo the cake.
    """
    # Lock the row for the duration of the transition. Without this two admins
    # (or a dashboard click racing a WhatsApp reply) both read the same current
    # status, both pass the transition check, and both commit — advancing the
    # order twice and sending duplicate notifications. Postgres honours this;
    # SQLite ignores it harmlessly.
    order = _lock_order(db, order_id)
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")

    try:
        new_status = OrderStatus(data.status)
    except ValueError:
        valid = [s.value for s in OrderStatus]
        raise HTTPException(status_code=400, detail=f"Invalid status. Must be one of: {valid}")

    current = order.status
    # An unpaid ONLINE order must not enter production by any route — admin
    # button, WhatsApp command or auto-assignment.
    if new_status in (OrderStatus.ASSIGNED, OrderStatus.IN_PRODUCTION) and not is_payable(order):
        raise HTTPException(
            status_code=400,
            detail=(
                f"Order #{order.id} is not paid ({order.payment_status.value}). "
                "It cannot enter production until payment is received."
            ),
        )

    allowed = VALID_TRANSITIONS.get(current, [])
    if new_status not in allowed:
        raise HTTPException(
            status_code=400,
            detail=f"Cannot transition from {current.value} to {new_status.value}. "
                   f"Allowed: {[s.value for s in allowed]}"
        )

    # ── The two branches out of PACKAGED do not cross ──
    # VALID_TRANSITIONS allows both because it describes the status graph, not
    # this order. Which one *this* order may take is decided by how it is being
    # fulfilled, and getting it wrong is what sent a self-pickup cake out with
    # a rider and told the customer it was on its way.
    if new_status == OrderStatus.OUT_FOR_DELIVERY and order.is_pickup:
        raise HTTPException(
            status_code=400,
            detail=(f"Order #{order.id} is a self pickup — the customer is collecting it. "
                    "Mark it ready for pickup instead."),
        )
    if new_status == OrderStatus.READY_FOR_PICKUP and not order.is_pickup:
        raise HTTPException(
            status_code=400,
            detail=(f"Order #{order.id} is a delivery to {order.delivery_address or 'the customer'}. "
                    "Send it out with a rider instead."),
        )

    # ── Proof of work ──
    # A cake cannot be offered for approval unseen, cannot be packed until
    # somebody has looked at that photo, and cannot be closed out without a
    # handover shot. Enforced here rather than in the routes because the
    # website, the admin table and the WhatsApp commands all land on this one
    # function, and a rule that only one of them honours is not a rule.
    #
    # Both gates apply only when somebody ELSE made the cake. The photograph
    # exists so the shop can check work it did not watch being done: a baker
    # says a cake is finished, and the picture is what turns that into
    # something Shriya has actually seen. With no baker the shop makes the
    # cake itself, and the person who would take the photograph is the person
    # who would approve it - so it is a picture taken to show yourself, and a
    # step standing between the shop and its own counter.
    made_by_someone_else = order.assigned_baker_id is not None
    if (new_status == OrderStatus.AWAITING_APPROVAL
            and made_by_someone_else and not order.proof_image):
        raise HTTPException(
            status_code=400,
            detail="Upload a photo of the finished cake before sending it for approval.",
        )
    if (new_status == OrderStatus.PACKAGED
            and made_by_someone_else and not order.proof_verified_at):
        raise HTTPException(
            status_code=400,
            detail=("This cake has not been checked yet. It needs to be approved "
                    "from the photo before it can be packed."),
        )
    # Only a delivery. The rider is away from the shop and nobody there sees
    # the handover, so the photo is the only record of it. A collection is
    # handed across the counter by the staff themselves, in front of the
    # customer - there is nothing a photograph adds, and demanding one left
    # every pickup order with no way to be closed at all.
    if new_status == OrderStatus.DELIVERED and not order.handover_image:
        raise HTTPException(
            status_code=400,
            detail="Upload a photo of the delivery before closing this order.",
        )

    # Nothing can go out for delivery without someone carrying it. This lived
    # only in /retry-delivery, so the fleet board enforced it and a plain status
    # PATCH from the admin orders table did not -- and _begin_delivery_tracking
    # falls back to `assigned_rider_id or 0`, so the bypass produced a tracked
    # delivery belonging to a rider 0 who does not exist.
    if new_status == OrderStatus.OUT_FOR_DELIVERY and not order.assigned_rider_id:
        raise HTTPException(
            status_code=400,
            detail="Assign a rider before sending this order out.",
        )

    # A failed delivery is only useful if it says why. The dedicated endpoint
    # requires it, but a plain status PATCH reaches the same transition, so the
    # rule belongs here where every caller passes rather than in one route.
    if new_status == OrderStatus.DELIVERY_FAILED and not (
        getattr(data, "reason", None) or ""
    ).strip():
        raise HTTPException(
            status_code=422,
            detail="Say why the delivery could not be completed.",
        )

    old_status = current.value
    order.status = new_status

    # Give everything back. create_order reserves stock by decrementing it and
    # nothing ever put it back: every cancelled order permanently ate its
    # toppers, and when a count reached 0 the item silently disappeared from
    # the customer builder with no warning to anyone.
    #
    # Products and extras can be counted now too, so this releases all three
    # kinds rather than only add-ons - a cancellation that knows about one of
    # them quietly eats the other two.
    if new_status == OrderStatus.CANCELLED:
        stock_service.release_order(db, order)

    event_payload = {"from": old_status, "to": new_status.value}
    reason = (getattr(data, "reason", None) or "").strip()
    if reason:
        event_payload["reason"] = reason[:300]
    emit_event(db, order.id, "STATUS_CHANGED", event_payload)

    db.commit()
    db.refresh(order)

    # ── Auto-assign baker when CONFIRMED ──
    if new_status == OrderStatus.CONFIRMED and not order.assigned_baker_id:
        try:
            from app.services.assignment_engine import auto_assign_baker
            order = auto_assign_baker(db, order.id)
        except HTTPException:
            pass  # no bakers available — admin can assign manually later

    # ── Auto-assign rider when PACKAGED ──
    # Not for a collection. A rider was being given every packed order, self
    # pickup included, so a cake the customer was walking in for was assigned
    # to Anshul, put on the live delivery map, and announced to the customer as
    # out for delivery. Nobody was taking it anywhere.
    if (new_status == OrderStatus.PACKAGED
            and not order.is_pickup
            and not order.assigned_rider_id):
        try:
            from app.services.assignment_engine import auto_assign_rider
            order = auto_assign_rider(db, order.id)
        except HTTPException:
            pass  # no riders available — admin can assign manually later

    _try_broadcast(order.id, "STATUS_CHANGED", {"from": old_status, "to": new_status.value})

    # ── Delivery tracking lifecycle ──
    # Owned by the backend rather than by whichever client happened to change the
    # status. It previously depended on a `POST /delivery/{id}/start-tracking`
    # call that nothing ever made, which is why ETA was always null: the metadata
    # holding the destination was never written.
    if new_status == OrderStatus.OUT_FOR_DELIVERY:
        _begin_delivery_tracking(db, order)
    elif new_status == OrderStatus.DELIVERED:
        _end_delivery_tracking(order)
    elif new_status == OrderStatus.DELIVERY_FAILED:
        # The rider is no longer carrying it, so it should not sit on the fleet
        # map showing a live position. Sending it out again starts tracking
        # afresh via the OUT_FOR_DELIVERY branch above.
        _end_delivery_tracking(order)
    elif new_status in (OrderStatus.COLLECTED, OrderStatus.NOT_COLLECTED):
        # Nothing was ever tracked for a collection, but say so anyway: a
        # pickup that was wrongly dispatched before this release may still have
        # a live entry, and closing it should clear it.
        _end_delivery_tracking(order)
    elif new_status == OrderStatus.PACKAGED and not order.is_pickup:
        # The order joins the fleet view as "assigned, not collected". It has no
        # position by definition, so there is nothing to stream — the dashboard
        # just needs to know its list is out of date.
        #
        # A collection never joins the fleet at all. It is not going anywhere,
        # and listing it as an undelivered job is what made Live Deliveries
        # show cakes that were sitting on the counter waiting to be picked up.
        from app.core.broadcast import fleet_broadcast_sync
        fleet_broadcast_sync({"type": "fleet_changed", "order_id": order.id})

    # ── WhatsApp notifications ──
    try:
        from app.services.wa_notifications import dispatch_notifications
        # Where it came from, not only where it went: the dispatcher needs it
        # to tell a cake being started from one being sent back to be remade.
        dispatch_notifications(
            db, order, new_status.value, rework=rework,
            previous=current.value if hasattr(current, "value") else str(current),
            reason=reason,
        )
    except Exception as e:
        import logging
        logging.getLogger(__name__).error(f"[WA] Notification dispatch failed: {e}")

    return order


def update_payment_status(db: Session, order_id: int, data: PaymentUpdate) -> Order:
    """Update payment status (admin action)."""
    order = db.query(Order).filter(Order.id == order_id).first()
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")

    try:
        new_payment = PaymentStatus(data.payment_status)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid payment status. Use: PENDING, PAID, REFUNDED")

    old_payment = order.payment_status.value
    order.payment_status = new_payment

    emit_event(db, order.id, "PAYMENT_UPDATED", {
        "from": old_payment,
        "to": new_payment.value,
    })

    db.commit()
    db.refresh(order)
    return order


def get_order(db: Session, order_id: int) -> Order:
    order = db.query(Order).filter(Order.id == order_id).first()
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")
    _enrich_order(order)
    return order


def list_orders(db: Session, skip: int = 0, limit: int = 50) -> list[Order]:
    orders = db.query(Order).order_by(Order.created_at.desc()).offset(skip).limit(limit).all()
    for o in orders:
        _enrich_order(o)
    return orders


def get_user_orders(db: Session, user_id: int, skip: int = 0, limit: int = 20) -> list[Order]:
    """Get order history for a specific customer."""
    orders = (
        db.query(Order)
        .filter(Order.user_id == user_id)
        .order_by(Order.created_at.desc())
        .offset(skip).limit(limit)
        .all()
    )
    for o in orders:
        _enrich_order(o)
    return orders


def _begin_delivery_tracking(db: Session, order: Order):
    """
    Stamp the delivery's origin/destination in Redis and put it on the admin
    fleet stream. Best effort — the status change is already committed, and a
    Redis outage must not roll it back or 500 the caller.
    """
    from app.core.broadcast import delivery_started_sync
    from app.services.delivery_tracking import start_delivery_tracking
    from app.services.fleet_tracking import resolve_order_coordinates

    try:
        pickup_lat, pickup_lng, dropoff_lat, dropoff_lng = resolve_order_coordinates(db, order)
        start_delivery_tracking(
            order_id=order.id,
            rider_id=order.assigned_rider_id or 0,
            pickup_lat=pickup_lat,
            pickup_lng=pickup_lng,
            dropoff_lat=dropoff_lat,
            dropoff_lng=dropoff_lng,
        )
        delivery_started_sync(order.id, {
            "order_id": order.id,
            "rider_id": order.assigned_rider_id,
            "rider_name": order.rider.name if order.rider else None,
            "customer_name": order.user.name if order.user else None,
            "delivery_address": order.delivery_address,
            "order_status": order.status.value,
            # No GPS has arrived yet — the dashboard shows the delivery without
            # a map position rather than inventing one.
            "tracking_state": "awaiting_gps",
            "dropoff_lat": dropoff_lat,
            "dropoff_lng": dropoff_lng,
        })
    except Exception as e:
        import logging
        logging.getLogger(__name__).error(f"[Tracking] start failed for order {order.id}: {e}")


def _restore_addon_stock(db: Session, order: Order) -> None:
    """
    Kept as a name, moved as a behaviour: see stock_service.release_order.

    It used to walk the order's lines and add each add-on's units back. That
    reads what was *asked for* rather than what was actually taken, and the
    two part company the moment a count stops being kept or a product is
    deleted — and it knew nothing about products or extras. The ledger says
    what was taken, so the release reads that instead.
    """
    stock_service.release_order(db, order)


def _end_delivery_tracking(order: Order):
    """
    Clean up Redis and wind down every socket for a completed delivery.

    Lives here rather than in the rider route so the admin's
    `PATCH /orders/{id}/status` path cleans up too — it previously did not, and
    left tracking keys alive for the full 24h TTL.
    """
    from app.core.broadcast import delivery_completed_sync
    from app.services.delivery_tracking import stop_delivery_tracking

    try:
        stop_delivery_tracking(order.id)
        delivery_completed_sync(order.id, {
            "order_id": order.id,
            "rider_id": order.assigned_rider_id,
        })
    except Exception as e:
        import logging
        logging.getLogger(__name__).error(f"[Tracking] stop failed for order {order.id}: {e}")


# How long before the slot the cake has to be finished and off the bench.
#
# The baker's screen used to show the delivery time and nothing else, so an
# 8 PM cake read as an 8 PM deadline — the hour it takes to box a cake, load
# it and drive it across Lucknow came out of the baker's own time, which is
# how cakes went out late while every screen said they were on schedule.
#
# A flat hour rather than the delivery zone's own estimated_time, which runs
# 25 to 75 minutes. Those numbers are driving time only; the gap also covers
# checking, boxing and handing over, and a baker working to a deadline that
# shifts by half an hour depending on the customer's postcode is a deadline
# nobody internalises. Overridable per shop via the kitchen_lead_minutes
# setting.
DEFAULT_KITCHEN_LEAD_MINUTES = 60
MAX_KITCHEN_LEAD_MINUTES = 12 * 60


def kitchen_lead_minutes(db: Session) -> int:
    """The shop's lead time, or the default if it has not set one."""
    from app.models.site_settings import SiteSettings

    row = db.query(SiteSettings).filter(
        SiteSettings.key == "kitchen_lead_minutes"
    ).first()
    if not row:
        return DEFAULT_KITCHEN_LEAD_MINUTES
    try:
        value = int(float((row.value or "").strip()))
    except (TypeError, ValueError):
        return DEFAULT_KITCHEN_LEAD_MINUTES
    # A negative lead would put the deadline AFTER the delivery, and an
    # absurd one would mark every order overdue the moment it was placed.
    if not (0 <= value <= MAX_KITCHEN_LEAD_MINUTES):
        return DEFAULT_KITCHEN_LEAD_MINUTES
    return value


def ready_by(order: Order, lead_minutes: int = DEFAULT_KITCHEN_LEAD_MINUTES):
    """
    When this cake has to be done, or None for an order with no slot.

    Derived rather than stored, so moving a delivery time moves the kitchen
    deadline with it and the two can never disagree. A collection needs no
    travel time, but it does need the cake finished before the customer walks
    in, so the same gap applies.
    """
    if not order.delivery_time:
        return None
    return order.delivery_time - timedelta(minutes=lead_minutes)


def _enrich_order(order: Order, lead_minutes: int = DEFAULT_KITCHEN_LEAD_MINUTES):
    """Add customer_name, customer_phone, baker_name, rider_name as dynamic attributes."""
    if order.user:
        order.customer_name = order.user.name
        order.customer_phone = order.user.phone
        order.customer_wa_opt_in = order.user.whatsapp_opt_in
    else:
        order.customer_name = None
        order.customer_phone = None
        order.customer_wa_opt_in = None
    order.baker_name = order.baker.name if order.baker else None
    order.rider_name = order.rider.name if order.rider else None
    order.ready_by = ready_by(order, lead_minutes)
