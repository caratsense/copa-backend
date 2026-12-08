"""
Baker Routes
=============
- Baker queue (my orders)
- Start baking / mark done
- Toggle duty status
- Transfer order to another baker
"""

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from app.db import get_db
from app.models.user import User, UserRole
from app.models.order import Order, OrderStatus
from app.core.auth import require_role, get_current_user
from app.schemas import OrderBakerRead, StatusUpdate, DutyToggle, TransferRequest
from app.services.order_service import update_order_status, _enrich_order
from app.services.event_service import emit_event
from app.services.assignment_engine import transfer_order_baker
from app.services.attendance import clock_in, clock_out, hours_today, open_shift, set_on_duty

router = APIRouter(prefix="/baker", tags=["Baker"])


@router.get("/my-queue", response_model=list[OrderBakerRead])
def baker_queue(
    user: User = Depends(require_role(UserRole.BAKER, UserRole.ADMIN)),
    db: Session = Depends(get_db),
):
    """Get all active orders assigned to this baker, sorted by delivery time."""
    orders = (
        db.query(Order)
        .filter(
            Order.assigned_baker_id == user.id,
            Order.status.in_([
                OrderStatus.ASSIGNED,
                OrderStatus.IN_PRODUCTION,
                OrderStatus.QC,
            ])
        )
        .order_by(Order.delivery_time.asc().nullslast(), Order.created_at.asc())
        .all()
    )
    for o in orders:
        _enrich_order(o)
    return orders


#: The statuses a cake is in while the kitchen still has work to do on it.
#: Shared by the personal queue and the board so the two cannot drift.
KITCHEN_STATUSES = (
    OrderStatus.ASSIGNED,
    OrderStatus.IN_PRODUCTION,
    OrderStatus.QC,
)


@router.get("/kitchen-board", response_model=list[OrderBakerRead])
def kitchen_board(
    user: User = Depends(require_role(UserRole.BAKER, UserRole.ADMIN)),
    db: Session = Depends(get_db),
):
    """
    Every cake the kitchen currently owes, whoever it is assigned to.

    This is what goes on the screen on the kitchen wall, and it is deliberately
    not /my-queue. A queue filtered to one baker is the right thing on a phone
    and the wrong thing on a shared display: a television showing one person's
    work is blank for everybody else, and blank entirely when nothing has been
    assigned yet - which is the shop's normal state early in the morning and
    its permanent state while there is no baker account at all.

    Orders with no baker yet are included for the same reason. An unassigned
    cake is still a cake due at four o'clock, and leaving it off the board
    until the assignment engine gets to it hides exactly the work somebody
    needs to pick up.

    Soonest deadline first, so the top of the screen is always what is next.
    Money is absent: see OrderBakerRead.
    """
    orders = (
        db.query(Order)
        .filter(Order.status.in_(KITCHEN_STATUSES))
        .order_by(Order.delivery_time.asc().nullslast(), Order.created_at.asc())
        .all()
    )
    for o in orders:
        _enrich_order(o)
    return orders


@router.get("/completed", response_model=list[OrderBakerRead])
def baker_completed(
    skip: int = 0,
    limit: int = 20,
    user: User = Depends(require_role(UserRole.BAKER, UserRole.ADMIN)),
    db: Session = Depends(get_db),
):
    """Get baker's completed orders (for their history)."""
    return (
        db.query(Order)
        .filter(
            Order.assigned_baker_id == user.id,
            Order.status.in_([OrderStatus.PACKAGED, OrderStatus.OUT_FOR_DELIVERY, OrderStatus.DELIVERED])
        )
        .order_by(Order.updated_at.desc())
        .offset(skip).limit(limit)
        .all()
    )


@router.post("/orders/{order_id}/start-baking", response_model=OrderBakerRead)
def start_baking(
    order_id: int,
    user: User = Depends(require_role(UserRole.BAKER, UserRole.ADMIN)),
    db: Session = Depends(get_db),
):
    """Baker starts working on an order: ASSIGNED → IN_PRODUCTION."""
    order = db.query(Order).filter(Order.id == order_id).first()
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")

    if order.assigned_baker_id != user.id and user.role != UserRole.ADMIN:
        raise HTTPException(status_code=403, detail="This order is not assigned to you")

    if order.status != OrderStatus.ASSIGNED:
        raise HTTPException(
            status_code=400,
            detail=f"Can only start baking from ASSIGNED status. Current: {order.status.value}"
        )

    return update_order_status(db, order_id, StatusUpdate(status="IN_PRODUCTION"))


@router.post("/orders/{order_id}/baking-done", response_model=OrderBakerRead)
def baking_done(
    order_id: int,
    user: User = Depends(require_role(UserRole.BAKER, UserRole.ADMIN)),
    db: Session = Depends(get_db),
):
    """Baker marks baking as complete: IN_PRODUCTION → AWAITING_APPROVAL (Shriya must approve before delivery)."""
    order = db.query(Order).filter(Order.id == order_id).first()
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")

    if order.assigned_baker_id != user.id and user.role != UserRole.ADMIN:
        raise HTTPException(status_code=403, detail="This order is not assigned to you")

    if order.status != OrderStatus.IN_PRODUCTION:
        raise HTTPException(
            status_code=400,
            detail=f"Can only mark done from IN_PRODUCTION. Current: {order.status.value}"
        )

    return update_order_status(db, order_id, StatusUpdate(status="AWAITING_APPROVAL"))


@router.patch("/duty-status", response_model=dict)
def toggle_duty(
    data: DutyToggle,
    user: User = Depends(require_role(UserRole.BAKER, UserRole.RIDER)),
    db: Session = Depends(get_db),
):
    """
    Baker/rider toggles their own duty status — which is also clocking in and
    out.

    It used to assign user.on_duty and commit, and nothing recorded the time.
    Going through the attendance service means the duty flag and the shift
    record are written together and cannot drift: a roster saying somebody has
    been in since nine, while the assignment engine thinks they are off duty
    and hands their cakes to somebody else, is worse than having no roster.
    """
    shift = set_on_duty(db, user, data.on_duty)
    return {
        "id": user.id,
        "name": user.name,
        "on_duty": user.on_duty,
        "clocked_in_at": shift.clocked_in_at if shift and user.on_duty else None,
        "message": f"You are now {'on duty' if user.on_duty else 'off duty'}",
    }


@router.post("/orders/{order_id}/transfer", response_model=OrderBakerRead)
def transfer(
    order_id: int,
    data: TransferRequest,
    user: User = Depends(require_role(UserRole.BAKER, UserRole.ADMIN)),
    db: Session = Depends(get_db),
):
    """Transfer an order to another baker."""
    return transfer_order_baker(db, order_id, user.id, data.to_baker_id)


@router.get("/available-bakers", response_model=list[dict])
def list_available_bakers(
    user: User = Depends(require_role(UserRole.BAKER, UserRole.ADMIN)),
    db: Session = Depends(get_db),
):
    """List on-duty bakers (for transfer selection)."""
    bakers = db.query(User).filter(
        User.role == UserRole.BAKER,
        User.is_active == True,
        User.on_duty == True,
    ).all()

    result = []
    for b in bakers:
        active_count = (
            db.query(Order)
            .filter(
                Order.assigned_baker_id == b.id,
                Order.status.in_([OrderStatus.ASSIGNED, OrderStatus.IN_PRODUCTION, OrderStatus.QC])
            )
            .count()
        )
        result.append({
            "id": b.id,
            "name": b.name,
            "active_orders": active_count,
        })

    return sorted(result, key=lambda x: x["active_orders"])
