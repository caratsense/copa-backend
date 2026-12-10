"""
Which photographs exist for a product, for the backend's own use.

GENERATED from cake-oclock-frontend/src/lib/product-images.ts by
scripts/sync_product_photos.py. Do not hand-edit: regenerate it.

The cake photography lives in the frontend repository as static files and is
mapped to products by name there; products.image_url is NULL for all 64
products in production. That is fine for the website, which does the lookup
in the browser, but the WhatsApp messages are sent from here - so without
this table the backend cannot tell which picture belongs to which cake.

Two pictures per cake where both were shot: the decorated outside, and the
cake cut open with a slice lifted out. The second is the one the kitchen and
the customer actually want - how many layers, what is between them, whether
the filling is what the name promised.

Paths are relative to PUBLIC_SITE_URL. They are WebP, which Meta refuses for
a WhatsApp image, so everything here goes through wa_media.jpeg_for_whatsapp
before it is sent.
"""

OUTSIDE: dict[str, str] = {
    "Belgian Chocolate Cake": "/cakes/belgian-chocolate-cake.webp",
    "Belgian Chocolate Orange Crumble Cake": "/cakes/belgian-chocolate-orange-crumble-cake.webp",
    "Belgian Chocolate Coffee Cake With Cinnamon Roll": "/cakes/belgian-chocolate-coffee-cake-cinnamon-roll.webp",
    "Belgian Chocolate Hazelnut Brownie Cake": "/cakes/belgian-chocolate-hazelnut-brownie-cake.webp",
    "Belgian Chocolate Salted Caramel Cake With Roasted Pecan & Crumble": "/cakes/belgian-chocolate-salted-caramel-cake.webp",
    "Tiramisu Cake": "/cakes/tiramisu-cake.webp",
    "Vanilla Salted Caramel Cake With Plain Crumble": "/cakes/vanilla-salted-caramel-cake.webp",
    "Raspberry Pistachio White Chocolate Cake": "/cakes/raspberry-pistachio-white-chocolate-cake.webp",
    "Vanilla Cookie Cream Cake": "/cakes/vanilla-cookie-cream-cake.webp",
    "Vanilla Pineapple Cake": "/cakes/vanilla-pineapple-cake.webp",
    "Vanilla Chocolate Pineapple Cake": "/cakes/vanilla-chocolate-pineapple-cake.webp",
    "Blueberry Lemon Curd Cake": "/cakes/blueberry-lemon-curd-cake.webp",
    "Vanilla Butterscotch Cake": "/cakes/vanilla-butterscotch-cake.webp",
    "Chiffon Fresh Fruit Milk Cake": "/cakes/chiffon-fresh-fruit-milk-cake.webp",
    "Jack Of All Treats": "/seasonal/jack-of-all-treats.webp",
    "Full House": "/seasonal/full-house.webp",
    "Shahi Tukda Tres Leches": "/seasonal/shahi-tukda-tres-leches.webp",
    "Matilda Cake": "/seasonal/matilda-cake.webp",
    "Jackpot": "/seasonal/jackpot.webp",
    "Queen Of Hearts": "/seasonal/queen-of-hearts.webp",
    "A Sweet Deal": "/seasonal/a-sweet-deal.webp",
    "Classic Apple Pie": "/bakes/classic-apple-pie.webp",
    "Banana Chocolate Walnut": "/bakes/banana-chocolate-walnut.webp",
    "Chilli Cheese Garlic Babka": "/bakes/chilli-cheese-garlic-babka.webp",
    "Classic Vanilla Bean Chocolate Eclair": "/bakes/classic-vanilla-bean-chocolate-eclair.webp",
    "Coffee Chocolate Hazelnut Choux Au Craquelin": "/bakes/coffee-chocolate-hazelnut-choux.webp",
    "Whole Wheat Dates & Walnut Tea Cake": "/bakes/whole-wheat-dates-walnut-tea-cake.webp",
    "Dog Cake - 500gm": "/bakes/dog-cake-kibble-top.webp",
    "Dog Cake - 1kg": "/bakes/dog-cake-bone-top.webp",
    "Chocolate Walnut Brownies": "/bakes/chocolate-walnut-brownies.webp",
    "Basque Cheesecake": "/bakes/basque-cheesecake.webp",
    "Biscoff Cheesecake": "/bakes/biscoff-cheesecake.webp",
    "Chocolate Whipped Caramel Crumble Pudding": "/bakes/chocolate-caramel-crumble-pudding.webp",
    "Cinnamon Babka": "/bakes/cinnamon-babka.webp",
    "Pesto Babka": "/bakes/pesto-babka.webp",
    "Baileys Coffee Mousse Cake": "/cakes/baileys-coffee-mousse-cake.webp",
    "Chocolate Coffee Baileys Mousse Cake Tub": "/cakes/baileys-coffee-mousse-cake.webp",
    "Vanilla Bean Strawberry Choux Pastry": "/seasonal/vanilla-bean-strawberry-choux-pastry.webp",
    "Cinnamon Roll": "/seasonal/cinnamon-roll.webp",
    "Vanilla Strawberry Cloud Cake": "/seasonal/vanilla-strawberry-cloud-cake.webp",
    "Chocolate Strawberry Cloud Cake": "/seasonal/chocolate-strawberry-cloud-cake.webp",
    "Apple Crumble Tea Cake": "/seasonal/apple-crumble-tea-cake.webp",
    "Chocolate Strawberry Brownie": "/seasonal/chocolate-strawberry-brownie.webp",
    "White Chocolate Strawberry Pistachio Crumble Cake": "/seasonal/white-chocolate-strawberry-pistachio-crumble-cake.webp",
    "Chocolate Strawberry Pudding": "/seasonal/chocolate-strawberry-pudding.webp",
    "Banana Strawberry Pie": "/seasonal/banana-strawberry-pie.webp",
    "Christmas Plum Cake": "/seasonal/christmas-plum-cake.webp",
}

