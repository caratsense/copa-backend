"""
Order Routes — complete with auth, payments, tracking, rider self-service.
"""

from datetime import datetime, timezone
from typing import Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.core.uploads import save_audio, save_image
from app.db import get_db
from app.models.user import User, UserRole
from app.models.order import Order, OrderStatus, PaymentStatus
from app.models.order_attachment import AttachmentKind, OrderAttachment
from app.models.event import OrderEvent
from app.core.auth import get_current_user, require_admin, require_role
from app.schemas import (
    OrderCreate, OrderRead, StatusUpdate, PaymentUpdate, PriorityUpdate,
    EventRead, OrderTrackingRead, OrderAttachmentRead, OrderNoteCreate,
    MuteUpdate, ReminderSent,
)
from app.services.order_service import (
    create_order, update_order_status, update_payment_status,
    get_order, list_orders, get_user_orders, _enrich_order,
)
from app.services.assignment_engine import auto_assign_rider, rider_self_accept
from app.services.event_service import emit_event

router = APIRouter(prefix="/orders", tags=["Orders"])


def _delivery_enabled(db: Session) -> bool:
    """
    Whether the shop is delivering at all, from the `delivery_enabled` setting.

    Delegates rather than reading the row itself. This used to be its own
    query, which is two implementations of one rule: the website asks here,
    the bot and the order service ask store_hours, and the day the two stopped
    agreeing the shop would have taken an order it had already decided it
    could not fulfil. Only an explicit "false" turns delivery off - a missing
    row is how every deployment behaved before the switch existed, and must
    keep delivering.
    """
    from app.services.store_hours import delivery_enabled
    return delivery_enabled(db)


# ─── CUSTOMER ─────────────────────────────────────────

