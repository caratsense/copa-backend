"""
AI Message Parser — Professional, Context-Aware
=================================================
"""

import httpx
import json
import logging
import tempfile
import os
from app.config import get_settings
settings = get_settings()
logger = logging.getLogger(__name__)

GROQ_CHAT_URL = "https://api.groq.com/openai/v1/chat/completions"
GROQ_WHISPER_URL = "https://api.groq.com/openai/v1/audio/transcriptions"
SITE = settings.WHATSAPP_TRACKING_BASE_URL.replace("/track", "") if settings.WHATSAPP_TRACKING_BASE_URL else "cakeoclock.co.in"


def transcribe_voice(audio_url: str) -> str:
    if not settings.GROQ_API_KEY:
        return ""
    try:
        audio_resp = httpx.get(audio_url, headers={"Authorization": f"Bearer {settings.WHATSAPP_TOKEN}"}, timeout=30, follow_redirects=True)
        if audio_resp.status_code != 200:
            return ""
        with tempfile.NamedTemporaryFile(suffix=".ogg", delete=False) as f:
            f.write(audio_resp.content)
            path = f.name
        with open(path, "rb") as af:
            resp = httpx.post(GROQ_WHISPER_URL, headers={"Authorization": f"Bearer {settings.GROQ_API_KEY}"},
                files={"file": ("voice.ogg", af, "audio/ogg")},
                data={"model": settings.GROQ_TRANSCRIBE_MODEL, "language": "hi",
                      "response_format": "json"}, timeout=30)
        os.unlink(path)
        if resp.status_code == 200:
            text = resp.json().get("text", "").strip()
            logger.info(f"[VOICE] Transcribed: {text}")
            return text
        return ""
    except Exception as e:
        logger.error(f"[VOICE] Error: {e}")
        return ""


def get_audio_url(media_id: str) -> str:
    try:
        resp = httpx.get(f"https://graph.facebook.com/v21.0/{media_id}",
            headers={"Authorization": f"Bearer {settings.WHATSAPP_TOKEN}"}, timeout=10)
        return resp.json().get("url", "")
    except:
        return ""


def parse_message(message: str, role: str, context: dict) -> dict:
    quick = _quick_match(message, role, context)
    if quick:
        return quick
    if settings.GROQ_API_KEY:
        try:
            return _groq_parse(message, role, context)
        except Exception as e:
            # The body, not just the status line. Groq puts the actual reason
            # in there - a retired model id, a prompt it would not answer, or
            # "max completion tokens reached before generating a valid
            # document" - and str(HTTPStatusError) carries none of it. Every
            # one of those reads as a bare 400 in the log, which is how the
            # parser managed to be broken without anybody being able to see
            # why from the logs alone.
            body = getattr(getattr(e, "response", None), "text", "")
            logger.error("[AI] Groq failed for role=%s step=%s: %s %s",
                         role, context.get("step"), e, body[:500])
    else:
        # Not a warning anyone can act on at runtime, but the difference
        # between "the assistant is broken" and "the assistant was never
        # switched on" is the first thing asked when the bot goes quiet.
        logger.warning("[AI] GROQ_API_KEY is not set - no question can be answered")
    return {"action": "UNKNOWN"}


