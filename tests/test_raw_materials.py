"""
The store room, and the role that keeps it.

WHAT THERE WAS BEFORE
---------------------
Nothing. The shop tracked what it sells — products, extras and add-ons, all
through app/services/stock_service.py — and tracked nothing it buys. Flour,
butter, cream, boxes and boards were known only to whoever last opened the
cupboard, and "are we out of anything" could only be answered by going and
looking.

There is an `ingredients` table, and it is not this. It is the marketing
carousel: Belgian chocolate with a story attached, sorted for display, no
quantity anywhere. tests here pin the two apart, because a kilogram count on
a row whose job is to say "we use good vanilla" would put the About page and
the store room in the same table.

WHAT IT IS
----------
A raw material is always counted, never "sold out", and its count is an
integer in the unit it is kept in — grams, millilitres or pieces. People do
not speak in grams, so the API takes the unit the amount was typed in and
converts once, on the way through. 2.5 kg is stored as 2500 and shown as
"2.5 kg"; no screen does unit arithmetic.

Every move writes to the SAME ledger the sellable counts use, with
kind="material". What it deliberately does not share is the registry:
stock_service._MODELS drives the sold-out screen, the dashboard tile and the
/admin/inventory/{kind} endpoints, and flour belongs in none of them.

AND THE ROLE
------------
A store manager reaches this and nothing else. An admin reaches it too, and
that is not a courtesy — there are two admins and no other staff accounts in
production, so a screen only the new role could open would reach nobody. The
role also has to be creatable: the first version of this could define a role
that the Staff screen refused to create and would not have listed if it had.
"""

import pytest

from app.models.ingredient import Ingredient
from app.models.raw_material import RawMaterial
from app.models.stock_movement import StockMovement
from app.models.user import UserRole
from app.services import material_service, stock_service

from tests.conftest import auth, make_user


@pytest.fixture
def store_manager(db):
    return make_user(db, "Rekha Store", UserRole.STORE_MANAGER)


@pytest.fixture
def flour(db):
    row = RawMaterial(name="Refined flour", unit="g", stock=0, reorder_level=2000)
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


@pytest.fixture
def boxes(db):
    row = RawMaterial(name="Cake boxes 1kg", unit="pcs", stock=40, reorder_level=20)
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


def _ledger(db, material_id=None):
    q = db.query(StockMovement).filter(StockMovement.kind == "material")
    if material_id is not None:
        q = q.filter(StockMovement.item_id == material_id)
    return q.order_by(StockMovement.id.asc()).all()


# ─── UNITS ────────────────────────────────────────────


@pytest.mark.parametrize("quantity,unit,base,expected", [
    (2.5, "kg", "g", 2500),
    (500, "g", "g", 500),
    (1.5, "l", "ml", 1500),
    (250, "ml", "ml", 250),
    (12, "pcs", "pcs", 12),
    (2, "dozen", "pcs", 24),
])
def test_a_typed_amount_becomes_whole_base_units(quantity, unit, base, expected):
    assert material_service.to_base(quantity, unit, base) == expected


def test_a_unit_that_does_not_belong_to_the_material_is_refused():
    """
    "2 kg of cake boxes" is not a quantity, and storing it as 2 silently is
    how a store room stops matching the shelf.
    """
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as exc:
        material_service.to_base(2, "kg", "pcs")
    assert "pieces" in exc.value.detail
    assert "kg" in exc.value.detail


def test_half_a_cake_box_is_refused():
    from fastapi import HTTPException

    with pytest.raises(HTTPException):
        material_service.to_base(1.5, "pcs", "pcs")


def test_grams_round_without_complaint():
    """Nobody means anything by a tenth of a gram."""
    assert material_service.to_base(0.0014, "kg", "g") == 1


@pytest.mark.parametrize("stock,base,expected", [
    (2500, "g", "2.5 kg"),
    (800, "g", "800 g"),
    (1000, "g", "1 kg"),
    (1500, "ml", "1.5 L"),
    (250, "ml", "250 ml"),
    (24, "pcs", "24 pcs"),
    (0, "g", "0 g"),
])
def test_a_count_is_shown_the_way_the_shop_says_it(stock, base, expected):
    assert material_service.display(stock, base) == expected


# ─── WHO CAN REACH IT ─────────────────────────────────


def test_a_store_manager_can_open_the_store_room(client, store_manager, flour):
    res = client.get("/admin/materials", headers=auth(store_manager))
    assert res.status_code == 200, res.text
    assert [m["name"] for m in res.json()] == ["Refined flour"]


