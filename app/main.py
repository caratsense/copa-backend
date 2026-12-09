"""
Copa Bakery Backend — Main Application (v2)

New in v2:
- JWT authentication
- CORS configured for frontend
- Admin dashboard APIs
- WebSocket for live updates
- Product image uploads (static file serving)
- Coupon system
- Rate limiting on public endpoints
"""

import asyncio
import os
from contextlib import asynccontextmanager
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from slowapi import _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from slowapi.middleware import SlowAPIMiddleware

from app.config import get_settings
from app.core.broadcast import set_main_loop
from app.core.ratelimit import limiter
from app.core.request_limits import BodySizeLimitMiddleware, MediaHeadersMiddleware
from app.db import Base, engine

# Import all route modules
from app.api.routes.health import router as health_router
from app.api.routes.auth import router as auth_router
from app.api.routes.users import router as users_router
from app.api.routes.products import router as products_router
from app.api.routes.pricing import router as pricing_router
from app.api.routes.orders import router as orders_router
from app.api.routes.admin import router as admin_router
from app.api.routes.dashboard import router as dashboard_router
from app.api.routes.coupons import router as coupons_router
from app.api.routes.uploads import router as uploads_router
from app.api.routes.websocket import router as ws_router
from app.api.routes.delivery import router as delivery_router
from app.api.routes.baker import router as baker_router
from app.api.routes.staff import router as staff_router
from app.api.routes.attendance import router as attendance_router
from app.api.routes.ingredients import router as ingredients_router
from app.api.routes.reviews import router as reviews_router
from app.api.routes.settings import router as settings_router
from app.api.routes.webhook import router as webhook_router
from app.api.routes.menu_sections import router as menu_sections_router
from app.api.routes.ai import router as ai_router
from app.api.routes.addresses import router as addresses_router
from app.api.routes.extras import router as extras_router
from app.api.routes.payments import router as payments_router
from app.api.routes.build_a_cake import router as build_a_cake_router
from app.api.routes.inventory import router as inventory_router
from app.api.routes.materials import router as materials_router

settings = get_settings()

