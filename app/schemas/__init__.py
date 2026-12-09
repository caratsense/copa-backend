"""
Pydantic schemas for request/response validation.
Organized by domain — add new schemas at the bottom of each section.
"""

from __future__ import annotations
from datetime import date as _date, datetime
from typing import Annotated, Literal, Optional
from fastapi import HTTPException
from pydantic import BaseModel, BeforeValidator, Field, model_validator

from app.core.email import normalize_email
from app.core.phone import normalize_phone
from app.core.uploads import REFERENCE_URL_PATTERN


def _as_value_error(fn):
    """
    Run one of the core normalisers inside a pydantic validator.

    The normalisers raise HTTPException because they are also called directly
    from routes. Inside a validator that would escape as a bare 422 with no
    field attached; re-raising as ValueError lets pydantic report which field
    was wrong, in the same shape as every other validation error, while keeping
    the normaliser's wording.
    """
    def run(value):
        try:
            return fn(value)
        except HTTPException as exc:  # pragma: no cover - re-raised below
            raise ValueError(exc.detail) from None
    return run


# An Indian mobile number, stored as +91XXXXXXXXXX. Ten digits starting 6-9,
# accepting the +91 / 91 / 0 prefixes people actually type. Rejecting at the
# edge means no route has to wonder whether its phone is trustworthy.
IndianPhone = Annotated[str, BeforeValidator(_as_value_error(normalize_phone))]

# An optional email: blank or absent becomes None, anything else must be a
# plausible address. Trimmed, because a trailing space from a paste is not a
# different address.
OptionalEmail = Annotated[
    Optional[str], BeforeValidator(_as_value_error(normalize_email))
]


# The youngest someone may be and hold an account of their own, and the oldest
# anyone plausibly is. The birthday is optional — it is there so the bakery can
# send a birthday offer — but when it is given it has to be a real one.
MIN_SIGNUP_AGE = 13
_MAX_PLAUSIBLE_AGE = 120


def _validate_dob(value):
    """
    A date of birth that could belong to a person.

    The browser's `max` attribute only constrains the date picker, so a typed
    or pasted value reached the API untouched and a customer was registered
    with a birthday five days earlier. Checked here as well as in the form,
    because the form is not the only way in.
    """
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        born = _date.fromisoformat(text)
    except ValueError:
        raise ValueError("Enter the date of birth as YYYY-MM-DD.") from None

    today = _date.today()
    if born > today:
        raise ValueError("A date of birth cannot be in the future.")

    age = today.year - born.year - ((today.month, today.day) < (born.month, born.day))
    if age < MIN_SIGNUP_AGE:
        raise ValueError(
            f"You need to be at least {MIN_SIGNUP_AGE} to have an account."
        )
    if age > _MAX_PLAUSIBLE_AGE:
        raise ValueError("Please check the year of birth.")
    return text


# A real birthday, or nothing at all.
OptionalDOB = Annotated[Optional[str], BeforeValidator(_validate_dob)]


# A person's name: not blank, not a paragraph. Trimmed, because a name is not
# different for having been pasted with a space on the end.
def _validate_name(value):
    text = str(value or "").strip()
    if len(text) < 2:
        raise ValueError("Enter your name.")
    if len(text) > 80:
        raise ValueError("That name is too long.")
    return text


PersonName = Annotated[str, BeforeValidator(_validate_name)]


# ─── AUTH ─────────────────────────────────────────────

class RegisterRequest(BaseModel):
    name: PersonName
    phone: IndianPhone
    # Short passwords were accepted by the API even though the form asked for
    # six characters, so anything that did not go through the form could use
    # one character.
    password: str = Field(min_length=6, max_length=128)
    email: OptionalEmail = None
    date_of_birth: OptionalDOB = None  # "YYYY-MM-DD"
    role: str = "customer"
    # WhatsApp order updates. Must be an explicit, unticked-by-default choice —
    # WhatsApp policy does not accept implied consent, and we must be able to
    # show when/how it was given.
    whatsapp_opt_in: bool = False

class LoginRequest(BaseModel):
    phone: IndianPhone
    password: str
    device_fingerprint: Optional[str] = None   # for trusted device check

class LoginResponse(BaseModel):
    """Step 1 response — either full token (trusted device) or OTP required."""
    requires_otp: bool
    temp_token: Optional[str] = None           # temporary token for OTP step
    access_token: Optional[str] = None         # full JWT (if OTP skipped)
    token_type: str = "bearer"
    user: Optional[UserRead] = None
    message: str = ""

class OTPVerifyRequest(BaseModel):
    temp_token: str
    otp: str
    device_fingerprint: Optional[str] = None   # to save as trusted after verify

class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    user: UserRead = None  # forward ref, resolved below


# ─── USERS ────────────────────────────────────────────

class UserCreate(BaseModel):
    name: str
    phone: str
    email: Optional[str] = None
    role: str = "customer"

class UserRead(BaseModel):
    id: int
    name: str
    phone: str
    email: Optional[str]
    role: str
    is_active: bool = True
    on_duty: bool = True
    # Whether we are allowed to send this person WhatsApp order updates.
    #
    # It was captured at registration and then never read back by anything, so
    # a customer who left the box unticked was unreachable for good and had no
    # way of finding out: their order was placed, every notification was
    # skipped, and neither they nor the shop was told. Exposing it is what
    # makes that state visible and recoverable.
    whatsapp_opt_in: bool = False
    created_at: datetime

    class Config:
        from_attributes = True

# Staff management (admin creates baker/rider)
class StaffCreate(BaseModel):
    name: str
    phone: str
    password: str
    email: Optional[str] = None
    # "baker" | "rider" | "store_manager". Checked against
    # staff.STAFF_ROLE_VALUES at the route, so there is one list and the
    # error message can name it.
    role: str

class StaffUpdate(BaseModel):
    """Correct a staff member's details. Every field optional — send only what changes."""
    name: Optional[str] = None
    phone: Optional[str] = None
    email: Optional[str] = None