INSIDE: dict[str, str] = {
    "Belgian Chocolate Cake": "/cakes/belgian-chocolate-cake-slice.webp",
    "Belgian Chocolate Orange Crumble Cake": "/cakes/belgian-chocolate-orange-crumble-cake-slice.webp",
    "Belgian Chocolate Coffee Cake With Cinnamon Roll": "/cakes/belgian-chocolate-coffee-cake-cinnamon-roll-slice.webp",
    "Belgian Chocolate Hazelnut Brownie Cake": "/cakes/belgian-chocolate-hazelnut-brownie-cake-slice.webp",
    "Belgian Chocolate Salted Caramel Cake With Roasted Pecan & Crumble": "/cakes/belgian-chocolate-salted-caramel-cake-slice.webp",
    "Tiramisu Cake": "/cakes/tiramisu-cake-slice.webp",
    "Vanilla Salted Caramel Cake With Plain Crumble": "/cakes/vanilla-salted-caramel-cake-slice.webp",
    "Raspberry Pistachio White Chocolate Cake": "/cakes/raspberry-pistachio-white-chocolate-cake-slice.webp",
    "Vanilla Cookie Cream Cake": "/cakes/vanilla-cookie-cream-cake-slice.webp",
    "Vanilla Pineapple Cake": "/cakes/vanilla-pineapple-cake-slice.webp",
    "Vanilla Chocolate Pineapple Cake": "/cakes/vanilla-chocolate-pineapple-cake-slice.webp",
    "Blueberry Lemon Curd Cake": "/cakes/blueberry-lemon-curd-cake-slice.webp",
    "Vanilla Butterscotch Cake": "/cakes/vanilla-butterscotch-cake-slice.webp",
    "Chiffon Fresh Fruit Milk Cake": "/cakes/chiffon-fresh-fruit-milk-cake-slice.webp",
    "Basque Cheesecake": "/bakes/basque-cheesecake-slice.webp",
    "Biscoff Cheesecake": "/bakes/biscoff-cheesecake-slice.webp",
    "Cinnamon Babka": "/bakes/cinnamon-babka-slice.webp",
    "Pesto Babka": "/bakes/pesto-babka-from-above.webp",
    "Baileys Coffee Mousse Cake": "/cakes/baileys-coffee-mousse-cake-slice.webp",
    "Chocolate Coffee Baileys Mousse Cake Tub": "/cakes/baileys-coffee-mousse-cake-slice.webp",
    "Vanilla Bean Strawberry Choux Pastry": "/seasonal/vanilla-bean-strawberry-choux-pastry-slice.webp",
    "Vanilla Strawberry Cloud Cake": "/seasonal/vanilla-strawberry-cloud-cake-slice.webp",
    "Chocolate Strawberry Cloud Cake": "/seasonal/chocolate-strawberry-cloud-cake-slice.webp",
    "Apple Crumble Tea Cake": "/seasonal/apple-crumble-tea-cake-slice.webp",
    "Chocolate Strawberry Pudding": "/seasonal/chocolate-strawberry-pudding-slice.webp",
    "Banana Strawberry Pie": "/seasonal/banana-strawberry-pie-slice.webp",
    "Christmas Plum Cake": "/seasonal/christmas-plum-cake-slice.webp",
    "Chocolate Strawberry Brownie": "/seasonal/chocolate-strawberry-brownie-boxed.webp",
    "White Chocolate Strawberry Pistachio Crumble Cake": "/seasonal/white-chocolate-strawberry-pistachio-crumble-cake-from-above.webp",
}


def for_product(name: str | None) -> tuple[str | None, str | None]:
    """The (outside, inside) paths for a product name, either of which may be None."""
    if not name:
        return None, None
    key = name.strip()
    return OUTSIDE.get(key), INSIDE.get(key)
