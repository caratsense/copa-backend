"""
Raw material stock: the store room, not the shop front.

Every rule app/services/stock_service.py learned the hard way applies here —
one place where a count moves, a ledger line for every move, and a mistake
corrected by another movement rather than by editing history. The ledger is
literally the same table (StockMovement, kind="material"), so the discipline
is shared rather than re-implemented.

What is NOT shared is the registry. stock_service._MODELS drives `snapshot`,
the dashboard tile and the /inventory/{kind} endpoints, all of which are about
things a customer can be told are sold out. Registering flour there would put
it on that screen, let somebody PATCH it sold-out through an endpoint that
expects a `sold_out` column this table does not have, and count it in the tile
that says how many menu items are out. So materials resolve themselves here
and call `record` directly, which needs only a row with an id, a name and a
stock.

UNITS
-----
Counts are integers in the material's own base unit — see the model for why.
People do not speak in base units, so everything crossing the API carries the
unit it was typed in and is converted here, once, in both directions.
"""

from __future__ import annotations

from fastapi import HTTPException
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.models.raw_material import RawMaterial
from app.models.stock_movement import StockMovement
from app.services import stock_service
from app.services.stock_service import (
    KIND_MATERIAL,
    REASON_CORRECTION,
    REASON_RESTOCK,
    REASON_SET,
    REASON_USED,
    REASON_WASTE,
    record,
)

# ── Units ────────────────────────────────────────────────────────────────
#
# Three base units, and for each one what a person is allowed to type and how
# many base units it is worth. A material counted in grams can be received in
# kilograms; it can never be received in pieces, because "4 pieces of flour"
# is not a quantity and silently storing it as 4 grams is how a store room
# stops matching reality.
BASE_UNITS = ("g", "ml", "pcs")

UNITS: dict[str, dict[str, int]] = {
    "g": {"g": 1, "kg": 1000},
    "ml": {"ml": 1, "l": 1000},
    "pcs": {"pcs": 1, "dozen": 12},
}

# What each base unit is called on screen, for the sentence "how much, in …".
BASE_LABELS = {"g": "grams", "ml": "millilitres", "pcs": "pieces"}


def check_base_unit(unit: str) -> str:
    if unit not in BASE_UNITS:
        raise HTTPException(
            status_code=400,
            detail=f"A material is counted in one of: {', '.join(BASE_UNITS)}.",
        )
    return unit


def to_base(quantity: float, unit: str, base: str) -> int:
    """
    A typed quantity, as a whole number of base units.

    Refuses a unit that does not belong to this material's base rather than
    guessing: the error names both, because the person who typed "2 kg" into
    a material counted in pieces has made a real mistake and silently storing
    2 is worse than stopping them.
    """
    table = UNITS[check_base_unit(base)]
    factor = table.get((unit or "").strip().lower())
    if factor is None:
        raise HTTPException(
            status_code=400,
            detail=(
                f"This material is counted in {BASE_LABELS[base]}, so the "
                f"amount has to be in {' or '.join(table)} — not '{unit}'."
            ),
        )

    exact = quantity * factor
    rounded = int(round(exact))
    # Grams and millilitres round to the nearest unit without comment: nobody
    # means anything by a tenth of a gram. Pieces do not round, because half a
    # cake box is not a thing and a request for one is a typo.
    if base == "pcs" and abs(exact - rounded) > 1e-9:
        raise HTTPException(
            status_code=400,
            detail="Pieces have to be whole numbers.",
        )
    return rounded


def display(stock: int, base: str) -> str:
    """
    A count as the shop would say it out loud.

    2500 g is "2.5 kg" and 800 g is "800 g", because the point of the string
    is that somebody reads it at a glance. The number underneath is unchanged
    — this is for showing, never for storing or for arithmetic.
    """
    if base == "pcs":
        return f"{stock} pcs"
    big, small = ("kg", "g") if base == "g" else ("L", "ml")
    if abs(stock) >= 1000:
        value = stock / 1000
        text = f"{value:.3f}".rstrip("0").rstrip(".")
        return f"{text} {big}"
    return f"{stock} {small}"


# ── Reading ──────────────────────────────────────────────────────────────


def resolve(db: Session, material_id: int) -> RawMaterial:
    row = db.query(RawMaterial).filter(RawMaterial.id == material_id).first()
    if row is None:
        raise HTTPException(status_code=404, detail=f"No raw material with id {material_id}.")
    return row


def state(row: RawMaterial) -> dict:
    stock = int(row.stock or 0)
    level = int(row.reorder_level or 0)
    return {
        "id": row.id,
        "name": row.name,
        "unit": row.unit,
        "stock": stock,
        "stock_display": display(stock, row.unit),
        "reorder_level": level,
        "reorder_display": display(level, row.unit) if level else None,
        "is_out": stock <= 0,
        # Low is strictly above zero: nothing left is out, which is a
        # different badge and a different errand. A reorder level of 0 means
        # nobody set one, so nothing is ever low.
        "is_low": level > 0 and 0 < stock <= level,
        "supplier": row.supplier,
        "note": row.note,
        "is_active": bool(row.is_active),
    }