@router.post("", response_model=OrderRead, status_code=201)
def create(data: OrderCreate, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Create a new order — prices calculated automatically, coupons applied."""
    # Checked HERE, on the website's route, and not in create_order: the
    # WhatsApp flow builds its own order through the service and handles this
    # inside the conversation, where a refusal can be said in words rather
    # than surfacing as an error mid-chat. The checkout greys Delivery out
    # when the setting is off, so this only fires for a page loaded before
    # the switch flipped - but it has to fire, or that stale page could place
    # the one kind of order the shop cannot fulfil right now.
    if data.fulfilment == "DELIVERY" and not _delivery_enabled(db):
        raise HTTPException(
            status_code=409,
            detail="We're only taking self-pickup orders right now. "
                   "Please choose Self Pickup, or try again in a few days.",
        )
    data.user_id = user.id
    return create_order(db, data)


@router.get("/my-orders", response_model=list[OrderTrackingRead])
def my_orders(skip: int = 0, limit: int = 20, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Customer order history."""
    return get_user_orders(db, user.id, skip, limit)


@router.get("/track/{order_id}", response_model=OrderTrackingRead)
def track_order(order_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Customer order tracking."""
    order = get_order(db, order_id)
    # The customer, an admin, or the baker/rider actually working on it. Any
    # baker or rider used to be let through, which by walking order ids gave
    # every member of staff every customer's delivery address.
    allowed = (
        order.user_id == user.id
        or user.role == UserRole.ADMIN
        or (user.role == UserRole.BAKER and order.assigned_baker_id == user.id)
        or (user.role == UserRole.RIDER and order.assigned_rider_id == user.id)
    )
    if not allowed:
        raise HTTPException(status_code=403, detail="You can only track your own orders")
    return order


# ─── ADMIN ────────────────────────────────────────────

@router.get("", response_model=list[OrderRead])
def list_all(skip: int = 0, limit: int = 50, admin: User = Depends(require_admin), db: Session = Depends(get_db)):
    return list_orders(db, skip, limit)


@router.get("/{order_id}", response_model=OrderRead)
def get(order_id: int, admin: User = Depends(require_admin), db: Session = Depends(get_db)):
    return get_order(db, order_id)


@router.patch("/{order_id}/status", response_model=OrderRead)
def update_status(order_id: int, data: StatusUpdate, admin: User = Depends(require_admin), db: Session = Depends(get_db)):
    """Update order status - enforces lifecycle. Auto-assigns baker on CONFIRMED."""
    return update_order_status(db, order_id, data, rework=data.rework)


@router.patch("/{order_id}/payment", response_model=OrderRead)
def update_payment(order_id: int, data: PaymentUpdate, admin: User = Depends(require_admin), db: Session = Depends(get_db)):
    return update_payment_status(db, order_id, data)


# How urgent this order is. Not a status: it does not gate anything and no
# transition reads it — it is the shop saying "this one first" to itself, and
# it is on the event timeline so the saying is recorded.
PRIORITIES = {"RUSH"}


@router.patch("/{order_id}/priority", response_model=OrderRead)
def update_priority(
    order_id: int,
    data: PriorityUpdate,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    """Flag an order as urgent, or clear the flag."""
    value = (data.priority or "").strip().upper() or None
    if value is not None and value not in PRIORITIES:
        raise HTTPException(
            status_code=400,
            detail=f"Unknown priority {value!r}. Use one of {sorted(PRIORITIES)}, or null to clear it.",
        )

    order = db.query(Order).filter(Order.id == order_id).first()
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")

    if order.priority == value:
        _enrich_order(order)
        return order

    was = order.priority
    order.priority = value
    emit_event(
        db, order.id, "ORDER_PRIORITY_SET",
        {"from": was, "to": value, "by": admin.name or admin.phone},
    )
    db.commit()
    db.refresh(order)
    _enrich_order(order)
    return order


@router.patch("/{order_id}/mute", response_model=OrderRead)
def update_mute(
    order_id: int,
    data: MuteUpdate,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    """
    Stop, or restart, this order's automatic messages to the customer.

    For the order being handled by voice, the one placed twice by mistake, and
    the customer who has asked not to be messaged about it. The shop carries
    on working the order exactly as before and the admin, baker and rider
    notifications are untouched — only the customer hears nothing.

    Recorded on the event timeline, because "why did the customer never get
    told their cake was ready" needs an answer that is not guesswork.
    """
    order = db.query(Order).filter(Order.id == order_id).first()
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")

    if bool(order.messages_muted) == data.muted:
        _enrich_order(order)
        return order

    order.messages_muted = data.muted
    emit_event(
        db, order.id,
        "ORDER_MESSAGES_MUTED" if data.muted else "ORDER_MESSAGES_UNMUTED",
        {"by": admin.name or admin.phone},
    )
    db.commit()
    db.refresh(order)
    _enrich_order(order)
    return order


@router.post("/{order_id}/payment-reminder", response_model=ReminderSent)
def send_payment_reminder(
    order_id: int,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    """
    Ask this customer for the payment again, now.

    The automatic chase goes out once, an hour after the order is placed, and
    then never again — which is right for a machine but leaves the shop with
    nothing to do but retype the message by hand. This is the same template
    with the same pay link, sent because somebody decided to send it.

    Reports what actually happened rather than what was attempted: the outbox
    row is read back afterwards, so "muted", "no opt-in" and "Meta rejected
    it" each come back as themselves. A reminder that did not go is not an
    error to retry — it is something the admin needs to read and act on
    differently, usually by picking up the phone.
    """
    from app.models.whatsapp_message import WhatsAppMessage, WhatsAppMessageStatus
    from app.services.order_service import is_payable
    from app.services.wa_reminders import send_payment_chase

    order = db.query(Order).filter(Order.id == order_id).first()
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")

    # Guarded rather than merely discouraged in the UI: "we have not received
    # your payment" sent to somebody who has paid is worse than sending
    # nothing, and the button is one tap away from the Mark as Paid beside it.
    #
    # is_payable reads "this order has been settled and may consume
    # ingredients" — paid, or a grandfathered cash-on-delivery row. Either way
    # there is no payment outstanding to chase, so that is the case to refuse.
    if is_payable(order):
        raise HTTPException(
            status_code=400,
            detail="This order is not waiting on a payment, so there is nothing to remind them about.",
        )

    send_payment_chase(db, order, force=True)

    row = (
        db.query(WhatsAppMessage)
        .filter(
            WhatsAppMessage.order_id == order.id,
            WhatsAppMessage.template_key == "order_payment_pending",
        )
        .order_by(WhatsAppMessage.id.desc())
        .first()
    )
    if row is None:
        # Nothing recorded the attempt, which should not happen; say so rather
        # than report a success nobody can evidence.
        return ReminderSent(sent=False, detail="The reminder was not recorded. Nothing was sent.")
    if row.status == WhatsAppMessageStatus.SENT:
        return ReminderSent(sent=True, detail="Payment reminder sent, with the pay link.")
    if row.status == WhatsAppMessageStatus.SKIPPED:
        return ReminderSent(sent=False, detail=f"Not sent — {row.last_error or 'no reason recorded'}.")
    return ReminderSent(
        sent=False,
        detail=f"WhatsApp did not accept it — {(row.last_error or 'no reason recorded')[:160]}",
    )


@router.post("/{order_id}/assign-rider", response_model=OrderRead)
def do_assign_rider(order_id: int, admin: User = Depends(require_admin), db: Session = Depends(get_db)):
    """Auto-assign least-loaded rider."""
    order = auto_assign_rider(db, order_id)
    # Same reason as the manual path: no PACKAGED transition is coming for an
    # order that is already packaged, so notify here or the rider hears nothing.
    from app.services.assignment_engine import notify_rider_if_already_packaged
    notify_rider_if_already_packaged(db, order)
    return order


@router.get("/{order_id}/events", response_model=list[EventRead])
def get_events(order_id: int, admin: User = Depends(require_admin), db: Session = Depends(get_db)):
    return (
        db.query(OrderEvent)
        .filter(OrderEvent.order_id == order_id)
        .order_by(OrderEvent.created_at.asc())
        .all()
    )


# ─── RIDER SELF-SERVICE ──────────────────────────────

@router.get("/rider/my-queue", response_model=list[OrderRead])
def rider_queue(user: User = Depends(require_role(UserRole.RIDER, UserRole.ADMIN)), db: Session = Depends(get_db)):
    """Rider's active delivery queue."""
    orders = (
        db.query(Order)
        .filter(
            Order.assigned_rider_id == user.id,
            Order.status.in_([
                OrderStatus.PACKAGED,
                OrderStatus.OUT_FOR_DELIVERY,
                # Kept visible after a failed attempt so it does not simply
                # disappear from the rider's queue when they report it.
                OrderStatus.DELIVERY_FAILED,
            ])
        )
        .order_by(Order.created_at.asc())
        .all()
    )
    for o in orders:
        _enrich_order(o)
    return orders


@router.post("/{order_id}/rider-accept", response_model=OrderRead)
def rider_accept(order_id: int, user: User = Depends(require_role(UserRole.RIDER, UserRole.ADMIN)), db: Session = Depends(get_db)):
    """Rider self-assigns to an unassigned order."""
    return rider_self_accept(db, order_id, user.id)


@router.post("/{order_id}/rider-pickup", response_model=OrderRead)
def rider_pickup(order_id: int, user: User = Depends(require_role(UserRole.RIDER, UserRole.ADMIN)), db: Session = Depends(get_db)):
    """Rider picks up order: PACKAGED → OUT_FOR_DELIVERY."""
    order = db.query(Order).filter(Order.id == order_id).first()
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")
    if order.assigned_rider_id != user.id and user.role != UserRole.ADMIN:
        raise HTTPException(status_code=403, detail="Not assigned to you")
    if order.status != OrderStatus.PACKAGED:
        raise HTTPException(status_code=400, detail=f"Must be PACKAGED. Current: {order.status.value}")
    return update_order_status(db, order_id, StatusUpdate(status="OUT_FOR_DELIVERY"))


@router.post("/{order_id}/rider-delivered", response_model=OrderRead)
def rider_delivered(order_id: int, user: User = Depends(require_role(UserRole.RIDER, UserRole.ADMIN)), db: Session = Depends(get_db)):
    """Rider marks order as delivered."""
    order = db.query(Order).filter(Order.id == order_id).first()
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")
    if order.assigned_rider_id != user.id and user.role != UserRole.ADMIN:
        raise HTTPException(status_code=403, detail="Not assigned to you")
    if order.status != OrderStatus.OUT_FOR_DELIVERY:
        raise HTTPException(status_code=400, detail=f"Must be OUT_FOR_DELIVERY. Current: {order.status.value}")

    # Tracking teardown is part of the DELIVERED transition itself now, so every
    # path that delivers an order (rider app, admin status update, WhatsApp)
    # cleans up. Calling it here as well would just duplicate the work.
    return update_order_status(db, order_id, StatusUpdate(status="DELIVERED"))


class DeliveryFailure(BaseModel):
    """Why a delivery could not be completed."""
    reason: str = Field(min_length=1, max_length=300)


@router.post("/{order_id}/delivery-failed", response_model=OrderRead)
def rider_delivery_failed(
    order_id: int,
    data: DeliveryFailure,
    user: User = Depends(require_role(UserRole.RIDER, UserRole.ADMIN)),
    db: Session = Depends(get_db),
):
    """
    Record a delivery that was attempted and could not be completed.

    Before this existed the only way out of OUT_FOR_DELIVERY was DELIVERED, so
    a rider who found nobody home had to mark the order delivered - which sent
    the customer a message saying their cake had arrived. The order now moves
    to DELIVERY_FAILED with the reason on its timeline, and no arrival message
    is sent. It can be sent out again or cancelled from there.
    """
    order = db.query(Order).filter(Order.id == order_id).first()
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")
    if order.assigned_rider_id != user.id and user.role != UserRole.ADMIN:
        raise HTTPException(status_code=403, detail="Not assigned to you")
    if order.status != OrderStatus.OUT_FOR_DELIVERY:
        raise HTTPException(
            status_code=400,
            detail=f"Must be OUT_FOR_DELIVERY. Current: {order.status.value}",
        )

    return update_order_status(
        db, order_id,
        StatusUpdate(status="DELIVERY_FAILED", reason=data.reason),
    )


@router.post("/{order_id}/retry-delivery", response_model=OrderRead)
def retry_delivery(
    order_id: int,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    """Send a failed delivery back out. Tracking restarts with the transition."""
    order = db.query(Order).filter(Order.id == order_id).first()
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")
    if order.status != OrderStatus.DELIVERY_FAILED:
        raise HTTPException(
            status_code=400,
            detail=f"Only a failed delivery can be sent out again. Current: {order.status.value}",
        )
    if not order.assigned_rider_id:
        raise HTTPException(status_code=400, detail="Assign a rider before sending it out again")

    return update_order_status(db, order_id, StatusUpdate(status="OUT_FOR_DELIVERY"))




# ─── PROOF OF WORK ────────────────────────────────────
#
# "Baked" and "delivered" used to be buttons. Anyone holding the role could
# advance an order by pressing one, and the shop's only record that a cake had
# been made, checked, or handed to anybody was that somebody had pressed it.
#
# Three photographs close that gap, and the gates that require them live in
# update_order_status so every caller - website, admin table, WhatsApp - meets
# the same rule:
#
#   proof_image      the baker's shot of the finished cake. Required before
#                    the cake can be offered for approval.
#   proof_verified   Shriya looking at that shot and saying yes. Required
#                    before the cake can be packed.
#   handover_image   the doorstep. Required before a delivery can be closed,
#                    because nobody at the shop sees it happen. A collection
#                    is handed over the counter in person and needs no photo.


@router.post("/{order_id}/proof", response_model=OrderRead)
def upload_bake_proof(
    order_id: int,
    file: UploadFile = File(...),
    user: User = Depends(require_role(UserRole.BAKER, UserRole.ADMIN)),
    db: Session = Depends(get_db),
):
    """
    The baker photographs the finished cake.

    Re-uploading is allowed and deliberately clears any previous approval: if
    the photo changes, the thing Shriya approved is not the thing in the box,
    and the cake has to be looked at again.
    """
    order = db.query(Order).filter(Order.id == order_id).first()
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")
    if order.assigned_baker_id != user.id and user.role != UserRole.ADMIN:
        raise HTTPException(status_code=403, detail="Not assigned to you")
    if order.status in (OrderStatus.DELIVERED, OrderStatus.COLLECTED, OrderStatus.CANCELLED):
        raise HTTPException(status_code=400, detail="This order is closed")

    order.proof_image = save_image(file, prefix=f"bake_{order_id}")
    order.proof_verified_at = None
    order.proof_verified_by = None
    emit_event(db, order.id, "BAKE_PROOF_UPLOADED", {
        "by": user.name or "Baker",
        "by_id": user.id,
        "note": f"{user.name or 'Baker'} photographed the finished cake",
    })
    db.commit()
    db.refresh(order)

    # Tell the shop there is something to look at. Best effort: the photo is
    # saved either way, and a messaging outage must not lose it.
    try:
        from app.services.wa_notifications import notify_admin_proof_ready
        notify_admin_proof_ready(db, order)
    except Exception as e:
        import logging
        logging.getLogger(__name__).error(f"[WA] proof-ready notify failed for {order_id}: {e}")

    _enrich_order(order)
    return order


@router.post("/{order_id}/verify-proof", response_model=OrderRead)
def verify_bake_proof(
    order_id: int,
    user: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    """Shriya has looked at the photo and is happy. The cake may now be packed."""
    order = db.query(Order).filter(Order.id == order_id).first()
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")
    if not order.proof_image:
        raise HTTPException(status_code=400, detail="There is no photo to check yet")

    order.proof_verified_at = datetime.now(timezone.utc)
    order.proof_verified_by = user.id
    emit_event(db, order.id, "BAKE_PROOF_VERIFIED", {
        "by": user.name or "Admin",
        "by_id": user.id,
        "note": f"{user.name or 'Admin'} checked the photo and approved the cake",
    })
    db.commit()
    db.refresh(order)
    _enrich_order(order)
    return order


class ProofRejection(BaseModel):
    """What was wrong with the cake, in the baker's words rather than a code."""
    reason: str = Field(min_length=1, max_length=300)


@router.post("/{order_id}/reject-proof", response_model=OrderRead)
def reject_bake_proof(
    order_id: int,
    data: ProofRejection,
    user: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    """
    Shriya is not happy with the cake. It goes back to the kitchen.

    The photo is cleared along with the approval, because the next thing the
    baker does is make it right and photograph it again - and leaving the old
    picture in place would let the cake through on a shot of the rejected one.
    """
    order = db.query(Order).filter(Order.id == order_id).first()
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")

    order.proof_image = None
    order.proof_verified_at = None
    order.proof_verified_by = None
    emit_event(db, order.id, "BAKE_PROOF_REJECTED", {
        "by": user.name or "Admin",
        "by_id": user.id,
        "reason": data.reason,
        "note": f"Sent back by {user.name or 'Admin'}: {data.reason}",
    })
    db.commit()

    # Back to the bench if it had already been offered for approval. If it is
    # still in production there is nothing to move - the baker simply has no
    # approved photo to advance with.
    if order.status == OrderStatus.AWAITING_APPROVAL:
        return update_order_status(
            db, order_id, StatusUpdate(status="IN_PRODUCTION", reason=data.reason), rework=True
        )
    db.refresh(order)
    _enrich_order(order)
    return order


@router.post("/{order_id}/handover", response_model=OrderRead)
def upload_handover_proof(
    order_id: int,
    file: UploadFile = File(...),
    user: User = Depends(require_role(UserRole.RIDER, UserRole.BAKER, UserRole.ADMIN)),
    db: Session = Depends(get_db),
):
    """
    The handover shot - the doorstep. Required before a delivery can be closed.

    A rider may only do this for their own delivery. A collection does not need
    one, but the shop may still record a counter handover if it wants to, which
    is why a baker and an admin can post here too.
    """
    order = db.query(Order).filter(Order.id == order_id).first()
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")
    if (not order.is_pickup
            and user.role == UserRole.RIDER
            and order.assigned_rider_id != user.id):
        raise HTTPException(status_code=403, detail="Not assigned to you")
    if order.status in (OrderStatus.DELIVERED, OrderStatus.COLLECTED, OrderStatus.CANCELLED):
        raise HTTPException(status_code=400, detail="This order is closed")

    order.handover_image = save_image(file, prefix=f"handover_{order_id}")
    emit_event(db, order.id, "HANDOVER_PHOTOGRAPHED", {
        "by": user.name or "Staff",
        "by_id": user.id,
        "at": "counter" if order.is_pickup else "door",
        "note": ("Photographed at the counter" if order.is_pickup
                 else f"Photographed at the door by {user.name or 'the rider'}"),
    })
    db.commit()
    db.refresh(order)
    _enrich_order(order)
    return order


# ─── CUSTOMER CANCELLATION ────────────────────────────

class CancelReason(BaseModel):
    """Optional, and free text. Most people will not give one."""
    reason: Optional[str] = Field(default=None, max_length=300)


@router.post("/{order_id}/cancel", response_model=OrderRead)
def cancel_own_order(
    order_id: int,
    data: CancelReason | None = None,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    The customer calls off their own order.

    There was no way to do this. CANCELLED existed as a status and the admin
    table could set it, but a customer looking at an order they no longer
    wanted had one button on the page and it said Pay. The only way out was to
    not pay and leave it sitting there, which is indistinguishable from a
    payment that failed - so the shop could not tell an abandoned order from a
    cancelled one, and neither could the customer.

    Two limits, both deliberate:

    - Unpaid only. Cancelling a paid order is a refund, and a refund is the
      shop's decision and PayU's API, not a button. A paid customer is pointed
      at the shop, and an admin can still cancel from the admin table.
    - Before the kitchen commits. Once a baker has been assigned, ingredients
      are out and the cake is someone's afternoon. RECEIVED and CONFIRMED are
      the two states where nothing has been started yet.

    Routed through update_order_status rather than setting the column here, so
    the cancellation emits its event, broadcasts, and notifies the same way
    every other transition does.
    """
    order = db.query(Order).filter(Order.id == order_id).first()
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")

    # An admin cancelling on a customer's behalf goes through the admin table,
    # which has no such limits. This endpoint is the customer's own.
    if order.user_id != user.id and user.role != UserRole.ADMIN:
        raise HTTPException(status_code=403, detail="This is not your order")

    if order.status == OrderStatus.CANCELLED:
        # Already done. Saying so beats a 400 on a second tap or a stale page.
        _enrich_order(order)
        return order

    if order.payment_status == PaymentStatus.PAID:
        raise HTTPException(
            status_code=400,
            detail=("This order is already paid for, so cancelling it means a refund. "
                    "Please contact the shop and we'll sort it out for you."),
        )

    if order.status not in (OrderStatus.RECEIVED, OrderStatus.CONFIRMED):
        raise HTTPException(
            status_code=400,
            detail=("We've already started making this one, so it can't be cancelled "
                    "here. Please contact the shop."),
        )

    reason = (data.reason if data else None) or "Cancelled by the customer"
    return update_order_status(db, order.id, StatusUpdate(status="CANCELLED", reason=reason))


# ─── THE BRIEF ────────────────────────────────────────
#
# Everything the baker needs to make the right cake that is not a line item:
# the pictures the customer sent, the spelling of the name, "pipe it like last
# week's". None of it had anywhere to live. `orders.notes` is one box the
# CUSTOMER writes at checkout, and there was no field at all in the other
# direction, so instructions from the shop to the kitchen travelled by WhatsApp
# or not at all and were attached to nothing. A baker opening an order could
# not see any of it.
#
# Admin writes, the assigned baker reads and can write back. A rider is
# deliberately not here: this is about making the cake, not moving it.


# How late a customer may still send a picture of what they want. After
# ASSIGNED the cake is on a bench, and a reference arriving then is not a
# reference — it is a change to something already being made, which is a
# conversation and not an upload.
REFERENCE_WINDOW = (OrderStatus.RECEIVED, OrderStatus.CONFIRMED, OrderStatus.ASSIGNED)

# Per order, per customer. There is no limit for staff — four photos off a
# customer's WhatsApp is the normal case and the point of the brief — but an
# open-ended number of uploads against a row anybody can create is a way to
# use the bakery's disk, so the customer's side is bounded.
MAX_CUSTOMER_PHOTOS = 6


def _is_staff(user: User) -> bool:
    return user.role in (UserRole.ADMIN, UserRole.BAKER)


def _brief_order(db: Session, order_id: int, user: User) -> Order:
    """
    The order, if this person has any business reading its brief.

    The customer whose cake it is counts, which is new. It is what lets them
    send a picture of what they want — the thing they could not do at all, so
    the filename of their reference used to travel in the cake's icing text
    instead and an order was lost to it.

    They do not thereby get the brief. Two things keep that true, and both
    matter: list_attachments hands a customer only the photos they sent
    themselves, and add_note / add_voice_note keep their
    require_role(ADMIN, BAKER) dependency, so a customer is turned away before
    this function is ever reached through them. The kitchen's notes about a
    cake, and Shriya's voice notes to a baker, are not written for the person
    buying it.
    """
    order = db.query(Order).filter(Order.id == order_id).first()
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")
    if user.role == UserRole.ADMIN:
        return order
    if user.role == UserRole.BAKER and order.assigned_baker_id == user.id:
        return order
    if order.user_id == user.id:
        return order
    raise HTTPException(
        status_code=403,
        detail=(
            "This order is not assigned to you" if _is_staff(user)
            else "This order is not yours."
        ),
    )


def _add_attachment(db: Session, order: Order, user: User, **fields) -> OrderAttachment:
    item = OrderAttachment(
        order_id=order.id,
        author_id=user.id,
        # Copied, not joined: the brief has to keep saying who left it after
        # that person's account is gone.
        author_name=user.name,
        author_role=user.role.value if hasattr(user.role, "value") else user.role,
        **fields,
    )
    db.add(item)
    db.commit()
    db.refresh(item)
    return item


@router.get("/{order_id}/attachments", response_model=list[OrderAttachmentRead])
def list_attachments(
    order_id: int,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    The brief, as much of it as this person is owed.

    Staff read all of it. The customer reads only the pictures they sent
    themselves — so their own order page can show what they have attached and
    let them remove one — and none of the rest: not the kitchen's notes about
    their cake, not a voice note from the office to the baker. Filtered here
    rather than by a second endpoint so there is one list and one permission
    rule to keep right.
    """
    order = _brief_order(db, order_id, user)
    rows = sorted(order.attachments, key=lambda a: (a.created_at, a.id))
    if _is_staff(user):
        return rows
    return [
        a for a in rows
        if a.kind == AttachmentKind.PHOTO and a.author_id == user.id
    ]


@router.post("/{order_id}/attachments/note", response_model=OrderAttachmentRead, status_code=201)
def add_note(
    order_id: int,
    data: OrderNoteCreate,
    user: User = Depends(require_role(UserRole.ADMIN, UserRole.BAKER)),
    db: Session = Depends(get_db),
):
    """A written instruction, or a baker's question back."""
    order = _brief_order(db, order_id, user)
    body = data.body.strip()
    if not body:
        raise HTTPException(status_code=422, detail="Write something first")
    return _add_attachment(db, order, user, kind=AttachmentKind.NOTE, body=body)


@router.post("/{order_id}/attachments/photo", response_model=OrderAttachmentRead, status_code=201)
def add_photo(
    order_id: int,
    file: UploadFile = File(...),
    caption: Optional[str] = Form(None),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    A reference picture. There is no limit on how many for staff — that is the
    point of "multi picture slots": a customer sends four photos of what they
    want and all four belong on the order, not whichever one fitted in the
    single slot.

    The customer can now send them here themselves, on their own order, which
    is the other half of the Build a Cake upload: one for the picture they
    chose while ordering, this one for "here, this is what I meant" after it.
    Before both, there was no way for a customer to attach a picture to an
    order at all — their reference reached the kitchen as a filename written
    into the cake's icing text, or not at all.

    Their side is bounded where staff's is not: their own order only (see
    _brief_order), while it is still early enough to be a reference rather than
    a change of mind, and MAX_CUSTOMER_PHOTOS of them.
    """
    order = _brief_order(db, order_id, user)
    staff = _is_staff(user)

    if not staff:
        if order.status not in REFERENCE_WINDOW:
            raise HTTPException(
                status_code=409,
                detail=(
                    "Your cake is already being made, so a new picture cannot "
                    "change it here — please message us on WhatsApp."
                ),
            )
        mine = sum(
            1 for a in order.attachments
            if a.kind == AttachmentKind.PHOTO and a.author_id == user.id
        )
        if mine >= MAX_CUSTOMER_PHOTOS:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"You have sent {MAX_CUSTOMER_PHOTOS} pictures for this order, "
                    "which is as many as we can attach. Send any more on WhatsApp "
                    "and we will add them."
                ),
            )

    url = save_image(file, prefix=f"brief_{order_id}")
    # Clamped because this is now a public write: a caption is a line beside a
    # photograph, and anything past this is not a caption. Staff are held to
    # the same length — nobody has ever typed near it.
    words = (caption or "").strip()[:500]
    item = _add_attachment(
        db, order, user,
        kind=AttachmentKind.PHOTO, file_url=url,
        # An uncaptioned staff photo needs no label; an uncaptioned customer
        # one does, because the kitchen has to know it came from the person
        # buying the cake rather than from the office.
        body=words or (None if staff else "Sent by the customer"),
    )

    # A picture from the customer is news; one from the office is not. Without
    # this the picture sits in the brief and is seen only if somebody opens
    # that order, which for a shop that works off WhatsApp can be after the
    # cake is made. Best-effort: the picture is saved either way, and a
    # notification failure must not turn a successful upload into an error.
    if not staff:
        try:
            from app.services.wa_notifications import notify_customer_picture
            mine = sum(
                1 for a in order.attachments
                if a.kind == AttachmentKind.PHOTO and a.author_id == user.id
            )
            notify_customer_picture(db, order, mine)
        except Exception:
            import logging
            logging.getLogger(__name__).exception(
                "[WA] Could not announce a customer picture on order %s", order_id)

    return item


@router.post("/{order_id}/attachments/voice", response_model=OrderAttachmentRead, status_code=201)
def add_voice_note(
    order_id: int,
    file: UploadFile = File(...),
    duration_seconds: Optional[int] = Form(None),
    user: User = Depends(require_role(UserRole.ADMIN, UserRole.BAKER)),
    db: Session = Depends(get_db),
):
    """
    A spoken instruction. Quicker than typing on a phone in a kitchen, and it
    carries the tone — "careful with this one" sounds like something.

    The duration comes from the recorder in the browser because the server
    would have to decode the file to work it out. It is a label, so it is
    clamped rather than trusted: a wrong number is cosmetic, but a negative or
    absurd one renders as nonsense next to the play button.
    """
    order = _brief_order(db, order_id, user)
    url, _size = save_audio(file, prefix=f"voice_{order_id}")
    seconds = None
    if duration_seconds is not None and 0 < duration_seconds <= 60 * 60:
        seconds = int(duration_seconds)
    return _add_attachment(
        db, order, user,
        kind=AttachmentKind.VOICE, file_url=url, duration_seconds=seconds,
    )


@router.delete("/{order_id}/attachments/{attachment_id}", status_code=204)
def delete_attachment(
    order_id: int,
    attachment_id: int,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    Remove something left by mistake.

    An admin can remove anything on an order they can see; everybody else only
    what they left themselves, so nobody can quietly delete the instructions
    they were given and then say they never had them. That one rule covers the
    customer too: the wrong picture, sent by them, on their own order.

    Theirs closes when the kitchen starts, like sending one does. After that
    the brief is a record of what was asked for while the cake was being made,
    and it is not the customer's to edit.
    """
    order = _brief_order(db, order_id, user)
    if not _is_staff(user) and order.status not in REFERENCE_WINDOW:
        raise HTTPException(
            status_code=409,
            detail="Your cake is already being made — please message us on WhatsApp.",
        )
    item = db.query(OrderAttachment).filter(
        OrderAttachment.id == attachment_id,
        OrderAttachment.order_id == order_id,
    ).first()
    if not item:
        raise HTTPException(status_code=404, detail="Not found on this order")
    # Pictures only, for a customer. The order's brief can hold a note written
    # in their name — the one _attach_design_reference leaves when a staged
    # reference has gone missing — and that note exists to tell the kitchen
    # something the customer might prefer it did not know.
    if not _is_staff(user) and item.kind != AttachmentKind.PHOTO:
        raise HTTPException(status_code=404, detail="Not found on this order")
    if user.role != UserRole.ADMIN and item.author_id != user.id:
        raise HTTPException(
            status_code=403,
            detail="You can only remove something you left yourself.",
        )
    db.delete(item)
    db.commit()
