"""
Create, in Meta, the message templates this codebase expects to exist.

WHY THIS EXISTS
---------------
A template that is written in app/services/wa_templates.py but never created
in WhatsApp Manager fails at send time with

    (#132001) template name (order_ready_for_pickup) does not exist in en

and fails that way for ever, silently, for every customer. On 27 November 2026
the shop had five such templates and nineteen failed messages behind them. The
worst was order_ready_for_pickup: since 30 October, no customer collecting an
order had been told it was ready.

Nothing in the code could have caught that — the templates are right here, and
look fine. The only authority on whether a template exists is Meta, which is
what this script asks.

WHAT IT DOES
------------
Reads the template registry, asks Meta which of them exist, and submits the
ones that do not. Everything already there is left alone, so running it twice
is safe and running it after adding one template creates only that one.

Submitting is not publishing: Meta reviews each template, usually within
minutes, and the status comes back PENDING before it becomes APPROVED. A
rejected template has to be reworded, which is a decision for a person.

USAGE
-----
    python -m scripts.create_wa_templates --waba <id> [--apply] [--only key]

Without --apply it prints exactly what it would send and sends nothing. The
WhatsApp Business Account id is on Meta's API Setup page; it is an identifier
rather than a secret, but the token this uses is read from the environment and
is never printed.
"""
from __future__ import annotations

import argparse
import json
import sys

import httpx

from app.config import get_settings
from app.services.wa_templates import TEMPLATES, get as resolve

# Order updates a customer asked for by placing an order, and the shop's own
# notifications about them. Not marketing: none of these sells anything, and a
# template in the wrong category is rejected or priced wrongly.
CATEGORY = "UTILITY"

# One plausible value per placeholder, which Meta requires in order to review
# a template that has any. Deliberately realistic — a reviewer reading
# "{{1}} {{2}}" filled with "test test" has no idea what the message is for.
EXAMPLES: dict[str, list[str]] = {
    "customer_name": "Shilpa",
    "order_id": "55",
    "amount_due": "Rs 1,700",
    "pay_link": "https://cakeoclock.co.in/orders/55",
    "pickup_details": "Cake O' Clock, Gomti Nagar, Lucknow",
    "slot": "Friday 28 November, 2:00 pm",
    "items": "1x Whole Wheat Dates & Walnut Tea Cake",
    "photo_url": "https://cakeoclock.co.in/proof/55.jpg",
    "customer_phone": "+91 70804 19999",
    "delivery_time": "Friday 28 November, 2:00 pm",
    "rider_name": "Rahul",
    "address": "3/41 Vivek Khand, Gomti Nagar",
    "reason": "Nobody was at the address",
    "baker_name": "Bina",
    "status": "In the kitchen",
    "product_name": "Belgian Chocolate Cake",
    "view": "inside - cut open",
}


def body_text(fallback: str) -> str:
    """
    The registry's fallback text, in Meta's placeholder spelling.

    The fallback is written for a plain-text message and uses {1}; a template
    body uses {{1}}. Keeping one source for both is the point — a template
    whose approved wording has drifted from the fallback is a message that
    reads differently depending on whether Meta happened to accept it.
    """
    out = fallback
    for n in range(1, 11):
        out = out.replace("{%d}" % n, "{{%d}}" % n)
    return out.strip()


# A real cake, for the sample picture Meta wants before it will review an
# image template. Any JPEG would pass review; a cake makes the reviewer's job
# obvious and matches what the template will actually carry.
# Deliberately one of the JPEGs the site already serves rather than the WebP
# set: then this script needs no image library, and can be run from the
# deployed container before the release that adds one.
SAMPLE_PICTURE = "/blueberrylemoncurdcake.jpeg"


def sample_jpeg_bytes() -> bytes:
    """
    The sample picture as JPEG bytes.

    Fetched from the website. Converted only if it has to be: Meta accepts
    JPEG and PNG, so a source that is already one is sent as it stands and
    this script stays runnable without an image library.
    """
    s = get_settings()
    url = (s.PUBLIC_SITE_URL or "").rstrip("/") + SAMPLE_PICTURE
    raw = httpx.get(url, timeout=30, follow_redirects=True)
    raw.raise_for_status()
    if raw.headers.get("content-type", "").lower() in ("image/jpeg", "image/png"):
        return raw.content

    import io as _io

    from PIL import Image

    picture = Image.open(_io.BytesIO(raw.content)).convert("RGB")
    picture.thumbnail((1600, 1600), Image.LANCZOS)
    buffer = _io.BytesIO()
    picture.save(buffer, format="JPEG", quality=85, optimize=True)
    return buffer.getvalue()


def header_handle(token: str, version: str, app_id: str) -> str:
    """
    Upload the sample picture and return the handle that identifies it.

    An image template cannot be submitted with a plain URL as its example:
    Meta wants the file itself, through the resumable upload API, and gives
    back a handle to quote in the template. Two calls - open a session, then
    send the bytes. Note the OAuth scheme on the second: a Bearer header is
    refused there, which is the one trap in this.
    """
    data = sample_jpeg_bytes()

    opened = httpx.post(
        f"https://graph.facebook.com/{version}/{app_id}/uploads",
        params={"file_length": len(data), "file_type": "image/jpeg"},
        headers={"Authorization": f"Bearer {token}"}, timeout=30,
    )
    opened.raise_for_status()
    session = opened.json()["id"]

    sent = httpx.post(
        f"https://graph.facebook.com/{version}/{session}",
        headers={"Authorization": f"OAuth {token}", "file_offset": "0"},
        content=data, timeout=60,
    )
    sent.raise_for_status()
    return sent.json()["h"]