class StaffRead(BaseModel):
    id: int
    name: str
    phone: str
    email: Optional[str]
    role: str
    is_active: bool
    on_duty: bool
    # When this shift started. None means they are not in. `on_duty` alone was
    # a boolean with no time attached, so the staff screen could say "On duty"
    # and nothing more — there was no answer to "since when?".
    clocked_in_at: Optional[datetime] = None
    hours_today: float = 0.0
    active_order_count: int = 0
    class Config:
        from_attributes = True


# ─── ATTENDANCE ──────────────────────────────────────

class AttendanceRead(BaseModel):
    """One person's own clock: am I in, since when, how long today."""
    user_id: int
    name: str
    role: str
    on_duty: bool
    clocked_in_at: Optional[datetime] = None
    hours_today: float = 0.0


class RosterEntry(BaseModel):
    """A line on the admin's present/absent board."""
    user_id: int
    name: str
    role: str
    is_active: bool
    # Whether there is a shift open. Normally equal to on_duty — both are
    # written together — and carried separately anyway, so that if they ever
    # do come apart the screen shows it rather than hiding it behind one of
    # them.
    present: bool
    on_duty: bool
    clocked_in_at: Optional[datetime] = None
    # When they last clocked out, for the people who are not here.
    last_seen_at: Optional[datetime] = None
    hours_today: float = 0.0

class DutyToggle(BaseModel):
    on_duty: bool

class TransferRequest(BaseModel):
    to_baker_id: int

# Resolve forward ref
TokenResponse.model_rebuild()


# ─── PRODUCTS ─────────────────────────────────────────

# How to read `base_price`. "kg" means it is a per-kg price and the chosen
# SizeRule multiplies it; "fixed" means it is the price of the thing and no
# size applies. Constrained here rather than in the column so a typo is a 422
# at the edge instead of a product that silently prices the wrong way.
PricingUnit = Literal["kg", "fixed"]

class ProductCreate(BaseModel):
    name: str
    category: str
    description: Optional[str] = None
    base_price: float
    is_customizable: bool = True
    is_available: bool = True
    tags: list[str] = Field(default_factory=list)
    pricing_unit: PricingUnit = "kg"
    # Which menu section the product belongs to. None means unassigned, which
    # the public menu shows in its trailing "Other Cakes" bucket. Both columns
    # already existed; they were simply unreachable through this schema, so a
    # section_id sent by the admin form was silently dropped and every product
    # created through the API landed at sort_order 0.
    section_id: Optional[int] = None
    # Defaults to 0 rather than None: the column is nullable with a Python-side
    # default, and an explicit None would be written as NULL. The public menu
    # sorts products by this value, and NULL is not comparable to an int.
    sort_order: int = 0
    # The smallest weight this cake is made in, in kg. None means no floor,
    # which is the ordinary case. Only meaningful for a per-kg product that
    # uses the shop-wide size list; a product with its own options already
    # states exactly which sizes it comes in.
    min_weight_kg: Optional[float] = None

class ProductUpdate(BaseModel):
    name: Optional[str] = None
    category: Optional[str] = None
    description: Optional[str] = None
    base_price: Optional[float] = None
    is_customizable: Optional[bool] = None
    is_available: Optional[bool] = None
    tags: Optional[list[str]] = None
    pricing_unit: Optional[PricingUnit] = None
    # Sending section_id explicitly as null unassigns the product, which is the
    # same thing POST /admin/sections/assign-product does with a null section.
    section_id: Optional[int] = None
    sort_order: Optional[int] = None
    # Sending this explicitly as null clears the floor, putting the product
    # back on the full shop-wide size list.
    min_weight_kg: Optional[float] = None

class ProductOptionBase(BaseModel):
    """
    One size/shape a product is sold in.

    Exactly one of `price` and `multiplier`: `multiplier` scales the product's
    per-kg base_price, `price` replaces it outright. Enforced here so an option
    that means nothing cannot be stored.
    """
    label: str = Field(min_length=1, max_length=60)
    price: Optional[float] = Field(default=None, ge=0)
    multiplier: Optional[float] = Field(default=None, gt=0)
    sort_order: int = 0
    is_active: bool = True

    @model_validator(mode="after")
    def _exactly_one_pricing_rule(self):
        if (self.price is None) == (self.multiplier is None):
            raise ValueError(
                "set exactly one of price (the option costs this) or multiplier "
                "(the option costs base_price x this)"
            )
        return self

class ProductOptionCreate(ProductOptionBase):
    pass

class ProductOptionUpdate(BaseModel):
    label: Optional[str] = Field(default=None, min_length=1, max_length=60)
    price: Optional[float] = Field(default=None, ge=0)
    multiplier: Optional[float] = Field(default=None, gt=0)
    sort_order: Optional[int] = None
    is_active: Optional[bool] = None

class ProductOptionRead(BaseModel):
    id: int
    label: str
    price: Optional[float]
    multiplier: Optional[float]
    sort_order: int
    is_active: bool
    class Config:
        from_attributes = True

class ProductRead(BaseModel):
    id: int
    name: str
    category: str
    description: Optional[str]
    base_price: float
    is_customizable: bool
    is_available: bool
    image_url: Optional[str]
    tags: list[str] = Field(default_factory=list)
    pricing_unit: str
    # True when base_price is a stand-in, not a price the client has given.
    # Such a product is shown in the catalogue so the menu can be reviewed, but
    # is_available is false, so it cannot be ordered. Clients should render it
    # as unpriced rather than showing base_price as a real figure.
    is_placeholder: bool = False
    # True for the base and premium rows Build a Cake quotes from. They are
    # prices rather than cakes, so they are left out of the catalogue unless a
    # caller asks for them, and a client that does ask should show them as what
    # they are rather than as something to add to a cart.
    is_pricing_row: bool = False
    section_id: Optional[int] = None
    sort_order: int = 0
    # Empty for a product that uses the global sizes (or none at all). When it
    # is non-empty these are the ONLY sizes this product can be ordered in, and
    # the client must not offer the global size list for it.
    options: list[ProductOptionRead] = Field(default_factory=list)
    # The smallest weight this cake is baked in, in kg, or None for no floor.
    # A client offering the shop-wide size list for a per-kg product must drop
    # every size below this, or it will sell a cake the kitchen cannot make.
    min_weight_kg: Optional[float] = None
    # ── Stock ──
    # `stock` is None for anything not counted, which is most of a made-to-order
    # catalogue. `sold_out` is the switch for the things that have no count.
    # `is_sold_out` is the one a client should render: it is true from either
    # route, so a page that reads it cannot show a cake as orderable because it
    # happened to check the wrong field. None of these is `is_available`, which
    # means "not on the menu at all".
    stock: Optional[int] = None
    sold_out: bool = False
    is_sold_out: bool = False
    created_at: datetime

    class Config:
        from_attributes = True