def _quick_match(message: str, role: str, context: dict) -> dict | None:
    msg = message.strip().upper()
    step = context.get("step", "IDLE")

    # NOTE: "STOP" is deliberately absent — it means "unsubscribe", and is
    # handled upstream in the webhook before any command routing. Treating it as
    # order-cancel meant opt-out requests were silently ignored.
    if msg in ("CANCEL", "EXIT"):
        return {"action": "CANCEL_ORDER"}
    if msg in ("CONFIRM", "YES"):
        return {"action": "CONFIRM_ORDER"}
    if msg in ("SKIP", "NO"):
        return {"action": "SKIP"}

    if msg.isdigit():
        num = int(msg)
        if role == "customer":
            if step in (None, "IDLE"):
                if num == 1: return {"action": "START_ORDER"}
                if num == 2: return {"action": "CHECK_STATUS"}
                if num == 3: return {"action": "VIEW_MENU"}
            elif step == "AWAITING_STATUS_ID":
                return {"action": "STATUS_ORDER_ID", "order_id": num}
            elif step == "CANCEL_WHICH":
                # Which of several orders to call off. A bare number here is
                # an order id, not a menu position - without this it fell
                # through to the model, which had no idea what was being
                # chosen and answered a question nobody asked.
                return {"action": "CANCEL_PICK", "order_id": num}
            elif step in ("SELECT_CATEGORY", "SELECT_PRODUCT", "SELECT_SIZE",
                          "SELECT_FLAVOR", "SELECT_DATE", "SELECT_TIME"):
                return {"action": "SELECT_OPTION", "value": num}

    # Customer greetings → always use welcome template
    if role == "customer" and step in (None, "IDLE"):
        if msg in ("HI", "HELLO", "HEY", "START", "NAMASTE", "HOLA"):
            return {"action": "WELCOME"}
        if msg in ("MENU", "3"):
            return {"action": "VIEW_MENU"}
        # The narrow intents are tested BEFORE the broad one.
        #
        # The broad one is a substring test for "ORDER", and that word is in
        # "cancel my order" and "where is my order" as surely as it is in "I
        # want to order a cake". It used to sit first, so it answered all
        # three the same way: somebody asking where their cake was got a
        # category list, and somebody trying to cancel had a second order
        # opened on top of the one they wanted rid of. The CHECK_STATUS test
        # underneath it was close to unreachable - even "order status" never
        # got that far.
        #
        # It also meant the AI never saw any of these. _quick_match returning
        # a hit is what stops parse_message asking Groq, so the model's
        # judgement was being pre-empted by the crudest rule in the file.
        if "CANCEL" in msg:
            return {"action": "CANCEL_ORDER"}
        # "WHERE" on its own is not here: "where are you located" is a
        # question about the shop, not about an order, and belongs to the AI.
        if (any(w in msg for w in ("STATUS", "TRACK", "KAHAN"))
                or any(p in msg for p in ("WHERE IS MY", "WHERE'S MY", "WHERES MY"))):
            return {"action": "CHECK_STATUS"}
        # A question is not an order.
        #
        # "ORDER" and "CAKE" are in "what is the price of a 1kg chocolate
        # cake" as surely as they are in "I want to order a cake", and the
        # rule below answered both by opening an order form. So the commonest
        # question a bakery is asked - how much is it - was never once
        # answered; it was met with "which category would you like?".
        #
        # Returning None rather than an action hands the message to the model,
        # which is the only thing here that can answer a question. The broad
        # rule keeps everything it was ever right about: "cake chahiye",
        # "I want to order", "buy".
        if _looks_like_a_question(msg):
            return None
        if any(w in msg for w in ("ORDER", "CAKE", "BUY", "CHAHIYE", "KARNA")):
            return {"action": "START_ORDER"}

    if role == "baker":
        words = msg.split()
        oid = next((int(w) for w in words if w.isdigit()), None)
        if any(w in msg for w in ("START", "BEGIN", "SHURU")) and oid: return {"action": "BAKER_START", "order_id": oid}
        if any(w in msg for w in ("DONE", "COMPLETE", "HO GAYA", "TAYYAR")) and oid: return {"action": "BAKER_DONE", "order_id": oid}
        if msg in ("QUEUE", "ORDERS"): return {"action": "BAKER_QUEUE"}

    if role == "rider":
        words = msg.split()
        oid = next((int(w) for w in words if w.isdigit()), None)
        if any(w in msg for w in ("PICKED", "UTHA", "COLLECTED")) and oid: return {"action": "RIDER_PICKED", "order_id": oid}
        if any(w in msg for w in ("DELIVERED", "PAHUNCHA", "DROP")) and oid: return {"action": "RIDER_DELIVERED", "order_id": oid}
        if msg in ("QUEUE", "DELIVERIES"): return {"action": "RIDER_QUEUE"}

    if role == "admin":
        words = msg.split()
        oid = next((int(w) for w in words if w.isdigit()), None)
        if any(w in msg for w in ("APPROVE", "OK", "THEEK")) and oid: return {"action": "ADMIN_APPROVE", "order_id": oid}
        if any(w in msg for w in ("REJECT", "WAPAS")) and oid: return {"action": "ADMIN_REJECT", "order_id": oid}
        if msg.startswith("PAID") and oid: return {"action": "ADMIN_PAID", "order_id": oid}
        if msg.startswith("CANCEL") and oid: return {"action": "ADMIN_CANCEL", "order_id": oid}
        if msg in ("ORDERS", "TODAY", "SUMMARY"): return {"action": "ADMIN_ORDERS"}

    if role == "customer":
        if step == "CAKE_MESSAGE": return {"action": "SET_MESSAGE", "text": message.strip()}
        if step == "DELIVERY_ADDRESS": return {"action": "SET_ADDRESS", "text": message.strip()}

    return None