def payload_for(key: str, handle: str | None = None) -> dict:
    t = resolve(key)
    text = body_text(t.fallback or "")
    examples = [EXAMPLES.get(v, v.replace("_", " ").title()) for v in t.variables]
    body: dict = {"type": "BODY", "text": text}
    if t.variables:
        body["example"] = {"body_text": [examples]}
    components: list[dict] = []
    if getattr(t, "header_image", False):
        if not handle:
            raise SystemExit(f"{key} has an image header but no sample was uploaded")
        components.append({"type": "HEADER", "format": "IMAGE",
                           "example": {"header_handle": [handle]}})
    components.append(body)
    return {
        "name": t.meta_name,
        "language": get_settings().WHATSAPP_TEMPLATE_LANG,
        "category": CATEGORY,
        "components": components,
    }


def existing(waba: str, token: str, version: str) -> set[tuple[str, str]]:
    """Every (name, language) Meta already holds for this account."""
    found: set[tuple[str, str]] = set()
    url = f"https://graph.facebook.com/{version}/{waba}/message_templates"
    params = {"limit": 200, "fields": "name,language,status"}
    while url:
        r = httpx.get(url, params=params, headers={"Authorization": f"Bearer {token}"},
                      timeout=30)
        r.raise_for_status()
        data = r.json()
        for row in data.get("data", []):
            found.add((row.get("name"), row.get("language")))
            print(f"    have  {row.get('name'):<32} {row.get('language'):<7} {row.get('status')}")
        url = (data.get("paging") or {}).get("next")
        params = None
    return found


def owns_our_number(waba: str, token: str, version: str, phone_id: str) -> tuple[bool, list[str]]:
    """
    Does this account actually own the number the shop sends from?

    Worth asking before submitting anything. A Meta app can have several
    numbers attached - typically the real one and Meta's +1 555 test number -
    and the API Setup page shows a *different* Business Account id depending on
    which one is selected in the From dropdown. Reading the id while the test
    number is selected gives a real, valid, authenticating account id that
    holds none of this shop's templates. Submitting into it would create
    twenty-two templates on a sandbox account and none where they are needed.
    """
    r = httpx.get(
        f"https://graph.facebook.com/{version}/{waba}/phone_numbers",
        params={"fields": "id,display_phone_number,verified_name"},
        headers={"Authorization": f"Bearer {token}"}, timeout=30,
    )
    rows = r.json().get("data", [])
    held = [f"{x.get('display_phone_number')} ({x.get('verified_name')})" for x in rows]
    return any(x.get("id") == phone_id for x in rows), held


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--waba", required=True, help="WhatsApp Business Account id")
    ap.add_argument("--apply", action="store_true", help="actually submit; otherwise dry run")
    ap.add_argument("--only", action="append", help="limit to these template keys")
    ap.add_argument("--force", action="store_true",
                    help="submit even if the account does not own our sending number")
    args = ap.parse_args()

    s = get_settings()
    token, version, lang = s.WHATSAPP_TOKEN, s.WHATSAPP_API_VERSION, s.WHATSAPP_TEMPLATE_LANG
    if not token:
        print("WHATSAPP_TOKEN is not set in this environment.")
        return 2

    print(f"Account {args.waba}, language {lang!r}, api {version}")

    mine, held = owns_our_number(args.waba, token, version, s.WHATSAPP_PHONE_ID.strip())
    if not mine:
        print()
        print("  This account does not own the number this shop sends from.")
        print("  Numbers on it:", ", ".join(held) or "none")
        print("  Templates created here would never be used. On Meta's API Setup")
        print("  page, set the From dropdown to the shop's own number first: the")
        print("  Business Account id shown changes with it.")
        if not args.force:
            return 2
        print("  --force given; continuing anyway.")
    else:
        print("  Confirmed: this account owns the number the shop sends from.")
    print("  Asking Meta what already exists:")
    have = existing(args.waba, token, version)

    keys = args.only or sorted(TEMPLATES)
    missing = [k for k in keys if (resolve(k).meta_name, lang) not in have]
    if not missing:
        print("\nNothing to do: every template this code sends already exists.")
        return 0

    print(f"\n{len(missing)} to create: {', '.join(missing)}")
    # One upload serves every image template in this run.
    handle = None
    if any(getattr(resolve(k), "header_image", False) for k in missing):
        app_id = (s.WHATSAPP_APP_ID or "").strip()
        if not app_id:
            print()
            print("  WHATSAPP_APP_ID is not set, and an image template cannot be")
            print("  submitted without uploading a sample picture through the app.")
            return 2
        handle = header_handle(token, version, app_id) if args.apply else "DRY_RUN_HANDLE"
        print("  sample picture prepared for the image template(s)")

    failures = 0
    for key in missing:
        body = payload_for(key, handle)
        print("\n" + "=" * 66)
        print(json.dumps(body, indent=2, ensure_ascii=False))
        if not args.apply:
            continue
        r = httpx.post(
            f"https://graph.facebook.com/{version}/{args.waba}/message_templates",
            headers={"Authorization": f"Bearer {token}"},
            json=body, timeout=30,
        )
        out = r.json()
        if r.status_code >= 400:
            failures += 1
            print(f"  REFUSED [{r.status_code}] {json.dumps(out.get('error', out))[:400]}")
        else:
            print(f"  submitted: id={out.get('id')} status={out.get('status')}")

    if not args.apply:
        print("\nDry run. Nothing was sent. Add --apply to submit these.")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