# The interactive docs and the schema behind them are a complete map of the
# API, including every admin route and its parameters. Useful in development;
# in production they only help someone looking for a way in.
_docs = settings.EXPOSE_API_DOCS or not settings.is_production


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Create tables + uploads directory on startup."""
    from sqlalchemy import text
    Base.metadata.create_all(bind=engine)
    with engine.connect() as conn:
        # Each migration in its own try/except so one failure doesn't block the rest
        for stmt in [
            "ALTER TABLE addon_rules ADD COLUMN IF NOT EXISTS stock INTEGER",
            "ALTER TABLE orders ADD COLUMN IF NOT EXISTS payment_method VARCHAR DEFAULT 'ONLINE'",
            "ALTER TABLE orders ADD COLUMN IF NOT EXISTS payment_status VARCHAR DEFAULT 'PENDING'",
            "ALTER TABLE orders ADD COLUMN IF NOT EXISTS payment_id VARCHAR",
            "ALTER TABLE orders ADD COLUMN IF NOT EXISTS delivery_charge DOUBLE PRECISION DEFAULT 0",
            # The rush surcharge, order-level. NOT NULL DEFAULT 0 is safe to
            # add to a populated table: Postgres 11+ fills it in without
            # rewriting, and zero is the truth about every older order.
            "ALTER TABLE orders ADD COLUMN IF NOT EXISTS rush_charge DOUBLE PRECISION NOT NULL DEFAULT 0",
            "ALTER TABLE orders ADD COLUMN IF NOT EXISTS extras_total DOUBLE PRECISION DEFAULT 0",
            "ALTER TABLE orders ADD COLUMN IF NOT EXISTS extras JSONB DEFAULT '[]'::jsonb",
            # How urgent an order is, set by hand on the order page.
            # Nullable with no default, so adding it is inert: an order
            # with nothing set is the order it was before the column
            # existed. It belongs here and not only in
            # scripts/add_order_priority.py because Order.priority is a
            # mapped column, so every SELECT against orders names it --
            # the kitchen queue, the order page, the order read. Shipping
            # the code before anyone ran the script would leave all of
            # them answering 500.
            "ALTER TABLE orders ADD COLUMN IF NOT EXISTS priority VARCHAR(16)",
            # Per-order silence for the customer's automatic messages. Here for
            # the same reason as priority above: Order.messages_muted is a
            # mapped column, so every SELECT against orders names it, and the
            # code reaching production before the column exists would answer
            # 500 to every order query in the shop.
            #
            # NOT NULL DEFAULT FALSE rather than nullable: the question "is
            # this order muted" has no third answer, and an existing order was
            # never muted. Postgres fills the default in without rewriting the
            # table, so this is safe on a live orders table.
            "ALTER TABLE orders ADD COLUMN IF NOT EXISTS messages_muted BOOLEAN NOT NULL DEFAULT FALSE",
            # WhatsApp consent. Defaults to FALSE so existing rows are treated as
            # "no recorded opt-in" — we must not message them until they opt in.
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS whatsapp_opt_in BOOLEAN NOT NULL DEFAULT FALSE",
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS whatsapp_opt_in_at TIMESTAMPTZ",
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS whatsapp_opt_in_source VARCHAR",
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS whatsapp_opt_out_at TIMESTAMPTZ",
            # Which sponge a flavour is made on, for Build a Cake. It must be
            # added here and not only by scripts/setup_build_a_cake.py: the app
            # serves traffic the moment it boots, and every query that touches
            # flavor_rules selects this column — pricing a custom cake, the
            # WhatsApp ordering flow, the admin flavour list. Adding it after
            # the deploy instead of before would leave all three answering 500
            # until someone remembered to run the script. The column is left
            # empty here; the script is still what fills it in.
            "ALTER TABLE flavor_rules ADD COLUMN IF NOT EXISTS sponge VARCHAR",
            # The picture for a design in the Build a Cake carousel.
            "ALTER TABLE design_rules ADD COLUMN IF NOT EXISTS image_url VARCHAR",
            # users.role is a native Postgres enum, so a new member in the
            # Python enum does not exist in the database until this runs.
            # SQLAlchemy stores the member NAME, hence the upper case.
            "ALTER TYPE userrole ADD VALUE IF NOT EXISTS 'STORE_MANAGER'",
            "CREATE INDEX IF NOT EXISTS ix_flavor_rules_sponge ON flavor_rules (sponge)",
            # Stock. Nullable on purpose and left NULL for every existing row:
            # NULL means "not counted", so adding these columns changes nothing
            # about what the shop sells until somebody sets a number. Adding
            # them NOT NULL DEFAULT 0 would have marked the entire catalogue
            # sold out on the first boot after the deploy.
            "ALTER TABLE products ADD COLUMN IF NOT EXISTS stock INTEGER",
            "ALTER TABLE products ADD COLUMN IF NOT EXISTS sold_out BOOLEAN NOT NULL DEFAULT FALSE",
            # The smallest weight a cake is actually baked in. Nullable, so
            # every existing product keeps the shop-wide size list it has
            # today and adding the column changes nothing on its own.
            # Product.min_weight_kg is a mapped column, so it has to exist
            # before the code that names it reaches production.
            "ALTER TABLE products ADD COLUMN IF NOT EXISTS min_weight_kg DOUBLE PRECISION",
            # The picture an image template carries, recorded so the outbox
            # can replay a failed send with it; Meta refuses one without.
            "ALTER TABLE whatsapp_messages ADD COLUMN IF NOT EXISTS header_media_url VARCHAR",
            "ALTER TABLE extras ADD COLUMN IF NOT EXISTS stock INTEGER",
            "ALTER TABLE extras ADD COLUMN IF NOT EXISTS sold_out BOOLEAN NOT NULL DEFAULT FALSE",
            "ALTER TABLE addon_rules ADD COLUMN IF NOT EXISTS sold_out BOOLEAN NOT NULL DEFAULT FALSE",
        ]:
            try:
                conn.execute(text(stmt))
                conn.commit()
            except Exception as e:
                conn.rollback()
                print(f"[Migration] Skipped (already exists?): {e}")
    os.makedirs(settings.UPLOAD_DIR, exist_ok=True)

    # Capture the running loop so sync route handlers can push WebSocket messages.
    set_main_loop(asyncio.get_running_loop())

    if not settings.cors_origins_list:
        print("[WARN] CORS_ORIGINS is empty - browser requests from your frontend will be blocked.")
    if not settings.WHATSAPP_APP_SECRET and settings.WHATSAPP_ENABLED:
        print("[WARN] WHATSAPP_APP_SECRET is not set - incoming webhooks are NOT signature-verified.")

    print(f"{settings.APP_NAME} v2 is starting...")
    print(f"   CORS allow-list: {settings.cors_origins_list}")

    # ── The clock ────────────────────────────────────
    # Two messages fire because time passed rather than because somebody
    # acted: the chase for an order that was never paid for, and the reminder
    # before a collection slot. Nothing in this deployment ran on a schedule —
    # there is a worker in the tree with a daily hook, but the container runs
    # the web server and nothing else and no job is scheduled on the service —
    # so both were impossible however many templates existed.
    #
    # In the web process rather than a second service because it is a query
    # every few minutes against a handful of rows, and because a service that
    # exists only to wake up is a service that can be down without anybody
    # noticing. What makes that safe is that the work is idempotent: whether a
    # reminder has gone is read from the outbox, under a lock on the order, so
    # neither a restart nor a second replica can send anything twice.
    #
    # Off when WhatsApp is off, which is not only tidiness: a send recorded as
    # skipped counts as done, so running this with the switch off would mark
    # every waiting order as chased and they would never be chased for real.
    reminders = None
    if settings.WHATSAPP_ENABLED and settings.WA_REMINDERS_ENABLED:
        reminders = asyncio.create_task(_reminder_loop())
        print(f"   Reminder sweep: every {settings.WA_REMINDER_INTERVAL_MINUTES} min")
    else:
        print("   Reminder sweep: off")

    # ── The watchdog ─────────────────────────────────
    # Something has to notice when this process is up but answering nothing.
    # On 2026-11-26 nothing did, and the shop served no one for eighteen hours
    # while every external signal said the service was healthy. See
    # app/core/watchdog.py: it asks this server a question over loopback and,
    # if it stops getting an answer, ends the process so the platform restarts
    # it. Started last, so the probe target exists before anything watches it.
    from app.core.watchdog import start as _start_watchdog
    _start_watchdog(port=int(os.environ.get("PORT", 8000)))

    yield

    if reminders:
        reminders.cancel()
    print("👋 Shutting down...")


async def _reminder_loop() -> None:
    """
    Sweep for reminders that have come due, for as long as the app is up.

    Sleeps first: a restart loop would otherwise sweep on every boot, and the
    first sweep has nothing to do that the previous one did not already do.

    Each pass runs in a worker thread because the work underneath is blocking
    database and HTTP calls, and the event loop is also serving requests.
    """
    from app.db import SessionLocal
    from app.services.wa_reminders import run_due_reminders

    interval = max(60, settings.WA_REMINDER_INTERVAL_MINUTES * 60)
    while True:
        try:
            await asyncio.sleep(interval)
            await asyncio.to_thread(_sweep_once, SessionLocal, run_due_reminders)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # the sweep must never end the loop
            print(f"[Reminders] Sweep failed: {exc}")


def _sweep_once(session_factory, run) -> None:
    db = session_factory()
    try:
        run(db)
    finally:
        db.close()


app = FastAPI(
    title=settings.APP_NAME,
    description=(
        "Production-ready bakery order management system.\n\n"
        "**Auth:** Register/login → get JWT token → use as Bearer token.\n\n"
        "**Roles:** customer, admin, baker, rider.\n\n"
        "**Admin features:** Dashboard stats, revenue reports, order management, "
        "product/pricing/coupon CRUD, image uploads, live WebSocket updates.\n\n"
        "**Customer features:** Order placement, tracking, history, coupon validation."
    ),
    version="2.0.0",
    lifespan=lifespan,
    docs_url="/docs" if _docs else None,
    redoc_url="/redoc" if _docs else None,
    openapi_url="/openapi.json" if _docs else None,
)

# ─── CORS ─────────────────────────────────────────────
# Explicit allow-list from CORS_ORIGINS, plus an optional regex for preview
# deploys. allow_credentials is False because auth travels in the
# Authorization header, not cookies — and "*" + credentials is rejected by
# browsers anyway.
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins_list,
    allow_origin_regex=settings.CORS_ORIGIN_REGEX or None,
    allow_credentials=False,
    allow_methods=["GET", "POST", "PATCH", "PUT", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type"],
)

# ─── RATE LIMITING ────────────────────────────────────
# Without the exception handler, a tripped limit surfaces as a 500 instead of a 429.
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)
app.add_middleware(SlowAPIMiddleware)

# ─── REQUEST HARDENING ────────────────────────────────
# Uploads are parsed (and spooled to disk) before any handler can look at their
# size, and one of the upload routes is open to the public. Cap the body first.
app.add_middleware(BodySizeLimitMiddleware, max_bytes=(settings.MAX_UPLOAD_MB + 1) * 1024 * 1024)
app.add_middleware(MediaHeadersMiddleware)

# ─── STATIC FILES (uploaded images) ──────────────────
# StaticFiles types a file from the OS mimetypes table, which has no entry for
# webp on the slim Python image (guess_type returns None) — so an uploaded
# .webp went out as text/plain. The browser used to sniff past that and show it
# anyway; the nosniff header added above correctly forbids that, which means
# the type has to be right at the source. Register it (and avif, next in line)
# before the mount. The client uploads webp product photos, so without this the
# first one silently fails to render.
import mimetypes
mimetypes.add_type("image/webp", ".webp")
mimetypes.add_type("image/avif", ".avif")

os.makedirs(settings.UPLOAD_DIR, exist_ok=True)
app.mount("/media", StaticFiles(directory=settings.UPLOAD_DIR), name="media")

# ─── REGISTER ROUTES ──────────────────────────────────
app.include_router(health_router)
app.include_router(auth_router)
app.include_router(users_router)
app.include_router(products_router)
app.include_router(pricing_router)
app.include_router(orders_router)
app.include_router(admin_router)
app.include_router(dashboard_router)
app.include_router(coupons_router)
app.include_router(uploads_router)
app.include_router(ws_router)
app.include_router(delivery_router)
app.include_router(baker_router)
app.include_router(staff_router)
app.include_router(attendance_router)
app.include_router(ingredients_router)
app.include_router(reviews_router)
app.include_router(settings_router)
app.include_router(webhook_router)
app.include_router(menu_sections_router)
app.include_router(ai_router)
app.include_router(addresses_router)
app.include_router(extras_router)
app.include_router(payments_router)
app.include_router(build_a_cake_router)
app.include_router(inventory_router)
app.include_router(materials_router)


@app.get("/health")
def health():
    return {"status": "ok"}


@app.get("/", tags=["Root"])
def root():
    return {
        "app": settings.APP_NAME,
        "version": "3.0.0",
        "docs": "/docs" if _docs else None,
        "health": "/health",
    }