def snapshot(db: Session, *, include_inactive: bool = False) -> list[dict]:
    """
    The store room, sorted by what wants attention.

    Out first, then low, then everything else alphabetically — the same order
    the sellable inventory screen uses, because it is the same question asked
    of a different shelf, and two screens that sort differently make the shop
    check both.
    """
    q = db.query(RawMaterial)
    if not include_inactive:
        q = q.filter(RawMaterial.is_active == True)  # noqa: E712
    items = [state(r) for r in q.all()]

    def rank(item: dict) -> tuple:
        bucket = 0 if item["is_out"] else 1 if item["is_low"] else 2
        return (bucket, item["name"].lower())

    items.sort(key=rank)
    return items


def counts(db: Session) -> dict:
    """How much of the store room needs a trip to the market."""
    items = snapshot(db)
    return {
        "materials_out": sum(1 for i in items if i["is_out"]),
        "materials_low": sum(1 for i in items if i["is_low"]),
    }


def movements(db: Session, *, material_id: int | None = None, limit: int = 100):
    """The ledger for materials, newest first."""
    return stock_service.movements(
        db, kind=KIND_MATERIAL, item_id=material_id, limit=limit
    )


# ── Moving it ────────────────────────────────────────────────────────────


def _move(
    db: Session,
    row: RawMaterial,
    delta: int,
    reason: str,
    *,
    user_id: int | None,
    note: str | None,
) -> RawMaterial:
    # Floored at zero, like the sellable counts and for the same reason: if
    # she says four kilos went into today's cakes out of a shelf the system
    # thinks held three, the shelf is empty either way, and refusing the entry
    # would leave the count wrong on purpose.
    row.stock = max(0, int(row.stock or 0) + delta)
    record(db, KIND_MATERIAL, row, delta, reason, user_id=user_id, note=note)
    db.commit()
    db.refresh(row)
    return row


def _positive(quantity: float, unit: str, row: RawMaterial) -> int:
    amount = to_base(quantity, unit, row.unit)
    if amount <= 0:
        raise HTTPException(status_code=400, detail="The amount has to be more than nothing.")
    return amount


def receive(db, material_id, quantity, unit, *, user_id=None, note=None) -> RawMaterial:
    """More arrived from the market."""
    row = resolve(db, material_id)
    return _move(db, row, _positive(quantity, unit, row), REASON_RESTOCK,
                 user_id=user_id, note=note)


def use(db, material_id, quantity, unit, *, user_id=None, note=None) -> RawMaterial:
    """It went into the baking. The ordinary way a material leaves."""
    row = resolve(db, material_id)
    return _move(db, row, -_positive(quantity, unit, row), REASON_USED,
                 user_id=user_id, note=note)


def waste(db, material_id, quantity, unit, *, user_id=None, note=None) -> RawMaterial:
    """It went off, spilled or burnt. Told apart from USED on purpose: one of
    these is the cost of doing business and the other is a number somebody
    will want to look at."""
    row = resolve(db, material_id)
    return _move(db, row, -_positive(quantity, unit, row), REASON_WASTE,
                 user_id=user_id, note=note)


def set_count(db, material_id, quantity, unit, *, user_id=None, note=None) -> RawMaterial:
    """
    A stocktake: what is actually on the shelf, whatever the system thought.

    Recorded as the difference, not the new figure, so the ledger reads the
    same way as every other line and the gap a stocktake found is visible as
    a number rather than having to be worked out from two balances.
    """
    row = resolve(db, material_id)
    amount = to_base(quantity, unit, row.unit)
    if amount < 0:
        raise HTTPException(status_code=400, detail="A count cannot be negative.")

    before = int(row.stock or 0)
    delta = amount - before
    if delta == 0:
        return row

    row.stock = amount
    # SET when the shelf is being stated for the first time, CORRECTION when a
    # stocktake found a standing count wrong. The same keystroke either way,
    # told apart by whether there was anything there to be wrong about — and
    # worth telling apart, because a shop full of CORRECTIONs is a shop whose
    # counts nobody is keeping.
    record(db, KIND_MATERIAL, row, delta,
           REASON_SET if before == 0 else REASON_CORRECTION,
           user_id=user_id, note=note)
    db.commit()
    db.refresh(row)
    return row


def set_reorder_level(db, material_id, quantity, unit) -> RawMaterial:
    """
    When to go and buy more, in the unit the person speaks.

    No ledger line: nothing moved. The ledger records what happened to the
    stock, and a line saying "the warning threshold changed" in among the
    deliveries would make the history harder to read, not easier.
    """
    row = resolve(db, material_id)
    amount = to_base(quantity, unit, row.unit)
    if amount < 0:
        raise HTTPException(status_code=400, detail="A reorder level cannot be negative.")
    row.reorder_level = amount
    db.commit()
    db.refresh(row)
    return row


def has_history(db: Session, material_id: int) -> int:
    """How many ledger lines a material has, for deciding whether it may go."""
    return (
        db.query(func.count(StockMovement.id))
        .filter(StockMovement.kind == KIND_MATERIAL,
                StockMovement.item_id == material_id)
        .scalar()
    ) or 0