# ─── BUILD A CAKE ─────────────────────────────────────

# The sponge is chosen first and carries no price of its own: what it selects
# is which base product the cake is priced from, and which flavours are on
# offer. Constrained so a typo cannot silently return an empty flavour list.
Sponge = Literal["vanilla", "chocolate"]

class SpongeRead(BaseModel):
    """One sponge choice, and the product its price comes from."""
    sponge: str
    label: str
    product_id: int
    # Per kg. Shown for context; the authoritative figure comes from
    # POST /pricing/calculate once a size is chosen.
    base_price: float

class BuildFlavorRead(BaseModel):
    id: int
    name: str
    extra_cost: float
    sponge: Optional[str]
    class Config:
        from_attributes = True

class BuildSizeRead(BaseModel):
    id: int
    name: str
    multiplier: float
    class Config:
        from_attributes = True

class BuildOptionsRead(BaseModel):
    """Everything the builder needs to render its choices in one call."""
    sponges: list[SpongeRead]
    # Every flavour, each carrying its sponge, so the client filters without a
    # second request and without guessing from the name.
    flavors: list[BuildFlavorRead]
    sizes: list[BuildSizeRead]
    designs: list[DesignRuleRead]
    addons: list[AddonRuleRead]
    rush: list[RushRuleRead]
    # Above this, a cake is a Contact Us request rather than a checkout.
    max_orderable_kg: float

class CakeEnquiryCreate(BaseModel):
    contact_name: str = Field(min_length=1, max_length=120)
    contact_phone: IndianPhone
    sponge: Optional[Sponge] = None
    flavor: Optional[str] = Field(default=None, max_length=120)
    # Free text on purpose: "4.5kg", "two tiers", "shaped like a football".
    # An enquiry exists precisely because the request did not fit the options.
    requested_size: Optional[str] = Field(default=None, max_length=120)
    details: Optional[str] = Field(default=None, max_length=2000)

class EnquiryImageRead(BaseModel):
    """
    The answer to an anonymous picture upload: where the picture went, and
    nothing else. The enquiry itself carries a name, a phone number and what
    the customer asked for, which is not something an unauthenticated caller
    holding only a guessable id should be handed back.
    """
    reference_image_url: str


class DesignReferenceRead(BaseModel):
    """
    Where a staged design reference went. The URL is the whole answer — it is
    what the cart carries and what order creation claims onto the order.
    """
    url: str

class CakeEnquiryRead(BaseModel):
    id: int
    contact_name: str
    contact_phone: str
    sponge: Optional[str]
    flavor: Optional[str]
    requested_size: Optional[str]
    details: Optional[str]
    reference_image_url: Optional[str]
    is_handled: bool
    created_at: datetime
    class Config:
        from_attributes = True


# ─── PRICING RULES ────────────────────────────────────

class SizeRuleCreate(BaseModel):
    name: str
    multiplier: float = 1.0

class SizeRuleRead(BaseModel):
    id: int
    name: str
    multiplier: float
    is_active: bool
    class Config:
        from_attributes = True

class FlavorRuleCreate(BaseModel):
    name: str
    extra_cost: float = 0.0

class FlavorRuleRead(BaseModel):
    id: int
    name: str
    extra_cost: float
    is_active: bool
    class Config:
        from_attributes = True

class DesignRuleCreate(BaseModel):
    name: str
    cost: float = 0.0
    # Optional, so every existing admin call and test keeps working unchanged.
    image_url: Optional[str] = None

class DesignRuleRead(BaseModel):
    id: int
    name: str
    cost: float
    image_url: Optional[str] = None
    is_active: bool
    class Config:
        from_attributes = True

class AddonRuleCreate(BaseModel):
    name: str
    cost: float = 0.0
    stock: Optional[int] = None

class AddonRuleRead(BaseModel):
    id: int
    name: str
    cost: float
    stock: Optional[int] = None
    # Marked out by hand, and the answer a client should act on. Build a Cake
    # reads this list and used to offer a topper whose count had reached zero,
    # because /build-a-cake/options filters on is_active and nothing else.
    sold_out: bool = False
    is_sold_out: bool = False
    is_active: bool
    class Config:
        from_attributes = True

class RushRuleCreate(BaseModel):
    name: str
    cost: float = 0.0

class RushRuleRead(BaseModel):
    id: int
    name: str
    cost: float
    is_active: bool
    class Config:
        from_attributes = True


# ─── DELIVERY ZONES ──────────────────────────────────

class DeliveryZoneCreate(BaseModel):
    area_name: str
    charge: float = 0.0
    estimated_time: int = 60

    @model_validator(mode="after")
    def _charge_clears_the_floor(self):
        """
        A paid zone may not be priced below the standard minimum.

        The price list is now standardised around a floor, and the floor has to
        be enforced where zones are written rather than where they are read.
        Coercing on read would show one number in the checkout dropdown — which
        is populated from these same rows — and charge another.

        Zero is left alone on purpose: that is the self-pickup row, which is not
        a delivery and is filtered out of the area list at checkout.
        """
        from app.services.pricing_engine import MIN_DELIVERY_CHARGE

        if 0 < self.charge < MIN_DELIVERY_CHARGE:
            raise ValueError(
                f"Delivery is a minimum of ₹{MIN_DELIVERY_CHARGE:g}. "
                f"Set ₹{MIN_DELIVERY_CHARGE:g} or more, or 0 for self pickup."
            )
        return self

