"""
What the shop buys, as opposed to what it sells.

Flour, butter, cream, boxes, cake boards, candles. None of it is on the menu,
none of it has a price a customer sees, and none of it can be "sold out" —
running out of flour does not take a cake off the website, it means somebody
has to go to the market. That is a different question from the one
app/models/stock.py answers, which is why this is a different table.

NOT `ingredients`. That table already exists and is marketing: a carousel of
Belgian chocolate and Amul butter with a story attached, sorted for display.
It has no quantity and never will. Putting a kilogram count on a row whose job
is to say "we use good vanilla" would mean the About page and the store room
share a table, and the first person to deactivate a slow-moving photograph
would take the flour count off the shelf with it.

WHY THE QUANTITY IS AN INTEGER
------------------------------
Half a kilo of butter is real, so the obvious column is a float. It is stored
as an integer anyway, in the smallest unit the material is counted in — grams,
millilitres or pieces — because the alternative is drift. A float count that
is added to and subtracted from a few times a day, every day, stops matching
the shelf by amounts too small to notice and too persistent to explain, and
the whole point of a count is that somebody can trust it.

So 2.5 kg of butter is 2500, and the only place kilograms exist is the screen
and the API that feeds it. app/services/material_service.py does that
conversion in one function, in both directions.
"""

from sqlalchemy import Boolean, Column, DateTime, Integer, String, func

from app.db.base import Base


class RawMaterial(Base):
    __tablename__ = "raw_materials"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String, unique=True, nullable=False, index=True)

    # The unit the count is kept in: "g", "ml" or "pcs". Not what anybody
    # types — see material_service.UNITS for what a person may enter and what
    # it converts to.
    unit = Column(String, nullable=False, default="g")

    # In `unit`. Never NULL: a raw material that is not counted is just a note
    # to self, and this table exists to be counted. Zero means none left,
    # which is a fact worth storing rather than an absence.
    stock = Column(Integer, nullable=False, default=0)

    # Low at or below this, in `unit`. Per material rather than the global
    # LOW_STOCK_AT the sellable items share, because "3 left" means nothing
    # here: three cake boxes is nearly out and three grams of vanilla essence
    # is a rounding error. 0 switches the warning off for this material.
    reorder_level = Column(Integer, nullable=False, default=0)

    # Who it comes from, as free text. Not a table: the shop buys flour from
    # whoever has it this week, and a suppliers table nobody maintains is
    # worse than a line of text somebody actually fills in.
    supplier = Column(String, nullable=True)
    note = Column(String, nullable=True)

    # Stopped buying it. The row stays, and so does its history — the ledger
    # is the reason this is a toggle and not a delete.
    is_active = Column(Boolean, nullable=False, server_default="true", default=True)

    created_at = Column(DateTime(timezone=True), server_default=func.now())