def test_an_admin_can_too(client, admin, flour):
    """
    Not a courtesy. Two admins and no other staff exist, so a screen only the
    new role could open would reach nobody at all.
    """
    res = client.get("/admin/materials", headers=auth(admin))
    assert res.status_code == 200, res.text


@pytest.mark.parametrize("role", [UserRole.CUSTOMER, UserRole.BAKER, UserRole.RIDER])
def test_everybody_else_is_refused(client, db, role, flour):
    user = make_user(db, f"Someone {role.value}", role)
    res = client.get("/admin/materials", headers=auth(user))
    assert res.status_code == 403, res.text


def test_signed_out_is_refused(client, flour):
    assert client.get("/admin/materials").status_code in (401, 403)


# ─── THE ROLE IS REAL ─────────────────────────────────


def test_an_admin_can_create_a_store_manager(client, admin, db):
    """
    The gate needs a screen. A role that the Staff screen refuses to create
    is a role nobody can ever hold.
    """
    res = client.post("/admin/staff", headers=auth(admin), json={
        "name": "Rekha", "phone": "9123400011",
        "password": "temp-pass-1", "role": "store_manager",
    })
    assert res.status_code == 201, res.text
    assert res.json()["role"] == "store_manager"


def test_a_store_manager_appears_on_the_staff_screen(client, admin, store_manager):
    res = client.get("/admin/staff", headers=auth(admin))
    assert res.status_code == 200, res.text
    assert "Rekha Store" in [s["name"] for s in res.json()]


def test_a_store_manager_carries_no_orders(client, admin, store_manager):
    """
    The else-branch of the staff queries used to mean "rider", so asking a
    store manager for their queue ran the rider query against somebody who
    can never appear in it.
    """
    listed = client.get("/admin/staff", headers=auth(admin)).json()
    row = next(s for s in listed if s["name"] == "Rekha Store")
    assert row["active_order_count"] == 0

    res = client.get(f"/admin/staff/{store_manager.id}/queue", headers=auth(admin))
    assert res.status_code == 200, res.text
    assert res.json() == []


def test_a_nonsense_role_is_still_refused(client, admin):
    res = client.post("/admin/staff", headers=auth(admin), json={
        "name": "Nobody", "phone": "9123400012",
        "password": "temp-pass-1", "role": "owner",
    })
    assert res.status_code == 400, res.text
    assert "store_manager" in res.json()["detail"]


def test_a_store_manager_cannot_reach_the_rest_of_the_admin_panel(client, store_manager):
    """
    The point of a role: the store room and nothing else.

    /admin/designs is deliberately absent from this list. It is public - the
    customer's Build a Cake page reads it - so a 200 there says nothing about
    who this user is.
    """
    for path in ("/admin/inventory", "/admin/staff", "/dashboard/stats",
                 "/admin/inventory/movements", "/orders"):
        res = client.get(path, headers=auth(store_manager))
        assert res.status_code == 403, f"{path} let a store manager in: {res.text}"


# ─── MOVING IT ────────────────────────────────────────


def test_receiving_adds_and_leaves_a_line(client, db, store_manager, flour):
    res = client.post(f"/admin/materials/{flour.id}/receive",
                      headers=auth(store_manager),
                      json={"quantity": 5, "unit": "kg", "note": "Sharma Traders"})
    assert res.status_code == 200, res.text
    assert res.json()["stock"] == 5000
    assert res.json()["stock_display"] == "5 kg"

    lines = _ledger(db, flour.id)
    assert len(lines) == 1
    assert (lines[0].delta, lines[0].balance, lines[0].reason) == (5000, 5000, "RESTOCK")
    assert lines[0].user_id == store_manager.id
    assert lines[0].note == "Sharma Traders"
    assert lines[0].item_name == "Refined flour"


def test_using_subtracts(client, db, store_manager, flour):
    client.post(f"/admin/materials/{flour.id}/receive", headers=auth(store_manager),
                json={"quantity": 5, "unit": "kg"})
    res = client.post(f"/admin/materials/{flour.id}/use", headers=auth(store_manager),
                      json={"quantity": 1.2, "unit": "kg"})
    assert res.status_code == 200, res.text
    assert res.json()["stock"] == 3800
    assert res.json()["stock_display"] == "3.8 kg"

    assert _ledger(db, flour.id)[-1].reason == "USED"