class DeliveryZoneRead(BaseModel):
    id: int
    area_name: str
    charge: float
    estimated_time: int
    is_active: bool
    class Config:
        from_attributes = True


# ─── COUPONS ─────────────────────────────────────────

class CouponCreate(BaseModel):
    code: str
    discount_type: str = "flat"       # "flat" | "percentage"
    discount_value: float
    min_order_value: float = 0.0
    max_discount: Optional[float] = None
    max_uses: Optional[int] = None
    expires_at: Optional[datetime] = None

class CouponUpdate(BaseModel):
    """Correct a coupon in place. Every field optional - send only what changes.

    `code` and `used_count` are deliberately absent: the code is what customers
    have already been given, and the redemption count is a fact, not a setting.
    """
    discount_type: Optional[str] = None
    discount_value: Optional[float] = None
    min_order_value: Optional[float] = None
    max_discount: Optional[float] = None
    max_uses: Optional[int] = None
    expires_at: Optional[datetime] = None

class CouponRead(BaseModel):
    id: int
    code: str
    discount_type: str
    discount_value: float
    min_order_value: float
    max_discount: Optional[float]
    max_uses: Optional[int]
    used_count: int
    is_active: bool
    expires_at: Optional[datetime]
    created_at: datetime
    class Config:
        from_attributes = True

class CouponApplyRequest(BaseModel):
    code: str
    order_total: float

class CouponApplyResponse(BaseModel):
    valid: bool
    discount: float = 0.0
    message: str = ""


# ─── PRICING CALCULATOR ──────────────────────────────

class ItemCustomization(BaseModel):
    # Defaults are blank, meaning "not selected", which the pricing engine
    # charges nothing for. They used to read "vanilla"/"basic"/"standard" —
    # names matching no seeded rule, so they already priced at zero while
    # looking like real selections. Blank is the honest spelling of that, and it
    # lets the engine reject genuinely unknown names without rejecting defaults.
    size: str = ""
    flavor: str = ""
    design: str = ""
    addons: list[str] = Field(default_factory=list)
    rush: str = ""
    # What to write on this cake. It belongs to the line, not the order: an
    # order of three cakes for three people has three messages, and the one
    # box at checkout could only carry one. It reaches the baker through the
    # customization snapshot on the order item, and costs nothing, so the
    # pricing engine ignores it.
    message: str = Field(default="", max_length=60)
    # The picture of what the customer wants, staged by POST
    # /uploads/design-reference before this order existed and claimed onto it
    # at creation (see order_service._attach_design_reference).
    #
    # A URL and not a file because the two things happen minutes apart, on
    # different pages, with a payment gateway in between. It is held to the
    # exact shape this app writes — 32 hex characters, one of three extensions
    # — so the only thing that can be claimed is a file we made ourselves:
    # nothing else on disk, no path climbing out of UPLOAD_DIR, and no URL
    # somewhere off the internet being passed off as a reference.
    #
    # Its ancestor was `message`, which is the text piped onto the cake. A
    # reference called "cake.jpg" therefore asked the baker to write "Design
    # reference supplied: cake.jpg" in icing, and one off a phone ran past the
    # 60-character limit above and made the order unplaceable. Picture and
    # icing are not the same field.
    reference_url: Optional[str] = Field(
        default=None, max_length=120, pattern=REFERENCE_URL_PATTERN,
    )

class PricingRequest(BaseModel):
    product_id: int
    quantity: int = Field(default=1, ge=1, le=100)
    customization: ItemCustomization = Field(default_factory=ItemCustomization)
    delivery_zone: Optional[str] = None

class PriceBreakdown(BaseModel):
    base_price: float
    # Which ProductOption was bought, when the product has its own sizes.
    # Snapshotted onto the order line, so "500g loaf" and "1kg round" stay
    # distinguishable in the order history long after the option is edited.
    option_label: str = ""
    size_multiplier: float
    size_adjusted: float
    flavor_cost: float
    design_cost: float
    addon_cost: float
    addon_details: dict[str, float] = Field(default_factory=dict)
    rush_cost: float
    delivery_charge: float
    item_total: float
    quantity: int
    line_total: float

class PricingResponse(BaseModel):
    breakdown: PriceBreakdown
    total: float


# ─── ORDERS ───────────────────────────────────────────

class OrderItemCreate(BaseModel):
    product_id: int
    # Zero produced a free line; negative produced a negative total and pushed
    # addon stock back up.
    quantity: int = Field(default=1, ge=1, le=100)
    customization: ItemCustomization = Field(default_factory=ItemCustomization)

class OrderCreate(BaseModel):
    user_id: Optional[int] = None
    # An order with no lines was accepted, auto-assigned to a baker and burned
    # a coupon redemption for nothing.
    items: list[OrderItemCreate] = Field(min_length=1)
    # DELIVERY or PICKUP. Said outright rather than inferred from a missing
    # address, which is how self pickup used to be expressed and why it was
    # indistinguishable from a delivery that lost its address.
    fulfilment: Literal["DELIVERY", "PICKUP"] = "DELIVERY"
    delivery_address: Optional[str] = None
    delivery_time: Optional[datetime] = None
    delivery_zone: Optional[str] = None
    # IDs from GET /extras — priced server-side, never trusted from the client.
    extras: list[int] = Field(default_factory=list)
    coupon_code: Optional[str] = None
    notes: Optional[str] = None

