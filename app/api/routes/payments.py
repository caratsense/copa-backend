"""
PayU Payment Gateway (India) — hosted checkout
==============================================
Flow:
  1. POST /payments/create-order  → build signed PayU params; frontend auto-POSTs
     a hidden form to PayU's hosted payment page.
  2. PayU processes the payment, then POSTs the result to our /payments/payu-callback.
  3. We verify the reverse hash, mark the order PAID/FAILED, and 303-redirect the
     browser back to the app's orders page.

Config (.env):
  PAYU_KEY, PAYU_SALT, PAYU_ENV=test|prod, BACKEND_BASE_URL (this API's public URL)

  When PAYU_KEY/SALT are empty, online payment FAILS CLOSED (503) and the
  callback refuses to settle anything. Simulated payments require an explicit
  PAYU_ALLOW_DEMO_PAYMENTS=true and are for local development only — they used
  to be the automatic fallback, which meant an unconfigured production deploy
  marked every ONLINE order PAID without collecting a rupee.
"""

import hashlib
import hmac
import logging
import secrets

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse
from starlette.requests import ClientDisconnect
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.db import get_db
from app.models.order import Order, PaymentStatus
from app.models.user import User, UserRole
from app.core.auth import get_current_user
from app.config import get_settings

settings = get_settings()
logger = logging.getLogger(__name__)

router = APIRouter(prefix="/payments", tags=["Payments"])

PAYU_URL = "https://secure.payu.in/_payment" if settings.PAYU_ENV == "prod" else "https://test.payu.in/_payment"

# Payment categories hidden on PayU's hosted page. "EMI" removes the whole EMI
# category — instalments on a cake are not something the shop wants to offer,
# and the fees come out of a bakery-sized margin.
#
# Comma-separated PayU category codes: CC (credit card), DC (debit card),
# NB (net banking), NEFTRTGS, EMI, CASH (wallets), BNPL, SODEXO. A single
# option inside a category is dropped with CATEGORY|BANKCODE, e.g. "EMI|EMI6"
# for HDFC's 6-month plan only.
#
# This hides it at checkout; it does not switch EMI off on the merchant
# account. Turning it off in the PayU dashboard is the permanent version and
# needs no deploy.
PAYU_DROP_CATEGORIES = "EMI"


def _sha512(*parts) -> str:
    return hashlib.sha512("|".join(str(p) for p in parts).encode()).hexdigest()


def _frontend_base() -> str:
    """Where PayU sends the customer back to. See Settings.frontend_base_url."""
    return settings.frontend_base_url


def _order_id_from_txnid(txnid: str):
    # txnid format: CO<order_id>-<random>
    if txnid.startswith("CO") and "-" in txnid:
        try:
            return int(txnid[2:].split("-")[0])
        except ValueError:
            return None
    return None


class PaymentOrderRequest(BaseModel):
    order_id: int
    # ONLINE only. Cash on delivery was withdrawn at the client's request. The
    # field is kept so existing callers keep working, and anything other than
    # ONLINE is refused explicitly rather than quietly treated as online.
    payment_method: str = "ONLINE"


def _get_own_order(db: Session, order_id: int, user: User) -> Order:
    """Fetch an order, 404 if missing, 403 if it isn't the caller's (admins exempt).

    Returning 404 for someone else's order would also be defensible, but the
    order id is already visible to its owner, so 403 is clearer here.
    """
    order = db.query(Order).filter(Order.id == order_id).first()
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")
    if order.user_id != user.id and user.role != UserRole.ADMIN:
        raise HTTPException(status_code=403, detail="This order does not belong to you")
    return order


def _lock_order(db: Session, order_id: int) -> Order | None:
    """
    Select the order FOR UPDATE so concurrent callbacks serialise.

    SQLite has no row locks and ignores the clause, which is fine for tests;
    Postgres — where the money actually moves — honours it.
    """
    q = db.query(Order).filter(Order.id == order_id)
    try:
        return q.with_for_update().first()
    except Exception:
        return q.first()


def _confirm_to_customer_and_admin(db: Session, order_id: int) -> None:
    """
    Announce the order now that it is genuinely paid.

    create_order deliberately stays silent for an unpaid ONLINE order, so this
    is the point at which "Order received" becomes true. Previously the message
    went out the moment the order row was written — before the customer had even
    reached PayU — so abandoning checkout still told the customer their order
    was placed and told the bakery it had a new sale.
    """
    from app.models.order import OrderStatus
    from app.services.wa_notifications import dispatch_notifications

    order = db.query(Order).filter(Order.id == order_id).first()
    if not order:
        return
    try:
        dispatch_notifications(db, order, OrderStatus.CONFIRMED.value)
    except Exception as e:                       # noqa: BLE001 — never break settlement
        logger.error("[PAYU] Confirmation dispatch failed for order %s: %s", order_id, e)


