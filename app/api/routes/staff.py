"""
Admin Staff Management Routes
===============================
- Create baker/rider accounts (with temp password)
- List all staff with workload
- Toggle duty status for any staff
- Deactivate/activate staff
- View any baker/rider's queue
- Reassign orders
"""

import logging

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session
from sqlalchemy import func, or_

from app.db import get_db
from app.models.address import Address
from app.models.cake_enquiry import CakeEnquiry
from app.models.review import Review
from app.models.trusted_device import TrustedDevice
from app.models.user import User, UserRole
from app.models.order import Order, OrderStatus
from app.core.auth import require_admin, hash_password
from app.core.phone import normalize_phone
from app.schemas import StaffCreate, StaffRead, StaffUpdate, DutyToggle, OrderRead
from app.services.assignment_engine import admin_assign_baker
from app.services.attendance import clock_out, hours_today, open_shift, set_on_duty

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/admin/staff", tags=["Admin — Staff Management"])

# Who shows up on the Staff screen, and what an admin may create here.
#
# This was written out as (BAKER, RIDER) in seven places, which is why adding
# a role meant finding all seven - and why the first attempt added a role that
# could be created and then never appeared in the list. One tuple.
#
# Customers are not staff and admins are not managed from here: an admin who
# could deactivate the other admin from this screen is one misclick from
# nobody being able to get in.
STAFF_ROLES = (UserRole.BAKER, UserRole.RIDER, UserRole.STORE_MANAGER)
STAFF_ROLE_VALUES = tuple(r.value for r in STAFF_ROLES)


