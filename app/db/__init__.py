from .base import Base
from .session import get_db, engine, SessionLocal

# Import all models so Base.metadata knows about every table.
# When you add a new model file, add its import here.
from app.models.user import User  # noqa
from app.models.menu_section import MenuSection  # noqa
from app.models.product import Product  # noqa
from app.models.product_option import ProductOption  # noqa
from app.models.cake_enquiry import CakeEnquiry  # noqa
from app.models.pricing import SizeRule, FlavorRule, DesignRule, AddonRule, RushRule  # noqa
from app.models.delivery import DeliveryZone  # noqa
from app.models.order import Order  # noqa
from app.models.order_item import OrderItem  # noqa
from app.models.event import OrderEvent  # noqa
from app.models.shift import Shift  # noqa
from app.models.order_attachment import OrderAttachment  # noqa
from app.models.coupon import Coupon  # noqa
from app.models.ingredient import Ingredient  # noqa
from app.models.review import Review  # noqa
from app.models.site_settings import SiteSettings  # noqa
from app.models.trusted_device import TrustedDevice  # noqa
from app.models.address import Address  # noqa
from app.models.extra import Extra  # noqa
from app.models.whatsapp_message import WhatsAppMessage  # noqa
from app.models.stock_movement import StockMovement  # noqa
# Not optional, and not merely tidy. start.sh creates the tables in its own
# python process, which imports this module and nothing else - so a model
# missing from this list is a table that process does not create, while it
# still prints "Tables created". raw_materials survived only because
# app.main imports the materials router, registering it in time for the
# second create_all in the lifespan. That is ordering, not a guarantee.
from app.models.raw_material import RawMaterial  # noqa

__all__ = ["Base", "get_db", "engine", "SessionLocal"]