def test_waste_is_told_apart_from_use(client, db, store_manager, flour):
    """
    One of these is the cost of doing business and the other is a number
    somebody will want to look at.
    """
    client.post(f"/admin/materials/{flour.id}/receive", headers=auth(store_manager),
                json={"quantity": 2, "unit": "kg"})
    client.post(f"/admin/materials/{flour.id}/waste", headers=auth(store_manager),
                json={"quantity": 300, "unit": "g", "note": "weevils"})

    reasons = [m.reason for m in _ledger(db, flour.id)]
    assert reasons == ["RESTOCK", "WASTE"]
    assert _ledger(db, flour.id)[-1].balance == 1700


def test_using_more_than_there_is_empties_the_shelf(client, db, store_manager, flour):
    """
    Floored, not refused. If she says four kilos went into today's cakes out
    of a shelf the system thinks held three, the shelf is empty either way,
    and refusing the entry would leave the count wrong on purpose.
    """
    client.post(f"/admin/materials/{flour.id}/receive", headers=auth(store_manager),
                json={"quantity": 3, "unit": "kg"})
    res = client.post(f"/admin/materials/{flour.id}/use", headers=auth(store_manager),
                      json={"quantity": 4, "unit": "kg"})
    assert res.status_code == 200, res.text
    assert res.json()["stock"] == 0
    assert res.json()["is_out"] is True
    # The ledger keeps what was claimed, not what fitted.
    assert _ledger(db, flour.id)[-1].delta == -4000


def test_a_stocktake_records_the_gap(client, db, store_manager, boxes):
    res = client.post(f"/admin/materials/{boxes.id}/count", headers=auth(store_manager),
                      json={"quantity": 33, "unit": "pcs", "note": "Counted Saturday"})
    assert res.status_code == 200, res.text
    assert res.json()["stock"] == 33

    line = _ledger(db, boxes.id)[-1]
    assert (line.delta, line.balance, line.reason) == (-7, 33, "CORRECTION")


def test_a_first_count_is_not_a_correction(client, db, store_manager, flour):
    """Nothing was there to be wrong about."""
    client.post(f"/admin/materials/{flour.id}/count", headers=auth(store_manager),
                json={"quantity": 10, "unit": "kg"})
    assert _ledger(db, flour.id)[-1].reason == "SET"


def test_a_stocktake_that_agrees_writes_nothing(client, db, store_manager, boxes):
    """A ledger full of zero-delta lines is a ledger nobody reads."""
    res = client.post(f"/admin/materials/{boxes.id}/count", headers=auth(store_manager),
                      json={"quantity": 40, "unit": "pcs"})
    assert res.status_code == 200, res.text
    assert _ledger(db, boxes.id) == []


def test_zero_is_an_answer_but_nothing_is_not(client, store_manager, boxes):
    assert client.post(f"/admin/materials/{boxes.id}/count",
                       headers=auth(store_manager),
                       json={"quantity": 0, "unit": "pcs"}).status_code == 200
    assert client.post(f"/admin/materials/{boxes.id}/receive",
                       headers=auth(store_manager),
                       json={"quantity": 0, "unit": "pcs"}).status_code == 422


def test_the_ledger_reads_back(client, store_manager, flour):
    client.post(f"/admin/materials/{flour.id}/receive", headers=auth(store_manager),
                json={"quantity": 5, "unit": "kg"})
    client.post(f"/admin/materials/{flour.id}/use", headers=auth(store_manager),
                json={"quantity": 1, "unit": "kg"})

    res = client.get(f"/admin/materials/movements?material_id={flour.id}",
                     headers=auth(store_manager))
    assert res.status_code == 200, res.text
    # Newest first.
    assert [m["reason"] for m in res.json()] == ["USED", "RESTOCK"]


# ─── LOW, OUT, AND WHAT THE SCREEN SHOWS ──────────────


def test_low_is_per_material(client, db, store_manager, flour, boxes):
    """
    Three is nearly out for cake boxes and a rounding error for vanilla
    essence, so the sellable items' single LOW_STOCK_AT cannot answer this.
    """
    client.post(f"/admin/materials/{flour.id}/receive", headers=auth(store_manager),
                json={"quantity": 1.5, "unit": "kg"})          # under 2000 g
    client.post(f"/admin/materials/{boxes.id}/use", headers=auth(store_manager),
                json={"quantity": 15, "unit": "pcs"})          # 25, over 20

    by_name = {m["name"]: m for m in
               client.get("/admin/materials", headers=auth(store_manager)).json()}
    assert by_name["Refined flour"]["is_low"] is True
    assert by_name["Cake boxes 1kg"]["is_low"] is False