@router.post("", response_model=StaffRead, status_code=201)
def create_staff(
    data: StaffCreate,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    """
    Admin creates a staff account with a temporary password.
    Share the password with the staff member — they log in via /auth/login.
    """
    if data.role not in STAFF_ROLE_VALUES:
        raise HTTPException(
            status_code=400,
            detail=f"Role must be one of: {', '.join(STAFF_ROLE_VALUES)}",
        )

    # The phone is the login identifier and the WhatsApp address. Validating it
    # here stops an unusable account being created — a browser autofilling an
    # email into the phone box produced staff who could never sign in.
    phone = normalize_phone(data.phone)

    existing = db.query(User).filter(User.phone == phone).first()
    if existing:
        raise HTTPException(status_code=409, detail="Phone number already registered")

    # Staff receive job-related WhatsApp notifications (new assignment, pickup
    # ready). The admin creating the account is asserting that consent as part
    # of onboarding — it's still recorded with a distinct source so the basis
    # for consent is auditable and staff can still reply STOP to opt out.
    from datetime import datetime, timezone

    user = User(
        name=data.name,
        phone=phone,
        email=data.email,
        password_hash=hash_password(data.password),
        role=UserRole(data.role),
        on_duty=True,
        whatsapp_opt_in=True,
        whatsapp_opt_in_at=datetime.now(timezone.utc),
        whatsapp_opt_in_source="staff_onboarding",
    )
    db.add(user)
    db.commit()
    db.refresh(user)

    return _staff_with_count(db, user)


@router.get("", response_model=list[StaffRead])
def list_staff(
    role: str | None = None,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    """List all staff (bakers + riders) with their current workload."""
    q = db.query(User).filter(User.role.in_(STAFF_ROLES))
    if role:
        q = q.filter(User.role == role)

    staff = q.order_by(User.name).all()
    return [_staff_with_count(db, s) for s in staff]


@router.get("/{staff_id}", response_model=StaffRead)
def get_staff(staff_id: int, admin: User = Depends(require_admin), db: Session = Depends(get_db)):
    user = db.query(User).filter(
        User.id == staff_id,
        User.role.in_(STAFF_ROLES),
    ).first()
    if not user:
        raise HTTPException(status_code=404, detail="Staff member not found")
    return _staff_with_count(db, user)


@router.patch("/{staff_id}", response_model=StaffRead)
def update_staff(
    staff_id: int,
    data: StaffUpdate,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    """
    Correct a staff member's name, phone or email.

    Needed because the phone number is the login identifier: before this there
    was no endpoint that could change one, so a single typo (or an autofilled
    email) created an account nobody could ever sign into and no admin could
    repair without direct database access.
    """
    user = db.query(User).filter(
        User.id == staff_id,
        User.role.in_(STAFF_ROLES),
    ).first()
    if not user:
        raise HTTPException(status_code=404, detail="Staff member not found")

    if data.phone is not None:
        phone = normalize_phone(data.phone)
        clash = db.query(User).filter(User.phone == phone, User.id != staff_id).first()
        if clash:
            raise HTTPException(status_code=409, detail="Phone number already registered")
        user.phone = phone

    if data.name is not None:
        name = data.name.strip()
        if not name:
            raise HTTPException(status_code=422, detail="Name cannot be blank")
        user.name = name

    if data.email is not None:
        user.email = data.email.strip() or None

    db.commit()
    db.refresh(user)
    return _staff_with_count(db, user)


@router.patch("/{staff_id}/duty", response_model=StaffRead)
def toggle_staff_duty(
    staff_id: int,
    data: DutyToggle,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    """Admin toggles duty status for any baker/rider."""
    user = db.query(User).filter(
        User.id == staff_id,
        User.role.in_(STAFF_ROLES),
    ).first()
    if not user:
        raise HTTPException(status_code=404, detail="Staff member not found")

    # Through the attendance service, not a direct assignment: toggling
    # somebody on here also opens a shift for them, and toggling them off
    # closes it. Writing user.on_duty straight was what let the roster say a
    # baker had been in since nine while the assignment engine had him off
    # duty and was giving his cakes to someone else.
    set_on_duty(db, user, data.on_duty, by="admin")
    db.refresh(user)
    return _staff_with_count(db, user)


@router.patch("/{staff_id}/activate", response_model=StaffRead)
def toggle_staff_active(
    staff_id: int,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    """Admin activates/deactivates a staff account."""
    user = db.query(User).filter(
        User.id == staff_id,
        User.role.in_(STAFF_ROLES),
    ).first()
    if not user:
        raise HTTPException(status_code=404, detail="Staff member not found")

    user.is_active = not user.is_active
    if not user.is_active:
        # Deactivated = off duty, and off duty means the shift ends. Setting
        # the flag alone left an open shift running against an account that
        # could no longer log in to close it.
        clock_out(db, user, closed_by="admin")
    db.commit()
    db.refresh(user)
    return _staff_with_count(db, user)


@router.delete("/{staff_id}", status_code=204)
def delete_staff(
    staff_id: int,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    """
    Remove a staff account for good.

    This exists for the accounts that should never have been created: a
    duplicate, a typo, somebody added to the wrong role, an account whose
    phone column got an email address autofilled into it. The admin screen had
    no way to get rid of any of them, so the list only ever grew.

    It is NOT the way to remove someone who has left. Deleting a person who has
    worked on orders would take their name off that work — the order history
    would no longer say who baked it or who delivered it — so a staff member
    with any order against their name is refused here and must be deactivated
    instead. Deactivating already does everything leaving requires: they cannot
    log in, they take no new assignments, and they disappear from the duty
    roster.

    What does go with the account is what belongs to it alone and means nothing
    without it: saved addresses and remembered devices.
    """
    user = db.query(User).filter(
        User.id == staff_id,
        User.role.in_(STAFF_ROLES),
    ).first()
    if not user:
        raise HTTPException(status_code=404, detail="Staff member not found")

    # Every order they have ever touched, in any of the three roles an order
    # can reference a user in — not just the open ones. A finished order still
    # has to be able to say who made it.
    orders = db.query(func.count(Order.id)).filter(
        or_(
            Order.assigned_baker_id == staff_id,
            Order.assigned_rider_id == staff_id,
            Order.user_id == staff_id,
        )
    ).scalar() or 0
    if orders:
        raise HTTPException(
            status_code=409,
            detail=(
                f"{user.name} is on {orders} order{'s' if orders != 1 else ''}. "
                "Deleting the account would take their name off that work, so "
                "it is kept. Use Deactivate instead — they cannot log in and "
                "take no new orders."
            ),
        )

    reviews = db.query(func.count(Review.id)).filter(Review.user_id == staff_id).scalar() or 0
    if reviews:
        raise HTTPException(
            status_code=409,
            detail=(
                f"{user.name} has written {reviews} review"
                f"{'s' if reviews != 1 else ''} on the site. Use Deactivate instead."
            ),
        )

    # Records that exist only to serve this account. An enquiry is a customer's,
    # not the account's, so it is kept and merely unlinked.
    db.query(TrustedDevice).filter(TrustedDevice.user_id == staff_id).delete(synchronize_session=False)
    db.query(Address).filter(Address.user_id == staff_id).delete(synchronize_session=False)
    db.query(CakeEnquiry).filter(CakeEnquiry.user_id == staff_id).update(
        {CakeEnquiry.user_id: None}, synchronize_session=False
    )

    # Worth a line in the log: this is the one action on this screen that
    # cannot be undone, and it is the only record that it happened.
    logger.warning(
        "[STAFF] admin %s deleted %s account %s (%s)",
        admin.id, user.role.value, user.id, user.name,
    )

    db.delete(user)
    db.commit()


@router.get("/{staff_id}/queue", response_model=list[OrderRead])
def get_staff_queue(
    staff_id: int,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    """Admin views any baker/rider's active orders."""
    user = db.query(User).filter(User.id == staff_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="Staff member not found")

    if user.role == UserRole.BAKER:
        statuses = [OrderStatus.ASSIGNED, OrderStatus.IN_PRODUCTION, OrderStatus.QC]
        field = Order.assigned_baker_id
    elif user.role == UserRole.RIDER:
        statuses = [OrderStatus.PACKAGED, OrderStatus.OUT_FOR_DELIVERY]
        field = Order.assigned_rider_id
    else:
        # A store manager is never assigned an order. The else-branch used to
        # mean "rider", so asking for their queue ran the rider query against
        # a person who can never appear in it - an empty list that looked like
        # an answer rather than a question that does not apply.
        return []

    return (
        db.query(Order)
        .filter(field == staff_id, Order.status.in_(statuses))
        .order_by(Order.created_at.asc())
        .all()
    )


@router.post("/orders/{order_id}/reassign-baker", response_model=OrderRead)
def reassign_baker(
    order_id: int,
    baker_id: int,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    """Admin manually reassigns an order to a different baker."""
    return admin_assign_baker(db, order_id, baker_id)


# ─── HELPER ──────────────────────────────────────────

def _staff_with_count(db: Session, user: User) -> StaffRead:
    """Build StaffRead with active order count."""
    if user.role == UserRole.BAKER:
        statuses = [OrderStatus.ASSIGNED, OrderStatus.IN_PRODUCTION, OrderStatus.QC]
        count = db.query(func.count(Order.id)).filter(
            Order.assigned_baker_id == user.id,
            Order.status.in_(statuses),
        ).scalar() or 0
    elif user.role == UserRole.RIDER:
        statuses = [OrderStatus.PACKAGED, OrderStatus.OUT_FOR_DELIVERY]
        count = db.query(func.count(Order.id)).filter(
            Order.assigned_rider_id == user.id,
            Order.status.in_(statuses),
        ).scalar() or 0
    else:
        # Nothing is assigned to a store manager, so the honest number is
        # zero rather than the rider count this used to fall through to.
        count = 0

    shift = open_shift(db, user.id)
    return StaffRead(
        id=user.id,
        name=user.name,
        phone=user.phone,
        email=user.email,
        role=user.role.value,
        is_active=user.is_active,
        on_duty=user.on_duty,
        clocked_in_at=shift.clocked_in_at if shift else None,
        hours_today=hours_today(db, user.id),
        active_order_count=count,
    )