class OrderItemRead(BaseModel):
    id: int
    product_id: int
    # What the cake actually is. The product-detail page used to smuggle this
    # into customization.flavor, which made every staff screen depend on a value
    # the pricing engine reads as a flavour rule. Exposed properly here instead,
    # so the flavour field can mean only "a FlavorRule the customer chose".
    # Populated from OrderItem.product_name (see app/models/order_item.py).
    product_name: Optional[str] = None
    # The catalogue photograph of that cake. On OrderItemRead rather than on one
    # screen's own fetch, because every screen that lists an order needs it: the
    # person making the cake, the person checking it off, and the customer
    # confirming it is the one they chose. Both read schemas take their items
    # from here, so the customer's tracking page gets it too.
    # Populated from OrderItem.product_image (see app/models/order_item.py).
    product_image: Optional[str] = None
    quantity: int
    customization: dict
    price: float
    price_breakdown: dict
    class Config:
        from_attributes = True

class OrderAttachmentRead(BaseModel):
    """One entry in an order's brief: a picture, a voice note, or words."""
    id: int
    order_id: int
    kind: str                                # "photo" | "voice" | "note"
    file_url: Optional[str] = None
    body: Optional[str] = None
    duration_seconds: Optional[int] = None
    # Exposed so a staff screen can tell "mine" from "theirs" and draw the
    # Remove button only where the server would actually allow it. Safe here
    # and not elsewhere: every route that returns this requires admin or the
    # order's own baker.
    author_id: Optional[int] = None
    author_name: Optional[str] = None
    author_role: Optional[str] = None
    created_at: datetime
    class Config:
        from_attributes = True


class OrderNoteCreate(BaseModel):
    # A blank comment is not a comment. Stripped and length-checked here so an
    # accidental Enter on an empty box cannot put an empty bubble in front of
    # the baker.
    body: Annotated[str, Field(min_length=1, max_length=2000)]


class OrderRead(BaseModel):
    id: int
    user_id: int
    customer_name: Optional[str] = None
    customer_phone: Optional[str] = None
    # Whether this customer will actually receive the WhatsApp updates the
    # pipeline sends. False means every notification for this order is skipped
    # for want of consent, and the only way the shop will reach them is the
    # phone. None means it was not resolved, which is not the same thing - the
    # screens must only warn on an explicit False.
    customer_wa_opt_in: Optional[bool] = None
    status: str
    subtotal: float
    delivery_charge: float = 0.0
    rush_charge: float = 0.0
    extras_total: float = 0.0
    extras: list[dict] = Field(default_factory=list)
    discount: float
    total_price: float
    coupon_code: Optional[str]
    fulfilment: str = "DELIVERY"
    delivery_address: Optional[str]
    delivery_time: Optional[datetime]
    # When the cake has to be OFF the bench, which is not when it is due at the
    # door. The baker's screen showed him the delivery time and left him to do
    # the subtraction, so an 8 PM cake read as an 8 PM deadline and the hour it
    # takes to get there came out of nowhere.
    #
    # Derived, never stored: see ready_by() in app/services/order_service.py.
    # Deliberately NOT on OrderTrackingRead — this is the kitchen's deadline,
    # and showing a customer an earlier time than the one they booked would
    # only read as the order being late.
    ready_by: Optional[datetime] = None
    delivery_zone_id: Optional[int]
    payment_status: str
    payment_method: Optional[str] = "ONLINE"
    # The photographs the pipeline now insists on, so every screen that shows
    # an order can show whether it has been seen and by whom.
    proof_image: Optional[str] = None
    proof_verified_at: Optional[datetime] = None
    handover_image: Optional[str] = None
    assigned_baker_id: Optional[int]
    assigned_rider_id: Optional[int]
    baker_name: Optional[str] = None
    rider_name: Optional[str] = None
    notes: Optional[str]
    # Deliberately NOT on OrderTrackingRead: how the shop ranks its own work
    # is not something to show the customer, and "RUSH" on their order page
    # would read as a promise nobody made.
    priority: Optional[str] = None
    # Also deliberately NOT on OrderTrackingRead. The customer of a muted
    # order should see an ordinary order page; telling them the shop has
    # stopped messaging them about it is both alarming and useless to them.
    messages_muted: bool = False
    items: list[OrderItemRead] = []
    # Reference pictures, written instructions and voice notes left for whoever
    # is making this cake. Oldest first.
    attachments: list[OrderAttachmentRead] = []
    created_at: datetime
    updated_at: datetime

    class Config:
        from_attributes = True

    @classmethod
    def from_order(cls, order):
        """Build from ORM order with baker/rider names resolved."""
        from app.services.order_service import ready_by

        data = {c.key: getattr(order, c.key) for c in order.__table__.columns}
        data["items"] = order.items
        data["attachments"] = order.attachments
        data["baker_name"] = order.baker.name if order.baker else None
        data["rider_name"] = order.rider.name if order.rider else None
        data["customer_wa_opt_in"] = order.user.whatsapp_opt_in if order.user else None
        # Both read paths have to set this or one of them silently serves None.
        # The other is _enrich_order, which is what the ORM-returning routes
        # use; this one is for the routes that build the schema by hand.
        data["ready_by"] = ready_by(order)
        data["status"] = order.status.value if hasattr(order.status, 'value') else order.status
        data["payment_status"] = order.payment_status.value if hasattr(order.payment_status, 'value') else order.payment_status
        return cls(**data)

def _extras_without_prices(value):
    """
    An order's extras snapshot with the money taken out.

    Stored as [{"id", "name", "price"}]. Anything that is not a list of dicts
    is handed back untouched for the schema itself to reject — a validator is
    the wrong place to decide that the shape is wrong.
    """
    if not isinstance(value, list):
        return value
    out = []
    for extra in value:
        if isinstance(extra, dict):
            out.append({k: v for k, v in extra.items() if k in ("id", "name", "quantity")})
        else:
            out.append(extra)
    return out


KitchenExtras = Annotated[list[dict], BeforeValidator(_extras_without_prices)]