# Words that make a sentence a question rather than an instruction. Hindi and
# Hinglish included because most of this shop's WhatsApp is written that way,
# and "kitna" is the single most common thing anyone types at a bakery.
#
# Deliberately NOT here: "ORDER", "CAKE", "BUY". Those say what the customer
# wants, not that they are asking something.
_QUESTION_WORDS = (
    "HOW MUCH", "HOW MANY", "HOW LONG", "WHAT", "WHICH", "WHEN", "WHY",
    "DO YOU", "DOES", "CAN I", "CAN YOU", "IS THERE", "ARE THERE", "ANY",
    "KITNA", "KITNE", "KITNI", "KYA", "KAISE", "KAUN",
    "PRICE", "COST", "RATE", "AVAILABLE", "EGGLESS", "SUGAR FREE", "SUGAR-FREE",
)


def _looks_like_a_question(msg: str) -> bool:
    """
    Whether this reads as a question, on an already-uppercased message.

    A question mark settles it. Without one - and most people do not punctuate
    on WhatsApp - the leading words are what distinguish "kitna hai" from
    "cake chahiye".
    """
    return "?" in msg or any(w in msg for w in _QUESTION_WORDS)


def _menu_for_prompt(products: list[dict]) -> str:
    """
    The menu as the assistant is allowed to describe it.

    It used to be `json.dumps(products[:8])`: eight raw rows, carrying no
    dietary information at all because the catalogue never collected any. So
    the model, asked "do you have anything eggless?", had nothing to read and
    guessed - and told a customer no, while twenty-five of the sixty-nine
    cakes on sale are eggless.

    Eight was also a quiet cap on the whole menu. Anything from the ninth row
    down did not exist as far as the assistant was concerned.
    """
    if not products:
        return "(menu unavailable - say you will check rather than guessing)"

    lines = []
    for p in products:
        tags = set(p.get("tags") or [])
        notes = []
        if "eggless" in tags:
            notes.append("eggless")
        elif "contains-egg" in tags:
            notes.append("contains egg")
        if "sugar-free" in tags:
            notes.append("sugar-free")
        if "contains-alcohol" in tags:
            notes.append("contains alcohol")

        options = [o for o in (p.get("options") or []) if o.get("price")]
        if options:
            price = ", ".join(f"{o['label']} Rs{o['price']:.0f}" for o in options)
        else:
            per_kg = "/kg" if p.get("pricing_unit") == "kg" else ""
            price = f"Rs{p.get('base_price', 0):.0f}{per_kg}"

        lines.append(
            f"- {p.get('name')} ({p.get('section', 'More')}): {price}"
            + (f" [{', '.join(notes)}]" if notes else "")
        )
    return "\n".join(lines)