def test_nothing_left_is_out_rather_than_low(client, store_manager, boxes):
    """A different badge and a different urgency."""
    client.post(f"/admin/materials/{boxes.id}/use", headers=auth(store_manager),
                json={"quantity": 40, "unit": "pcs"})
    row = client.get("/admin/materials", headers=auth(store_manager)).json()[0]
    assert (row["is_out"], row["is_low"]) == (True, False)


def test_the_reorder_level_is_typed_in_the_unit_the_person_speaks(
    client, db, store_manager, flour,
):
    """
    Every other amount on that screen is typed in kg or pieces. A reorder
    level that alone had to be in grams is how somebody sets it to 2 and
    wonders why the warning never comes.
    """
    res = client.post(f"/admin/materials/{flour.id}/reorder-level",
                      headers=auth(store_manager), json={"quantity": 3, "unit": "kg"})
    assert res.status_code == 200, res.text
    assert res.json()["reorder_level"] == 3000
    assert res.json()["reorder_display"] == "3 kg"


def test_setting_the_reorder_level_is_not_a_movement(client, db, store_manager, flour):
    """Nothing moved. A threshold change among the deliveries makes the
    history harder to read, not easier."""
    client.post(f"/admin/materials/{flour.id}/reorder-level",
                headers=auth(store_manager), json={"quantity": 3, "unit": "kg"})
    assert _ledger(db, flour.id) == []


def test_a_zero_reorder_level_switches_the_warning_off(client, db, store_manager, boxes):
    client.post(f"/admin/materials/{boxes.id}/reorder-level",
                headers=auth(store_manager), json={"quantity": 0, "unit": "pcs"})
    row = client.get("/admin/materials", headers=auth(store_manager)).json()[0]
    assert (row["is_low"], row["reorder_display"]) == (False, None)


def test_no_reorder_level_means_never_low(client, db, store_manager):
    db.add(RawMaterial(name="Food colour", unit="ml", stock=5, reorder_level=0))
    db.commit()
    row = next(m for m in client.get("/admin/materials", headers=auth(store_manager)).json()
               if m["name"] == "Food colour")
    assert row["is_low"] is False
    assert row["reorder_display"] is None


def test_the_list_leads_with_what_needs_attention(client, db, store_manager):
    db.add_all([
        RawMaterial(name="Zebra sprinkles", unit="g", stock=5000, reorder_level=100),
        RawMaterial(name="Butter", unit="g", stock=0, reorder_level=1000),
        RawMaterial(name="Almonds", unit="g", stock=200, reorder_level=500),
    ])
    db.commit()
    names = [m["name"] for m in
             client.get("/admin/materials", headers=auth(store_manager)).json()]
    assert names == ["Butter", "Almonds", "Zebra sprinkles"]


def test_switched_off_materials_are_hidden_unless_asked_for(client, db, store_manager, flour):
    flour.is_active = False
    db.commit()

    assert client.get("/admin/materials", headers=auth(store_manager)).json() == []
    shown = client.get("/admin/materials?include_inactive=true",
                       headers=auth(store_manager)).json()
    assert [m["name"] for m in shown] == ["Refined flour"]


# ─── THE CATALOGUE ────────────────────────────────────


def test_adding_a_material_with_an_opening_count_records_where_it_came_from(
    client, db, store_manager,
):
    res = client.post("/admin/materials", headers=auth(store_manager), json={
        "name": "Fresh cream", "unit": "ml", "stock": 4000, "reorder_level": 1000,
        "supplier": "Amul distributor",
    })
    assert res.status_code == 201, res.text
    assert res.json()["stock_display"] == "4 L"

    line = _ledger(db, res.json()["id"])[-1]
    assert (line.delta, line.reason, line.note) == (4000, "SET", "Opening count")


def test_a_material_added_without_a_count_has_no_history(client, db, store_manager):
    res = client.post("/admin/materials", headers=auth(store_manager),
                      json={"name": "Gold leaf", "unit": "pcs"})
    assert res.status_code == 201, res.text
    assert res.json()["stock"] == 0
    assert _ledger(db, res.json()["id"]) == []


def test_the_same_material_cannot_be_added_twice(client, store_manager, flour):
    res = client.post("/admin/materials", headers=auth(store_manager),
                      json={"name": "refined FLOUR", "unit": "g"})
    assert res.status_code == 409, res.text
    assert "Receive more of it" in res.json()["detail"]


def test_a_unit_outside_the_three_is_refused(client, store_manager):
    res = client.post("/admin/materials", headers=auth(store_manager),
                      json={"name": "Saffron", "unit": "kg"})
    assert res.status_code == 400, res.text


