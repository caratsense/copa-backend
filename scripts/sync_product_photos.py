"""
Regenerate app/services/product_photos.py from the frontend's photo map.

WHY THIS EXISTS
---------------
The cake photography lives in the frontend repository as static files under
public/cakes and public/bakes, and is mapped to products by name in
src/lib/product-images.ts. The website resolves that map in the browser, so
nothing ever needed the backend to know about it.

WhatsApp is sent from the backend. Shriya asked for the order to reach the
kitchen with the outside and the inside picture of the cake, and the backend
could not name a single photograph: products.image_url is NULL for all 64
products in production, and the only place the pictures are listed is a
TypeScript file in another repository.

So the table is copied here, by this script rather than by hand, and the
generated module says where it came from. The alternative - the backend
reading the frontend at runtime - is not available: they are separate
services, separately deployed.

WHEN TO RUN IT
--------------
After adding or renaming cake photography in the frontend. A product missing
from the table simply arrives without pictures, so drift degrades quietly
rather than breaking an order.

    python -m scripts.sync_product_photos [--check]

--check exits non-zero if the generated file is out of date, without writing.
"""
from __future__ import annotations

import argparse
import io
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
SOURCE = HERE.parent / "cake-oclock-frontend" / "src" / "lib" / "product-images.ts"
TARGET = HERE / "app" / "services" / "product_photos.py"

NL = "\n"

HEADER = '''"""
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
'''

FOOTER = '''

def for_product(name: str | None) -> tuple[str | None, str | None]:
    """The (outside, inside) paths for a product name, either of which may be None."""
    if not name:
        return None, None
    key = name.strip()
    return OUTSIDE.get(key), INSIDE.get(key)
'''


def entries(src: str, block_name: str) -> list[tuple[str, str]]:
    """The "name": "path" pairs of one object literal, in file order."""
    start = src.index(block_name)
    end = src.index("};", start)
    return re.findall(r'^\s*"([^"]+)":\s*"([^"]+)"', src[start:end], re.M)


def render(pairs: list[tuple[str, str]]) -> str:
    return NL.join('    "%s": "%s",' % (name, path) for name, path in pairs)


def build() -> str:
    src = io.open(SOURCE, encoding="utf-8").read()
    outside = entries(src, "LOCAL_PRODUCT_IMAGES")
    inside = entries(src, "LOCAL_PRODUCT_SLICES")
    if not outside:
        raise SystemExit("found no photographs in %s - has the map been renamed?" % SOURCE)
    parts = [
        HEADER,
        "OUTSIDE: dict[str, str] = {",
        render(outside),
        "}",
        "",
        "INSIDE: dict[str, str] = {",
        render(inside),
        "}",
        FOOTER.rstrip(NL),
        "",
    ]
    return NL.join(parts)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true",
                    help="fail if the generated file is stale; write nothing")
    args = ap.parse_args()

    if not SOURCE.exists():
        print("The frontend repository is not beside this one; nothing to do.")
        print("  looked for:", SOURCE)
        return 0 if args.check else 2

    fresh = build()
    current = io.open(TARGET, encoding="utf-8").read() if TARGET.exists() else ""

    if fresh == current:
        print("product_photos.py is up to date.")
        return 0
    if args.check:
        print("product_photos.py is STALE. Run: python -m scripts.sync_product_photos")
        return 1

    io.open(TARGET, "w", encoding="utf-8", newline=NL).write(fresh)
    print("Wrote", TARGET.relative_to(HERE))
    return 0


if __name__ == "__main__":
    sys.exit(main())