def business_info(db=None) -> str:
    """
    The facts the assistant is allowed to state about the bakery.

    Lifted out of the prompt so what customers get told can be asserted on
    without calling the model. Payment reads "online, in advance" because that
    is what the backend actually accepts: cash on delivery has been withdrawn,
    and POST /payments/create-order refuses any method but ONLINE. The prompt
    used to offer COD, so the assistant promised customers a way to pay that
    the API would then reject.

    There is deliberately NO phone number here. It used to carry the shop's
    line, which meant the assistant would recite it to anyone who asked, and
    the client's instruction is that the owner's number goes only to the
    queries that need her. A model cannot keep that rule — it is one prompt
    away from reciting whatever it was given — so the number is not given to
    it at all, and app/services/wa_escalation.py decides in code when it goes
    out.
    """
    from app.services import store_hours

    # Read, never written down here. This line said "minimum 24 hours advance
    # notice" while the kitchen's actual floor was three, so the assistant
    # spent months turning away same-day orders the kitchen would happily have
    # baked. A number copied into a prompt is a number nobody updates;
    # store_hours owns it, and the checkout and the API already obey it.
    menu_lead = store_hours.MENU_MIN_LEAD_HOURS
    custom_lead = store_hours.CUSTOM_MIN_LEAD_HOURS

    # What the shop is doing this week, not what it does in general. Promising
    # delivery while the kitchen is on collection-only is a promise the
    # customer will quote back.
    fulfilment = "Delivery across Lucknow"
    if db is not None and not store_hours.delivery_enabled(db):
        fulfilment = "Collection from our Lucknow kitchen — delivery is paused"

    return f"""- Founded by Shriya Mahendru
- 40+ flavors, premium handcrafted cakes
- {fulfilment}
- NOTICE, not duration: the customer chooses the delivery date and slot
  themselves. A cake off the menu needs at least {menu_lead} hours' notice;
  a custom cake designed on the website needs at least {custom_lead} hours.
  NEVER say how long delivery "takes", and never quote a window such as
  "2-3 hours" - there is no such promise and the kitchen cannot keep one.
  Give the minimum notice and invite them to pick a slot on the website.
- Website: {SITE}
- Payment: Online (UPI/Card), in advance
- You do NOT have a phone number to give out. If someone asks for a number,
  or to speak to a person, say that you will pass it on and keep helping.
  Never invent one."""


