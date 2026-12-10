"""
Raw materials — the store room.

Separate from /admin/inventory, which is the shop front: what a customer can
be told is sold out. Nothing here is on the menu, nothing here has a price,
and running out of flour does not take a cake off the website — it means
somebody has to go to the market.

Gated by require_store, so a store manager reaches this and nothing else, and
an admin reaches it too. The second half matters more than the first today:
there are two admins and no other staff accounts at all, so a screen only the
new role could open would reach nobody.

Every write goes through app/services/material_service.py and leaves a line in
the same ledger the sellable counts use. A count with no history behind it
cannot answer the question anybody actually asks, which is where the other
four kilos went.
"""

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from app.core.auth import require_store
from app.db import get_db
from app.models.raw_material import RawMaterial
from app.models.user import User
from app.schemas import (
    MaterialCount,
    MaterialMove,
    RawMaterialCreate,
    RawMaterialRead,
    RawMaterialUpdate,
    StockMovementRead,
)
from app.services import material_service

router = APIRouter(prefix="/admin/materials", tags=["Admin — Raw materials"])


# ─── READING ──────────────────────────────────────────


@router.get("", response_model=list[RawMaterialRead])
def list_materials(
    include_inactive: bool = Query(
        False, description="Also return materials the shop has stopped buying."
    ),
    staff: User = Depends(require_store),
    db: Session = Depends(get_db),
):
    """
    The store room, sorted by what wants attention: out, then low, then
    the rest alphabetically. The same order as the sellable inventory screen,
    because it is the same question asked of a different shelf.
    """
    return material_service.snapshot(db, include_inactive=include_inactive)


@router.get("/movements", response_model=list[StockMovementRead])
def list_movements(
    material_id: int | None = Query(None, description="Just this material's history."),
    limit: int = Query(100, ge=1, le=500),
    staff: User = Depends(require_store),
    db: Session = Depends(get_db),
):
    """The ledger, newest first."""
    return material_service.movements(db, material_id=material_id, limit=limit)


# ─── THE CATALOGUE OF MATERIALS ───────────────────────


@router.post("", response_model=RawMaterialRead, status_code=201)
def create_material(
    data: RawMaterialCreate,
    staff: User = Depends(require_store),
    db: Session = Depends(get_db),
):
    """
    Add something to the store room.

    An opening count is allowed and is written to the ledger like any other
    movement, so a material that arrives with 5kg already on the shelf has a
    first line saying where that 5kg came from, rather than a number with
    nothing behind it.
    """
    material_service.check_base_unit(data.unit)

    clash = (
        db.query(RawMaterial)
        .filter(RawMaterial.name.ilike(data.name.strip()))
        .first()
    )
    if clash:
        raise HTTPException(
            status_code=409,
            detail=(
                f"'{clash.name}' is already in the store room. "
                "Receive more of it instead of adding it twice."
            ),
        )

    row = RawMaterial(
        name=data.name.strip(),
        unit=data.unit,
        stock=0,
        reorder_level=data.reorder_level,
        supplier=(data.supplier or None),
        note=(data.note or None),
    )
    db.add(row)
    db.commit()
    db.refresh(row)

    if data.stock:
        material_service.set_count(
            db, row.id, data.stock, row.unit,
            user_id=staff.id, note="Opening count",
        )
        db.refresh(row)

    return material_service.state(row)