class OrderItemBakerRead(BaseModel):
    """One cake as the kitchen needs it: no price, no breakdown."""
    id: int
    product_id: int
    product_name: Optional[str] = None
    product_image: Optional[str] = None
    quantity: int
    # Size, flavour, design, add-ons, the message to pipe on, and the URL of
    # the customer's reference picture. No money has ever been in here - the
    # pricing engine reads this, it does not write to it.
    customization: dict

    class Config:
        from_attributes = True


class OrderBakerRead(BaseModel):
    """
    An order as whoever bakes it should see it.

    Every money field of OrderRead is absent rather than zeroed: a baker's
    screen has no business carrying the total, the discount, the coupon or the
    per-line price, and the kitchen's copy of an order used to be the full
    admin payload with the prices simply not drawn. Anybody reading the
    network tab, or writing the next screen off this endpoint, got them.

    Absent and not blanked, deliberately. A `total_price: 0.0` is a number
    that can be rendered, summed and believed; a field that is not there
    cannot be shown by accident.

    What stays is what the cake needs: who it is for, when it has to be off
    the bench, what to make, what was asked for in writing, and the pictures.
    `payment_status` stays too - it is a workflow state the pipeline gates on,
    not an amount - and so does the customer's name and phone, because the
    person making a wedding cake sometimes has to ring them.
    """
    id: int
    user_id: int
    customer_name: Optional[str] = None
    customer_phone: Optional[str] = None
    status: str
    fulfilment: str = "DELIVERY"
    delivery_address: Optional[str] = None
    delivery_time: Optional[datetime] = None
    # The kitchen's own deadline — delivery time minus the run to the door.
    ready_by: Optional[datetime] = None
    payment_status: str
    proof_image: Optional[str] = None
    proof_verified_at: Optional[datetime] = None
    assigned_baker_id: Optional[int] = None
    baker_name: Optional[str] = None
    notes: Optional[str] = None
    priority: Optional[str] = None
    # Name and quantity only. The stored snapshot is {"id", "name", "price"} —
    # the baker needs to know a candle goes in the box, not what it sold for.
    # A dict is not filtered the way a declared field is, so the price has to
    # be taken out on the way through.
    extras: KitchenExtras = Field(default_factory=list)
    items: list[OrderItemBakerRead] = []
    # The reference pictures, written instructions and voice notes. This is
    # half the point of the screen.
    attachments: list[OrderAttachmentRead] = []
    created_at: datetime
    updated_at: datetime

    # Read straight off the ORM order, like OrderRead. customer_name,
    # customer_phone, baker_name and ready_by are not columns — they are the
    # dynamic attributes _enrich_order hangs on the order, so any route using
    # this schema has to call it first, exactly as the OrderRead routes do.
    class Config:
        from_attributes = True


class StatusUpdate(BaseModel):
    status: str
    # Why, for transitions where "what happened" is the useful part - a failed
    # delivery above all. Recorded on the order's event timeline.
    reason: Optional[str] = None
    # Sending a cake back to the baker at quality check. Drives the
    # order_rework WhatsApp template, which distinguishes "redo this" from the
    # baker simply starting work. Only the WhatsApp REJECT command could reach
    # this flag, so rejecting from the web admin told the baker nothing at all.
    rework: bool = False

class PaymentUpdate(BaseModel):
    payment_status: str   # "PAID" | "REFUNDED"

class PriorityUpdate(BaseModel):
    """How urgent this order is. None clears it back to ordinary."""
    priority: Optional[str] = None


class MuteUpdate(BaseModel):
    """Whether this order's automatic messages reach the customer."""
    muted: bool


class ReminderSent(BaseModel):
    """
    What came of asking for a payment reminder to be sent.

    `sent` false is not an error — a customer with no opt-in, or an order
    somebody has muted, is a reason the admin needs to read rather than a
    failure to retry. `detail` is written to be shown as it is.
    """
    sent: bool
    detail: str


# ─── ORDER TRACKING (CUSTOMER VIEW) ──────────────────

class OrderTrackingRead(BaseModel):
    """Lightweight order view for customers — no internal fields."""
    id: int
    status: str
    subtotal: float = 0.0
    delivery_charge: float = 0.0
    rush_charge: float = 0.0
    extras_total: float = 0.0
    extras: list[dict] = Field(default_factory=list)
    discount: float = 0.0
    total_price: float
    delivery_address: Optional[str]
    delivery_time: Optional[datetime]
    # The customer's own page reads this endpoint, not OrderRead, so leaving
    # fulfilment off it meant the one person who most needs to know they are
    # collecting could not be told. Their order said "Delivery" with an empty
    # "Where", which is the exact confusion the fulfilment column was added to
    # end - the database had it right and the page still said otherwise.
    fulfilment: str = "DELIVERY"
    payment_status: str
    payment_method: Optional[str] = "ONLINE"
    rider_name: Optional[str] = None
    created_at: datetime
    items: list[OrderItemRead] = []
    class Config:
        from_attributes = True


# ─── EVENTS ───────────────────────────────────────────

class EventRead(BaseModel):
    id: int
    order_id: int
    event_type: str
    payload: dict
    created_at: datetime
    class Config:
        from_attributes = True


# ─── LIVE DELIVERIES (ADMIN FLEET VIEW) ──────────────

class ActiveDeliveryRead(BaseModel):
    """
    One in-flight delivery as the admin dashboard sees it: the order/rider facts
    from PostgreSQL plus the rider's live position from Redis when there is one.

    Every position field is optional on purpose — a rider who is assigned but has
    not started transmitting has no coordinates, and `tracking_state` says so
    rather than the row carrying a placeholder point.
    """
    order_id: int
    order_status: str
    # "live" | "stale" | "awaiting_gps" | "assigned" | "unassigned"
    tracking_state: str

    rider_id: Optional[int] = None
    rider_name: Optional[str] = None
    rider_phone: Optional[str] = None
    rider_on_duty: Optional[bool] = None

    customer_name: Optional[str] = None
    customer_phone: Optional[str] = None
    delivery_address: Optional[str] = None
    delivery_time: Optional[datetime] = None
    total_price: float = 0.0
    payment_method: Optional[str] = None
    payment_status: Optional[str] = None

    rider_lat: Optional[float] = None
    rider_lng: Optional[float] = None
    dropoff_lat: Optional[float] = None
    dropoff_lng: Optional[float] = None
    eta_minutes: Optional[float] = None
    updated_at: Optional[str] = None
    seconds_since_update: Optional[float] = None
    is_stale: Optional[bool] = None