def _release_for_production(db: Session, order_id: int) -> None:
    """
    Hand a now-payable order to a baker.

    Orders no longer auto-assign at creation, because that put unpaid ONLINE
    orders straight into the kitchen. Assignment happens here instead, once the
    order is genuinely payable, and goes through the normal engine so the baker
    is notified exactly as they would be from the dashboard.
    """
    from app.models.order import OrderStatus
    from app.services.assignment_engine import auto_assign_baker

    # An order waits at RECEIVED until it is paid for. This is the moment it
    # becomes a real order, so promote it before handing it over — the
    # assignment engine only picks up CONFIRMED work, and the customer's
    # order list should stop saying "awaiting payment" the instant it is not.
    order = db.query(Order).filter(Order.id == order_id).first()
    if order is not None and order.status == OrderStatus.RECEIVED:
        order.status = OrderStatus.CONFIRMED
        db.commit()

    try:
        auto_assign_baker(db, order_id)
    except HTTPException as e:
        # No baker free is an operations problem, not a payment failure — the
        # money is taken and the admin queue will surface it.
        logger.info("[PAYU] Order %s paid but not assigned yet: %s", order_id, e.detail)
    except Exception as e:
        logger.error("[PAYU] Assignment after payment failed for order %s: %s", order_id, e)


def _announce_settled_order(order_id: int) -> None:
    """
    Tell the customer, the shop and the kitchen — after the response has gone.

    These two used to run inline, before the callback answered. Between them
    they make several WhatsApp calls and assign a baker, which took the
    callback six seconds; PayU's own webhook client gives up at about two and
    a half, so its leg was logged 499 and retried, and the browser leg could
    hang up mid-request too.

    Nothing was ever lost to that, because settlement is committed before this
    runs — but the response has nothing to wait for, so it no longer does.

    Opens its own session on purpose: the request's is closed the moment the
    response is sent, and these would be using it after that.
    """
    from app.db import SessionLocal

    db = SessionLocal()
    try:
        # Order matters: the confirmation reads the order at CONFIRMED, while
        # assignment moves it to ASSIGNED and sends the baker their own copy.
        _confirm_to_customer_and_admin(db, order_id)
        _release_for_production(db, order_id)
    except Exception as e:                       # noqa: BLE001 — the money is already in
        logger.error("[PAYU] Post-settlement announcement failed for order %s: %s", order_id, e)
    finally:
        db.close()