def _groq_parse(message: str, role: str, context: dict) -> dict:
    step = context.get("step", "IDLE")
    products = context.get("products", [])

    system = f"""You are a professional WhatsApp assistant for Cake O' Clock — a premium bakery in Lucknow, India.

BUSINESS INFO:
{business_info(context.get("db"))}

MENU — this is the complete list of what is on sale. If something is not on
it, we do not currently sell it. Prices are in rupees; a cake with sizes is
listed with the price of each size.
{_menu_for_prompt(products)}

NEVER INVENT A FACT. Every price, size, flavour, ingredient, dietary claim and
timing you state must come from BUSINESS INFO or MENU above. If what the
customer asked is not there, say you will check with the team and offer what
IS there.

DIETARY CLAIMS are the ones that matter most and the ones most often got
wrong. A cake is eggless ONLY if its menu line says [eggless], and contains
egg ONLY if the line says [contains egg]. Roughly half the menu says neither:
for those we have not recorded it, so do NOT infer it from the name, the
flavour, or anything else — say you will confirm with the kitchen.
Listing the cakes that ARE marked eggless is always safe, and there are
plenty of them, so an eggless request is never a reason to turn someone away.

TONE: Professional and courteous. Not overly casual, not robotic. Like a trained bakery staff member. Reply in the same language the customer uses (Hindi/English/Hinglish). Use maximum 1-2 emojis per message. Be concise — no filler text.

LENGTH: keep "reply" under 60 words. This is WhatsApp, and a reply that
lists every cake is one nobody reads. Name two or three and offer more.

ROLE: {role} | STATE: {step}

Return ONLY a JSON object. No markdown, no explanation.

ACTIONS:"""

    if role == "customer":
        system += f"""
For greetings/general: {{"action":"CONVERSATIONAL","reply":"your professional reply using business info above"}}
To start ordering: {{"action":"START_ORDER"}}
To check status: {{"action":"CHECK_STATUS"}}
To view menu: {{"action":"VIEW_MENU"}}
During ordering steps:
  {{"action":"SELECT_PRODUCT_BY_NAME","name":"product name"}}
  {{"action":"SELECT_SIZE_BY_NAME","name":"2kg"}}
  {{"action":"SELECT_FLAVOR_BY_NAME","name":"strawberry"}}
  {{"action":"SET_MESSAGE","text":"Happy Birthday"}}
  {{"action":"SET_ADDRESS","text":"full address"}}
  {{"action":"SET_DATE","value":1}} (1=tomorrow, 2=day after)
  {{"action":"SET_TIME","value":2}} (1=morning, 2=afternoon, 3=evening)
  {{"action":"CONFIRM_ORDER"}}
  {{"action":"CANCEL_ORDER"}}
  {{"action":"SKIP"}}
  {{"action":"SELECT_OPTION","value":number}}
For questions about menu/price/delivery/timing: {{"action":"CONVERSATIONAL","reply":"answer using business info"}}

IMPORTANT: If someone asks a question (suggest, price, timing, delivery, flavors), use CONVERSATIONAL with a helpful professional reply. Only use START_ORDER if they clearly want to place an order."""
    elif role == "baker":
        system += """
{"action":"BAKER_START","order_id":N}
{"action":"BAKER_DONE","order_id":N}
{"action":"BAKER_QUEUE"}
{"action":"CONVERSATIONAL","reply":"helpful reply"}"""
    elif role == "rider":
        system += """
{"action":"RIDER_PICKED","order_id":N}
{"action":"RIDER_DELIVERED","order_id":N}
{"action":"RIDER_QUEUE"}
{"action":"CONVERSATIONAL","reply":"helpful reply"}"""
    elif role == "admin":
        system += """
{"action":"ADMIN_APPROVE","order_id":N}
{"action":"ADMIN_REJECT","order_id":N}
{"action":"ADMIN_PAID","order_id":N}
{"action":"ADMIN_CANCEL","order_id":N}
{"action":"ADMIN_ORDERS"}
{"action":"CONVERSATIONAL","reply":"helpful reply"}"""

    body = {"model": settings.GROQ_CHAT_MODEL,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": message}],
            "temperature": 0.15,
            # 300 was not enough, and it failed in the worst way: the
            # model wrote a long reply, ran out mid-object, and Groq
            # rejected the whole call with 400 json_validate_failed -
            # "max completion tokens reached before generating a valid
            # document". The customer got the generic welcome instead of
            # an answer, and the log said the request was invalid rather
            # than too long.
            #
            # It only became reachable once questions were routed here,
            # as they should be: a price question against a sixty-cake
            # menu is exactly the reply that runs long. This cap is the
            # backstop; the word limit in the prompt is what is meant to
            # keep replies short.
            "max_tokens": 700,
            # Ask Groq for JSON rather than hoping for it. The reply is parsed
            # with json.loads, so a model that explains itself first, or wraps
            # the object in prose, breaks the bot as surely as a retired model
            # does. The fence-stripping below stays as a second line.
            "response_format": {"type": "json_object"}}
    # Only when it is set, and only reasoning models accept it at all.
    if settings.GROQ_REASONING_EFFORT:
        body["reasoning_effort"] = settings.GROQ_REASONING_EFFORT

    resp = httpx.post(
        GROQ_CHAT_URL,
        headers={"Authorization": f"Bearer {settings.GROQ_API_KEY}",
                 "Content-Type": "application/json"},
        json=body, timeout=10)
    resp.raise_for_status()
    text = resp.json()["choices"][0]["message"]["content"]
    text = text.strip().removeprefix("```json").removeprefix("```").removesuffix("```").strip()
    return json.loads(text)