def test_the_unit_cannot_change_under_a_standing_count(client, store_manager, boxes):
    """
    It would reinterpret the number rather than convert it — 40 pieces would
    quietly become 40 grams, with a ledger behind it in the old unit and
    nothing saying so.
    """
    res = client.patch(f"/admin/materials/{boxes.id}", headers=auth(store_manager),
                       json={"unit": "g"})
    assert res.status_code == 409, res.text
    assert "40 pcs" in res.json()["detail"]


def test_the_unit_can_change_on_an_empty_shelf(client, store_manager, flour):
    res = client.patch(f"/admin/materials/{flour.id}", headers=auth(store_manager),
                       json={"unit": "ml"})
    assert res.status_code == 200, res.text
    assert res.json()["unit"] == "ml"


def test_the_count_cannot_be_patched(client, db, store_manager, boxes):
    """
    The hole this module exists to close. A count changed with no ledger line
    behind it is a number nobody can check.
    """
    res = client.patch(f"/admin/materials/{boxes.id}", headers=auth(store_manager),
                       json={"stock": 999})
    assert res.status_code == 200, res.text
    db.refresh(boxes)
    assert boxes.stock == 40


def test_a_material_with_history_cannot_be_deleted(client, store_manager, flour):
    client.post(f"/admin/materials/{flour.id}/receive", headers=auth(store_manager),
                json={"quantity": 1, "unit": "kg"})
    res = client.delete(f"/admin/materials/{flour.id}", headers=auth(store_manager))
    assert res.status_code == 409, res.text
    assert "Switch it off instead" in res.json()["detail"]


def test_a_material_that_never_moved_can_be_deleted(client, store_manager, flour):
    assert client.delete(f"/admin/materials/{flour.id}",
                         headers=auth(store_manager)).status_code == 204


# ─── KEPT APART FROM THE SHOP FRONT ───────────────────


def test_raw_materials_are_not_on_the_sold_out_screen(client, db, admin, flour, boxes):
    """
    stock_service._MODELS drives that screen, the dashboard tile and the
    /admin/inventory/{kind} endpoints, every one of which is about something
    a customer can be told is sold out. Flour is not.
    """
    res = client.get("/admin/inventory", headers=auth(admin))
    assert res.status_code == 200, res.text
    assert all(i["kind"] != "material" for i in res.json())
    assert "Refined flour" not in [i["name"] for i in res.json()]


def test_a_material_cannot_be_marked_sold_out_through_the_inventory_route(
    client, admin, flour,
):
    """RawMaterial has no sold_out column; this used to be a 500 waiting."""
    res = client.patch(f"/admin/inventory/material/{flour.id}/sold-out",
                       headers=auth(admin), json={"sold_out": True})
    assert res.status_code == 400, res.text
    assert "material" in res.json()["detail"]


def test_the_marketing_ingredients_table_is_a_different_thing(client, db, admin, flour):
    db.add(Ingredient(name="Belgian chocolate", category="chocolate", is_active=True))
    db.commit()

    showcase = [i["name"] for i in client.get("/ingredients").json()]
    assert showcase == ["Belgian chocolate"]
    assert "Refined flour" not in showcase

    store = [m["name"] for m in client.get("/admin/materials", headers=auth(admin)).json()]
    assert store == ["Refined flour"]


def test_the_dashboard_counts_the_store_room_separately(client, db, admin, flour, boxes):
    client.post(f"/admin/materials/{boxes.id}/use", headers=auth(admin),
                json={"quantity": 25, "unit": "pcs"})      # 15, under 20 → low

    res = client.get("/dashboard/stats", headers=auth(admin))
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["materials_out"] == 1          # flour, never received
    assert body["materials_low"] == 1          # the boxes
    # And it has not leaked into the menu's numbers.
    assert body["out_of_stock_items"] == 0


def test_the_ledger_is_shared_but_filtered(client, db, admin, store_manager, flour):
    """
    One table, so the discipline is shared rather than re-implemented — but
    the store room's history is not the shop front's.
    """
    client.post(f"/admin/materials/{flour.id}/receive", headers=auth(store_manager),
                json={"quantity": 1, "unit": "kg"})

    assert len(stock_service.movements(db, kind="material")) == 1
    assert stock_service.movements(db, kind="product") == []

    shown = client.get("/admin/inventory/movements", headers=auth(admin)).json()
    assert all(m["kind"] != "material" for m in shown) or shown == []