class FleetRiderRead(BaseModel):
    """A rider and their current load — including riders carrying nothing."""
    rider_id: int
    rider_name: str
    phone: Optional[str] = None
    is_active: bool
    on_duty: bool
    active_delivery_count: int = 0


class FleetSnapshot(BaseModel):
    """Initial state for the admin live-delivery view."""
    deliveries: list[ActiveDeliveryRead] = Field(default_factory=list)
    riders: list[FleetRiderRead] = Field(default_factory=list)
    # Serialised so the UI's "live vs stale" cutoff always matches the server's.
    stale_after_seconds: int
    # False when Redis is unreachable: orders still list, positions cannot.
    live_tracking_available: bool = True


# ─── DASHBOARD ────────────────────────────────────────

class DashboardStats(BaseModel):
    today_orders: int
    # Money actually collected, i.e. payment_status is PAID.
    today_revenue: float
    # Placed but not yet collected - abandoned checkouts live here. Kept
    # separate because folding it into revenue made every abandoned PayU
    # session look like a sale.
    today_unpaid: float = 0.0
    pending_orders: int
    in_production_orders: int
    # Cakes the baker has finished that are waiting for the admin to approve
    # and pack. This is the owner's own action queue and it belonged to no
    # bucket at all, so the one thing needing her attention was invisible.
    awaiting_approval_orders: int = 0
    # Deliveries that were attempted and did not go through. Nobody is carrying
    # these and the customer has not been told anything, so they need a decision.
    delivery_failed_orders: int = 0
    # Addons whose finite stock is nearly gone. Kept as it was so nothing
    # reading it has to change; the two fields below are the ones the tile
    # uses now, because products and extras can run out too.
    low_stock_addons: int = 0
    # Across products, extras and add-ons: how many are out, and how many are
    # nearly out. Counted from the same snapshot /admin/inventory serves, so
    # the tile cannot say three while the screen shows four.
    out_of_stock_items: int = 0
    low_stock_items: int = 0
    # Units sitting in orders nobody has paid for. An abandoned checkout holds
    # its stock until somebody cancels it, and this is what makes that
    # visible rather than leaving a count that looks wrong for no reason.
    held_by_unpaid_units: int = 0
    # The store room. Raw materials are counted separately from anything on
    # the menu — see app/models/raw_material.py.
    materials_out: int = 0
    materials_low: int = 0
    out_for_delivery_orders: int
    delivered_today: int
    cancelled_today: int
    total_users: int

class RevenueReport(BaseModel):
    period: str            # "daily" | "weekly" | "monthly"
    data: list[dict]       # [{"date": "2026-04-01", "revenue": 5000, "orders": 12}, ...]
    total_revenue: float
    total_orders: int


# ─── AI PARSE (STUB) ─────────────────────────────────

class AIParseRequest(BaseModel):
    text: str

class AIParseResponse(BaseModel):
    size: Optional[str] = None
    flavor: Optional[str] = None
    design: Optional[str] = None
    addons: list[str] = Field(default_factory=list)
    rush: Optional[str] = None
    date: Optional[str] = None
    raw_text: str
    confidence: float = 0.0
    provider: str = "stub"


# ─── INGREDIENTS ──────────────────────────────────────

class IngredientCreate(BaseModel):
    name: str
    description: Optional[str] = None
    story: Optional[str] = None
    category: Optional[str] = None
    is_premium: bool = False
    sort_order: int = 0

class IngredientUpdate(BaseModel):
    name: Optional[str] = None
    description: Optional[str] = None
    story: Optional[str] = None
    category: Optional[str] = None
    is_premium: Optional[bool] = None
    sort_order: Optional[int] = None

class IngredientRead(BaseModel):
    id: int
    name: str
    image_url: Optional[str]
    description: Optional[str]
    story: Optional[str]
    category: Optional[str]
    is_premium: bool
    is_active: bool
    sort_order: int
    class Config:
        from_attributes = True


# ─── REVIEWS ─────────────────────────────────────────

class ReviewCreate(BaseModel):
    order_id: Optional[int] = None
    product_id: Optional[int] = None
    rating: float = Field(ge=1.0, le=5.0)
    comment: Optional[str] = None

class ReviewRead(BaseModel):
    id: int
    order_id: Optional[int] = None
    product_id: Optional[int] = None
    user_id: int
    customer_name: str = ""
    rating: float
    comment: Optional[str]
    image_url: Optional[str]
    is_approved: bool
    is_featured: bool
    admin_reply: Optional[str]
    created_at: datetime
    class Config:
        from_attributes = True

class ReviewAdminAction(BaseModel):
    is_approved: Optional[bool] = None
    is_featured: Optional[bool] = None
    admin_reply: Optional[str] = None


# ─── SITE SETTINGS ───────────────────────────────────

class SiteSettingRead(BaseModel):
    key: str
    value: str
    metadata_json: dict = Field(default_factory=dict)
    class Config:
        from_attributes = True

class SiteSettingUpdate(BaseModel):
    value: str
    metadata_json: Optional[dict] = None

# ─── ADDRESSES ───────────────────────────────────────

class AddressCreate(BaseModel):
    label: str = "Home"
    full_address: str
    flat_building: Optional[str] = None
    landmark: Optional[str] = None
    latitude: Optional[float] = None
    longitude: Optional[float] = None
    is_default: bool = False

class AddressRead(BaseModel):
    id: int
    user_id: int
    label: str
    full_address: str
    flat_building: Optional[str]
    landmark: Optional[str]
    latitude: Optional[float]
    longitude: Optional[float]
    is_default: bool
    class Config:
        from_attributes = True