@router.post("/create-order")
def create_payment_order(
    data: PaymentOrderRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Create a PayU payment. Returns params for the frontend to POST to PayU."""
    order = _get_own_order(db, data.order_id, user)

    # Already-paid orders must not be re-opened for payment.
    if order.payment_status == PaymentStatus.PAID:
        raise HTTPException(status_code=400, detail="This order is already paid")

    # Cash on delivery is withdrawn. Refuse plainly; a silent fallthrough to
    # the online path would charge a customer who chose to pay at the door.
    if (data.payment_method or "ONLINE").upper() != "ONLINE":
        raise HTTPException(
            status_code=400,
            detail="Cash on delivery is no longer available. Orders are paid online.",
        )

    # ONLINE without PayU configured.
    if not settings.PAYU_KEY or not settings.PAYU_SALT:
        if not settings.PAYU_ALLOW_DEMO_PAYMENTS:
            # FAIL CLOSED. This branch used to mark the order PAID and return
            # "demo_paid" — so an unconfigured production deploy handed out
            # every cake for free, silently, with no payment ever taken.
            logger.error(
                "[PAYU] Payment requested for order %s but PAYU_KEY/PAYU_SALT are unset "
                "and PAYU_ALLOW_DEMO_PAYMENTS is off. Refusing to simulate payment.",
                order.id,
            )
            raise HTTPException(
                status_code=503,
                detail=(
                    "Online payment is temporarily unavailable. Please try again "
                    "shortly or contact us on WhatsApp."
                ),
            )
        logger.warning("[PAYU] DEMO MODE: simulating payment for order %s", order.id)
        order.payment_method = "ONLINE"
        order.payment_status = PaymentStatus.PAID
        order.payment_id = f"DEMO_{order.id}"
        db.commit()
        _release_for_production(db, order.id)
        return {"status": "demo_paid", "message": "Demo mode — payment simulated as paid"}

    # Reuse the transaction id while a payment is still outstanding.
    #
    # This used to mint a fresh one on every call and overwrite the column, so a
    # customer with checkout open in two tabs had the first tab's id replaced by
    # the second. Completing payment in the first tab then produced a genuine,
    # correctly signed callback carrying the older id - which the identity check
    # above rightly refused. The money was taken and the order stayed PENDING.
    #
    # Reissuing after a FAILED attempt is deliberate: PayU rejects a repeated
    # txnid for a new attempt, so a genuine retry needs a fresh one.
    reusable = (
        order.payment_id
        and str(order.payment_id).startswith(f"CO{order.id}-")
        and order.payment_status == PaymentStatus.PENDING
    )
    txnid = order.payment_id if reusable else f"CO{order.id}-{secrets.token_hex(4)}"
    amount = f"{float(order.total_price):.2f}"
    productinfo = f"Cake O Clock Order {order.id}"
    firstname = (user.name or "Customer").split(" ")[0]
    email = user.email or "orders@cakeoclock.in"
    phone = (user.phone or "").replace("+", "") or "9999999999"

    callback = f"{settings.BACKEND_BASE_URL.rstrip('/')}/payments/payu-callback"

    # Request hash: key|txnid|amount|productinfo|firstname|email|udf1..5|||||| |salt (udf empty)
    # drop_category is deliberately absent — PayU's hash covers only the fields
    # below, so sending it does not change the signature.
    hash_ = _sha512(
        settings.PAYU_KEY, txnid, amount, productinfo, firstname, email,
        "", "", "", "", "", "", "", "", "", "", settings.PAYU_SALT,
    )

    order.payment_method = "ONLINE"
    order.payment_id = txnid
    db.commit()

    return {
        "status": "created",
        "action": PAYU_URL,
        "params": {
            "key": settings.PAYU_KEY,
            "txnid": txnid,
            "amount": amount,
            "productinfo": productinfo,
            "firstname": firstname,
            "email": email,
            "phone": phone,
            "surl": callback,
            "furl": callback,
            "hash": hash_,
            "drop_category": PAYU_DROP_CATEGORIES,
        },
    }


@router.post("/payu-callback")
async def payu_callback(
    request: Request,
    background: BackgroundTasks,
    db: Session = Depends(get_db),
):
    """
    PayU posts the payment result here (browser navigation).

    Everything about this request is attacker-controlled, so each of these is
    checked before a rupee is considered received:
      * PayU must be configured at all (an empty salt makes the hash forgeable
        by anyone, since they would know every input);
      * the reverse hash must match, compared constant-time;
      * the transaction id must be the one WE issued for this order;
      * the amount must equal what the order actually costs;
      * an order already settled is left alone, so repeated callbacks are safe.
    """
    try:
        form = await request.form()
        d = {k: str(v) for k, v in form.items()}
    except ClientDisconnect:
        # The phone hung up before the body finished arriving, so there is no
        # payment result to read and nobody left to redirect. Settlement is
        # not lost: PayU's webhook is a separate request to this same URL and
        # carries the same result.
        logger.warning("[PAYU] Callback body never arrived — client disconnected")
        return JSONResponse(status_code=200,
                            content={"received": False, "reason": "client disconnected"})
    # A webhook may send JSON where the browser redirect sends a form. Falling
    # back keeps one endpoint correct for both.
    if not d:
        try:
            body = await request.json()
            if isinstance(body, dict):
                d = {k: str(v) for k, v in body.items()}
        except Exception:
            d = {}
    status = d.get("status", "")
    txnid = d.get("txnid", "")
    order_id = _order_id_from_txnid(txnid)
    front = _frontend_base()

    # Two kinds of caller reach this one URL, and they want different answers.
    #
    # PayU's surl/furl is a browser navigation: the customer's own browser
    # POSTs here and must be sent somewhere to look at. PayU's webhook is a
    # server calling a server; it wants a 2xx and will keep retrying anything
    # else, so answering a webhook with a 303 makes a settled payment look
    # like a failing endpoint and eventually gets the webhook disabled.
    #
    # Told apart by what the caller says it accepts, which is the honest
    # signal: a browser form POST asks for text/html, a webhook does not.
    wants_html = "text/html" in (request.headers.get("accept") or "").lower()

    def _answer(ok: bool, target: str, reason: str = ""):
        if wants_html:
            return RedirectResponse(url=target, status_code=303)
        return JSONResponse(
            status_code=200,
            content={"received": True, "settled": ok, "order_id": order_id,
                     **({"reason": reason} if reason else {})},
        )

    def _fail(reason: str, **extra):
        logger.warning("[PAYU] Callback rejected (%s) txnid=%s %s", reason, txnid, extra or "")
        # Send them to the order, not back to an empty checkout: the order
        # exists and is payable, so the useful thing is a Retry button next to
        # it. `payment=failed` used to land on /checkout with no explanation at
        # all, which is why a cancelled payment looked like nothing happened.
        target = (f"{front}/orders/{order_id}?placed=1&payment=failed"
                  if order_id else f"{front}/orders?payment=failed")
        # 200 to a webhook even when we reject it: the rejection is our
        # verdict on the payment, not a transport failure, and retrying will
        # not change it.
        return _answer(False, target, reason)

    # Without a salt the reverse hash proves nothing: an attacker knows every
    # input and can compute it themselves.
    if not settings.PAYU_KEY or not settings.PAYU_SALT:
        logger.error("[PAYU] Callback received while PayU is unconfigured — refusing to settle")
        return _fail("payu not configured")

    if not order_id:
        return _fail("unparseable txnid")

    expected = _sha512(
        settings.PAYU_SALT, status,
        "", "", "", "", "", "", "", "", "", "",
        d.get("email", ""), d.get("firstname", ""), d.get("productinfo", ""),
        d.get("amount", ""), txnid, settings.PAYU_KEY,
    )
    if not hmac.compare_digest(d.get("hash", ""), expected):
        return _fail("bad hash", order_id=order_id)

    if status != "success":
        # Record it. Leaving the order PENDING made a declined card
        # indistinguishable from a customer who never reached the gateway at
        # all, and from one still typing their PIN — so the shop could not
        # tell which of them to phone. PAID/FAILED is what this endpoint
        # always claimed to write.
        #
        # The hash is verified above, so this is genuinely PayU speaking. The
        # success path's guards still apply: a settled order is never
        # un-settled, and a dead attempt must not overwrite a live one.
        #
        # FAILED keeps the order chaseable — is_payable() asks whether the
        # money arrived, not whether an attempt is outstanding — and makes the
        # next attempt mint a fresh txnid, which PayU requires.
        dead = _lock_order(db, order_id)
        if dead is None:
            return _fail("unknown order", order_id=order_id)
        if dead.payment_status == PaymentStatus.PAID:
            db.rollback()
            logger.info("[PAYU] Late %s callback for already-paid order %s ignored",
                        status, order_id)
        elif not dead.payment_id or not hmac.compare_digest(dead.payment_id, txnid):
            db.rollback()
            logger.info("[PAYU] Stale %s callback for order %s ignored (txnid %s)",
                        status, order_id, txnid)
        else:
            dead.payment_status = PaymentStatus.FAILED
            db.commit()
        return _fail(f"status={status}", order_id=order_id)

    # Lock the row: PayU can deliver the same callback more than once, and the
    # customer may also be refreshing the return page.
    order = _lock_order(db, order_id)
    if not order:
        return _fail("unknown order", order_id=order_id)

    # Already settled — treat a repeat as success without touching anything.
    if order.payment_status == PaymentStatus.PAID:
        logger.info("[PAYU] Duplicate callback for already-paid order %s ignored", order_id)
        return _answer(True, f"{front}/orders/{order_id}?placed=1")

    # The txnid must be the one this service issued for this order. Kept strict:
    # it is a real barrier against anyone who holds the merchant salt but cannot
    # read the database, and dropping it would trade that away. The reason a
    # legitimate payment used to fall foul of this - a second checkout tab
    # replacing the first tab's txnid - is fixed where it belongs, in
    # create_payment_order, which now reuses the pending txnid instead of
    # minting a new one.
    if not order.payment_id or not hmac.compare_digest(order.payment_id, txnid):
        db.rollback()
        return _fail("txnid does not match the order", order_id=order_id,
                     expected=order.payment_id)

    # And the amount must be what the order actually costs.
    try:
        paid = round(float(d.get("amount", "0")), 2)
    except ValueError:
        db.rollback()
        return _fail("unparseable amount", order_id=order_id)
    owed = round(float(order.total_price or 0), 2)
    if paid != owed:
        db.rollback()
        return _fail("amount mismatch", order_id=order_id, paid=paid, owed=owed)

    order.payment_status = PaymentStatus.PAID
    db.commit()
    logger.info("[PAYU] Order %s settled for %.2f (txnid %s)", order_id, paid, txnid)

    background.add_task(_announce_settled_order, order_id)
    return _answer(True, f"{front}/orders/{order_id}?placed=1")


@router.get("/status/{order_id}")
def payment_status(
    order_id: int,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Check payment status of an order. Own orders only (admins can see any)."""
    order = _get_own_order(db, order_id, user)
    return {
        "order_id": order.id,
        "payment_status": order.payment_status.value,
        "payment_method": order.payment_method,
        "payment_id": order.payment_id,
    }
