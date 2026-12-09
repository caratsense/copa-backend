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
            logger.error(f"[AI] Groq failed: {e}")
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


def business_info() -> str:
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
    return f"""- Founded by Shriya Mahendru
- 40+ flavors, premium handcrafted cakes
- Delivery across Lucknow
- Orders require minimum 24 hours advance notice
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
{business_info()}

MENU: {json.dumps(products[:8]) if products else "Fetching..."}

TONE: Professional and courteous. Not overly casual, not robotic. Like a trained bakery staff member. Reply in the same language the customer uses (Hindi/English/Hinglish). Use maximum 1-2 emojis per message. Be concise — no filler text.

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

    resp = httpx.post(GROQ_CHAT_URL,
        headers={"Authorization": f"Bearer {settings.GROQ_API_KEY}", "Content-Type": "application/json"},
        json={"model": settings.GROQ_CHAT_MODEL,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": message}],
            "temperature": 0.15, "max_tokens": 300,
            # Ask Groq for JSON rather than hoping for it. The reply is parsed
            # with json.loads, so a model that explains itself first, or wraps
            # the object in prose, breaks the bot as surely as a retired model
            # does. The fence-stripping below stays as a second line.
            "response_format": {"type": "json_object"}}, timeout=10)
    resp.raise_for_status()
    text = resp.json()["choices"][0]["message"]["content"]
    text = text.strip().removeprefix("```json").removeprefix("```").removesuffix("```").strip()
    return json.loads(text)