# ─── EXTRAS ──────────────────────────────────────────

class ExtraCreate(BaseModel):
    name: str
    description: Optional[str] = None
    price: float = 0.0

class ExtraRead(BaseModel):
    id: int
    name: str
    description: Optional[str]
    price: float
    image_url: Optional[str]
    # Balloons, gift wrap and candles are physical things that run out. They
    # had no count at all and could be sold forever.
    stock: Optional[int] = None
    sold_out: bool = False
    is_sold_out: bool = False
    is_active: bool
    sort_order: int
    class Config:
        from_attributes = True


# ─── INVENTORY ───────────────────────────────────────
#
# One shape for all three things that can run out. The inventory screen asks
# "what am I out of", and that question does not care whether the answer is a
# cake, a balloon or a topper — it cared only because the counts used to live
# in three different places, one of them a tab of the product editor.

class InventoryItem(BaseModel):
    """One countable thing, as the inventory screen needs it."""
    # "product" | "extra" | "addon", plus how to say it to a person. Both come
    # from app/services/stock_service.py, which owns the mapping.
    kind: str
    kind_label: str
    id: int
    name: str
    image_url: Optional[str] = None

    # None = not counted. Most of a made-to-order catalogue is not.
    stock: Optional[int] = None
    is_counted: bool = False
    # The switch, for the things that have no count.
    sold_out: bool = False
    # True from either route. This is the one a client renders.
    is_sold_out: bool = False
    # Running down, not yet out. An uncounted row is never low, and neither is
    # one already at zero — that is "out", a different badge.
    is_low: bool = False

    is_active: bool = True
    # Products only: the switch that takes something off the menu entirely,
    # which is NOT the same as sold out. Sent so the screen can say which.
    is_available: bool = True

    # Units held by orders nobody has paid for, and where to find them. An
    # abandoned checkout keeps its reservation until the order is cancelled.
    held_by_unpaid: int = 0
    held_by_orders: int = 0
    held_first_order_id: Optional[int] = None


class StockMovementRead(BaseModel):
    """One line of the ledger."""
    id: int
    kind: str
    item_id: int
    item_name: str
    delta: int
    balance: Optional[int] = None
    reason: str
    order_id: Optional[int] = None
    user_id: Optional[int] = None
    note: Optional[str] = None
    created_at: datetime

    class Config:
        from_attributes = True


class StockLevelUpdate(BaseModel):
    """
    Set a count outright, or stop counting.

    `stock: null` means "not counted" — the right answer for a cake, which is
    made to order and has no number anybody can keep true.
    """
    stock: Optional[int] = Field(default=None, ge=0)


class StockAdjust(BaseModel):
    """
    Move a count by a relative amount.

    Relative because that is how the information arrives: a tray held twelve
    and four burnt. She does not know what the system thought the total was.
    """
    delta: int
    # RESTOCK | WASTE | CORRECTION. Validated against stock_service.MANUAL_REASONS
    # rather than an enum here, so there is one list and the API message can
    # name it.
    reason: str
    note: Optional[str] = Field(default=None, max_length=300)


class SoldOutUpdate(BaseModel):
    """The switch. Survives a restock; only a person clears it."""
    sold_out: bool
    note: Optional[str] = Field(default=None, max_length=300)


# ─── RAW MATERIALS ────────────────────────────────────
# The store room. Separate from the stock schemas above because the questions
# are different: a raw material is always counted, never "sold out", and its
# quantity carries a unit that the person typed and the server converted.


class RawMaterialCreate(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    # "g" | "ml" | "pcs" — the unit the count is KEPT in. Validated against
    # material_service.BASE_UNITS at the route, so there is one list.
    unit: str = "g"
    # Both in the base unit, both optional: a material can be added before
    # anybody has weighed what is on the shelf.
    stock: int = Field(default=0, ge=0)
    reorder_level: int = Field(default=0, ge=0)
    supplier: Optional[str] = Field(default=None, max_length=120)
    note: Optional[str] = Field(default=None, max_length=300)


class RawMaterialUpdate(BaseModel):
    """
    Every field optional — this is a PATCH and the screen edits one thing.

    `stock` is deliberately absent: a count is moved by receiving, using,
    wasting or a stocktake, each of which writes a ledger line. Letting it be
    PATCHed would be a way to change the number with no history behind it,
    which is the exact hole this module was built to close.
    """
    name: Optional[str] = Field(default=None, min_length=1, max_length=80)
    unit: Optional[str] = None
    reorder_level: Optional[int] = Field(default=None, ge=0)
    supplier: Optional[str] = Field(default=None, max_length=120)
    note: Optional[str] = Field(default=None, max_length=300)
    is_active: Optional[bool] = None


class RawMaterialRead(BaseModel):
    """One material, as the store room screen needs it."""
    id: int
    name: str
    unit: str
    # In `unit`, always a number. `stock_display` is the same figure said the
    # way the shop says it ("2.5 kg"), so no screen does unit arithmetic.
    stock: int
    stock_display: str
    reorder_level: int
    reorder_display: Optional[str] = None
    is_out: bool
    is_low: bool
    supplier: Optional[str] = None
    note: Optional[str] = None
    is_active: bool


class MaterialMove(BaseModel):
    """
    An amount of something, in the unit it was spoken in.

    A float because people say two and a half kilos. It is converted to a
    whole number of base units at the service boundary and never stored as a
    float — see app/models/raw_material.py for why.
    """
    quantity: float = Field(gt=0)
    # "kg" | "g" | "l" | "ml" | "pcs" | "dozen". Which are allowed depends on
    # the material; material_service.to_base refuses a mismatch by name.
    unit: str
    note: Optional[str] = Field(default=None, max_length=300)


class MaterialCount(MaterialMove):
    """A stocktake. Zero is allowed here — an empty shelf is a real answer."""
    quantity: float = Field(ge=0)