@router.patch("/{material_id}", response_model=RawMaterialRead)
def update_material(
    material_id: int,
    data: RawMaterialUpdate,
    staff: User = Depends(require_store),
    db: Session = Depends(get_db),
):
    """
    Edit what the material IS. Not how much of it there is — that moves
    through receive, use, waste and count, each of which writes history.
    """
    row = material_service.resolve(db, material_id)
    fields = data.model_dump(exclude_unset=True)

    if "unit" in fields and fields["unit"] != row.unit:
        material_service.check_base_unit(fields["unit"])
        # The count is a bare number whose meaning is the unit. Changing the
        # unit under a standing count does not convert it, it reinterprets it
        # — 2000 grams would quietly become 2000 pieces, and the ledger behind
        # it would be in the old unit with nothing saying so.
        if int(row.stock or 0) != 0:
            raise HTTPException(
                status_code=409,
                detail=(
                    f"{row.name} still has {material_service.display(row.stock, row.unit)} "
                    "on the shelf, and changing the unit would reinterpret that "
                    "number rather than convert it. Count it down to zero first, "
                    "or add it as a new material."
                ),
            )

    if "name" in fields and fields["name"]:
        wanted = fields["name"].strip()
        clash = (
            db.query(RawMaterial)
            .filter(RawMaterial.name.ilike(wanted), RawMaterial.id != row.id)
            .first()
        )
        if clash:
            raise HTTPException(
                status_code=409, detail=f"'{clash.name}' is already in the store room."
            )
        fields["name"] = wanted

    for field, value in fields.items():
        setattr(row, field, value)
    db.commit()
    db.refresh(row)
    return material_service.state(row)


@router.delete("/{material_id}", status_code=204)
def delete_material(
    material_id: int,
    staff: User = Depends(require_store),
    db: Session = Depends(get_db),
):
    """
    Remove a material that was never used.

    A material with history is not deletable, and that is the point of the
    ledger: deleting it would leave movements pointing at a row that no
    longer exists, which is how a record stops being a record. The toggle
    does what the person almost always means.
    """
    row = material_service.resolve(db, material_id)
    lines = material_service.has_history(db, material_id)
    if lines:
        raise HTTPException(
            status_code=409,
            detail=(
                f"'{row.name}' has {lines} movement{'s' if lines != 1 else ''} "
                "on record and cannot be deleted. Switch it off instead — it "
                "comes off the list and its history stays readable."
            ),
        )
    db.delete(row)
    db.commit()


# ─── MOVING IT ────────────────────────────────────────


@router.post("/{material_id}/receive", response_model=RawMaterialRead)
def receive(
    material_id: int,
    data: MaterialMove,
    staff: User = Depends(require_store),
    db: Session = Depends(get_db),
):
    """More arrived."""
    row = material_service.receive(
        db, material_id, data.quantity, data.unit, user_id=staff.id, note=data.note
    )
    return material_service.state(row)


@router.post("/{material_id}/use", response_model=RawMaterialRead)
def use(
    material_id: int,
    data: MaterialMove,
    staff: User = Depends(require_store),
    db: Session = Depends(get_db),
):
    """It went into the baking."""
    row = material_service.use(
        db, material_id, data.quantity, data.unit, user_id=staff.id, note=data.note
    )
    return material_service.state(row)


@router.post("/{material_id}/waste", response_model=RawMaterialRead)
def waste(
    material_id: int,
    data: MaterialMove,
    staff: User = Depends(require_store),
    db: Session = Depends(get_db),
):
    """It went off, spilled or burnt. Told apart from 'used' on purpose."""
    row = material_service.waste(
        db, material_id, data.quantity, data.unit, user_id=staff.id, note=data.note
    )
    return material_service.state(row)


@router.post("/{material_id}/reorder-level", response_model=RawMaterialRead)
def set_reorder_level(
    material_id: int,
    data: MaterialCount,
    staff: User = Depends(require_store),
    db: Session = Depends(get_db),
):
    """
    Where "running low" starts, for this material.

    Its own endpoint rather than a field on PATCH so that it is typed in the
    same unit as everything else on the screen. Zero switches the warning off.
    """
    row = material_service.set_reorder_level(db, material_id, data.quantity, data.unit)
    return material_service.state(row)


@router.post("/{material_id}/count", response_model=RawMaterialRead)
def count(
    material_id: int,
    data: MaterialCount,
    staff: User = Depends(require_store),
    db: Session = Depends(get_db),
):
    """A stocktake: what is actually on the shelf, whatever the system thought."""
    row = material_service.set_count(
        db, material_id, data.quantity, data.unit, user_id=staff.id, note=data.note
    )
    return material_service.state(row)
