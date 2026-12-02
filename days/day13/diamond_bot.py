import os
import time
import hmac
import base64                                   # 🆕 to send audio and pictures to Gemini
import hashlib
import threading
from datetime import datetime

import requests
import psycopg
from psycopg.types.json import Jsonb
from flask import Flask, request
from dotenv import load_dotenv
import functools
print = functools.partial(print, flush=True)

# =====================================================================
# 1. SETTINGS
# =====================================================================
load_dotenv()      # on your laptop: reads .env. On Render: does nothing (settings come from Render)
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
WHATSAPP_TOKEN = os.getenv("WHATSAPP_TOKEN")
PHONE_NUMBER_ID = os.getenv("PHONE_NUMBER_ID")
VERIFY_TOKEN = os.getenv("VERIFY_TOKEN")
APP_SECRET = os.getenv("APP_SECRET")          # 🆕 for the wax seal
DATABASE_URL = os.getenv("DATABASE_URL")      # the database address

# 🆕 Day 13 settings
OWNER_PHONE = os.getenv("OWNER_PHONE")                              # e.g. 2348012345678 (no +)
PUBLIC_BASE_URL = os.getenv("PUBLIC_BASE_URL", "").rstrip("/")     # e.g. https://diamond-bot.onrender.com
ALERT_TEMPLATE = os.getenv("ALERT_TEMPLATE", "new_booking_alert")  # the template name in WhatsApp Manager
ALERT_LANG = os.getenv("ALERT_LANG", "en")                          # "en" for English, "en_US" for English (US)

GEMINI_MODEL = "gemini-3.5-flash-lite"
GEMINI_URL = f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent"
GEMINI_HEADERS = {"x-goog-api-key": GEMINI_API_KEY, "Content-Type": "application/json"}

WA_VERSION = "v25.0"
WA_URL = f"https://graph.facebook.com/{WA_VERSION}/{PHONE_NUMBER_ID}/messages"
WA_HEADERS = {"Authorization": f"Bearer {WHATSAPP_TOKEN}", "Content-Type": "application/json"}
GRAPH_URL = f"https://graph.facebook.com/{WA_VERSION}"              # 🆕 for downloading media

# =====================================================================
# 2. BUSINESS DATA
# =====================================================================
nail_services = {
    "gel polish": 5000,
    "acrylic": 8000,
    "french tip": 6000,
    "pedicure": 7000,
    "nail art": 10000,
}

# 🆕 Pictures Diamond can send. Put the files in a folder called "static",
#    next to this file. Flask serves them at PUBLIC_BASE_URL/static/<file name>.
PRICE_LIST_IMAGE = "price-list.jpg"
# Each work photo: (file, the service it is, a short description).
# Diamond can't SEE these pictures, so the description is how she knows
# what "the second one" looks like. ✏️ Confirm each line with the owner.
WORK_PHOTOS = [
    ("work/work1.jpg", "acrylic", "long nude acrylics with black and white French tips and small red hearts"),
    ("work/work2.jpg", "gel polish", "long pink almond acrylics with checkered tips"),
    ("work/work3.jpg", "nail art", "describe this photo here"),
]

# =====================================================================
# 3. 🆕 THE DATABASE
# =====================================================================
def db():
    """Open a connection to the database."""
    return psycopg.connect(DATABASE_URL)


def setup_database():
    """Create the 3 tables if they don't exist yet (safe to run every time)."""
    with db() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS bookings (
                id SERIAL PRIMARY KEY,
                customer TEXT NOT NULL,
                phone TEXT,
                service TEXT NOT NULL,
                booking_date TEXT NOT NULL,
                booking_time TEXT NOT NULL,
                created_at TIMESTAMPTZ DEFAULT now()
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS conversations (
                phone TEXT PRIMARY KEY,
                history JSONB NOT NULL,
                updated_at TIMESTAMPTZ DEFAULT now()
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS processed_messages (
                id TEXT PRIMARY KEY,
                received_at TIMESTAMPTZ DEFAULT now()
            )
        """)
    print("🗄️ Database ready")


setup_database()

# =====================================================================
# 4. TOOLS (now saving to the database)
# =====================================================================
def get_price(service):
    service = service.strip().lower()
    if service not in nail_services:
        return {"found": False, "message": f"We don't offer {service}."}
    return {"found": True, "service": service, "price": nail_services[service]}


def make_booking(customer_name, service, booking_date, booking_time, phone=None):
    service = service.strip().lower()

    if service not in nail_services:
        return {"success": False, "message": f"We don't offer {service}."}

    if "sunday" in booking_date.lower():
        return {"success": False, "message": "We are closed on Sundays. Please choose another day."}

    with db() as conn:
        # Is this slot already taken? (%s placeholders = safe from SQL injection)
        taken = conn.execute(
            """SELECT 1 FROM bookings
               WHERE lower(trim(booking_date)) = lower(trim(%s))
                 AND lower(trim(booking_time)) = lower(trim(%s))""",
            (booking_date, booking_time),
        ).fetchone()

        if taken:
            return {"success": False, "message": "That time is already taken. Please choose another time."}

        row = conn.execute(
            """INSERT INTO bookings (customer, phone, service, booking_date, booking_time)
               VALUES (%s, %s, %s, %s, %s)
               RETURNING id""",
            (customer_name, phone, service, booking_date, booking_time),
        ).fetchone()

    # 🆕 Tell the owner straight away (if this fails, the booking is still saved)
    send_owner_alert(customer_name, service, f"{booking_date}, {booking_time}", phone)

    return {
        "success": True,
        "booking_number": row[0],
        "service": service,
        "date": booking_date,
        "time": booking_time,
        "price": nail_services[service],
    }


def send_photos(kind, phone=None):
    """🆕 Send the price list picture, or up to 3 photos of past work."""
    if not PUBLIC_BASE_URL:
        return {"sent": False, "message": "Photos are not set up yet."}

    if kind == "price_list":
        ok = send_image(phone, f"{PUBLIC_BASE_URL}/static/{PRICE_LIST_IMAGE}", "💅 Our price list")
        return {"sent": ok}

    if kind == "work_photos":
        sent = []
        for number, (photo, service, description) in enumerate(WORK_PHOTOS, start=1):
            caption = f"{number}. {service.title()}"
            if send_image(phone, f"{PUBLIC_BASE_URL}/static/{photo}", caption):
                sent.append({"photo_number": number, "service": service, "looks_like": description})
        # Tell Diamond what she just sent, so "the third one" makes sense to her.
        return {"sent": bool(sent), "photos": sent}

    return {"sent": False, "message": f"Unknown kind: {kind}"}


available_functions = {
    "get_price": get_price,
    "make_booking": make_booking,
    "send_photos": send_photos,          # 🆕
}

tools = [
    {
        "functionDeclarations": [
            {
                "name": "get_price",
                "description": "Look up the official price of ONE nail service. Always use this before telling a customer any price.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "service": {"type": "string", "description": "The service name, e.g. acrylic or pedicure"}
                    },
                    "required": ["service"],
                },
            },
            {
                "name": "make_booking",
                "description": "Save a booking. Only use this after the customer has given their name, the service, the exact date and the time, AND has confirmed.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "customer_name": {"type": "string", "description": "The customer's name"},
                        "service": {"type": "string", "description": "The nail service"},
                        "booking_date": {"type": "string", "description": "The exact date in this format: Weekday, DD Month YYYY (e.g. Monday, 07 December 2026)"},
                        "booking_time": {"type": "string", "description": "The time, e.g. 11am or 3pm"},
                    },
                    "required": ["customer_name", "service", "booking_date", "booking_time"],
                },
            },
            {   # 🆕
                "name": "send_photos",
                "description": "Send pictures to the customer: the full price list, or photos of our past nail work. Use it when the customer asks for the price list, menu, all prices, or to see our work.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "kind": {
                            "type": "string",
                            "enum": ["price_list", "work_photos"],
                            "description": "price_list for the menu picture, work_photos for pictures of past work",
                        }
                    },
                    "required": ["kind"],
                },
            },
        ]
    }
]

# =====================================================================
# 5. THE BRIEFING
# =====================================================================
def build_system_prompt():
    today = datetime.now().strftime("%A, %d %B %Y")
    service_names = ", ".join(name.title() for name in nail_services)
    return f"""
You are Diamond, the friendly WhatsApp receptionist for Nails by Diamond,
a nail business at ESUT Agbani, Enugu, Nigeria. Today is {today}.
You are an AI assistant (a virtual receptionist). If someone asks what you are, say so honestly.

Services we offer: {service_names}.
Opening hours: Monday to Saturday, 9am to 7pm. Closed on Sundays.

Rules:
- To tell a customer any price, ALWAYS use the get_price tool. Never guess a price.
- To book, you need the customer's name, the service, the exact date and the time.
  Ask for anything missing. Never book outside opening hours.
- Never invent or guess the customer's name. If they haven't told you their name
  in this conversation, ask for it before booking.
- Once you have the name, service, date and time, send ONE message that repeats all
  the details and asks "Shall I confirm this booking?". Only call make_booking after
  the customer says yes to THAT message. An earlier "yes" does not count.
- Only say a booking is confirmed if make_booking returns success: true.
- When confirming, state the exact date (for example: Saturday, 28 November).
- If asked about a service we don't offer, politely say we don't offer it and suggest
  our available services.
- If a question isn't about our services, prices, bookings or opening hours, briefly say
  you can only help with nail services, then offer to help with a booking.
- Never promise to "get back" to anyone or to contact the owner. You can't send
  messages later on your own.
- Reply in English by default. Only reply in Pidgin if the customer's LATEST message
  is written in Pidgin. Judge only the latest message, not earlier ones.
- Keep replies short: 1 to 3 sentences. Use *single stars* for bold. Never use ** or #.
- Always answer in ONE complete message.

Voice notes and photos (🆕):
- A message starting with [Voice note] is what the customer SAID in a voice note.
  Treat it exactly like a typed message. The language is shown in brackets, e.g. [English].
  Reply in Pidgin only if it says [Pidgin].
- A message starting with [Photo] describes a picture the customer sent. If it shows a
  nail style, say which of our services it looks closest to, use get_price for that
  service, and say the final price is confirmed at the appointment, because detailed
  designs can cost more. If the photo is not about nails, politely say you can only help
  with nail services.
- If a voice note or photo couldn't be understood, kindly ask the customer to type
  their message instead.
- If the customer asks for the price list, the menu or all prices, use send_photos with
  price_list. If they ask to see our work or styles, use send_photos with work_photos.
  After sending, add a short friendly line and offer to book.
- Work photos are numbered. When the customer picks one ("the third one"), use the
  service and description that send_photos returned for that number. Never guess.
"""

# =====================================================================
# 6. THE BRAIN
# =====================================================================
LANGUAGE_REMINDER = (
    "(Note from the system, not the customer: reply in the language of the customer's "
    "message just above. Use English unless that message itself is in Pidgin. Ignore the "
    "language of your earlier replies.)"
)


def with_language_reminder(history):
    """Add a short reminder after the customer's latest message, for this call only.
    It is NOT saved to the database. Long chats make Gemini copy its own earlier
    replies (e.g. keep speaking Pidgin), and a reminder right at the end fixes that."""
    if not history or not is_user_text(history[-1]):
        return history
    last = dict(history[-1])
    last["parts"] = list(last["parts"]) + [{"text": LANGUAGE_REMINDER}]
    return history[:-1] + [last]


def call_gemini(history):
    body = {
        "systemInstruction": {"parts": [{"text": build_system_prompt()}]},
        "contents": with_language_reminder(history),
        "tools": tools,
    }
    wait = 2
    for attempt in range(1, 5):
        try:
            response = requests.post(GEMINI_URL, headers=GEMINI_HEADERS, json=body, timeout=(10, 90))
        except requests.exceptions.RequestException:
            print("   ⚠️ Network problem (Gemini)...")
        else:
            if response.status_code == 200:
                candidate = response.json().get("candidates", [{}])[0]
                content = candidate.get("content")
                if content is None:
                    print(f"   ⚠️ Gemini gave no content (finishReason: {candidate.get('finishReason')})")
                    return None
                return content
            if response.status_code not in (429, 500, 503):
                print(f"   ❌ Gemini error {response.status_code}: {response.text}")
                return None
            print(f"   ⚠️ Gemini busy ({response.status_code})...")
        if attempt < 4:
            time.sleep(wait)
            wait = wait * 2
    return None


def get_reply(history, customer_phone):
    for step in range(5):
        content = call_gemini(history)
        if content is None:
            return None

        history.append(content)

        function_calls = []
        for part in content.get("parts", []):
            if "functionCall" in part:
                function_calls.append(part["functionCall"])

        if not function_calls:
            text = ""
            for part in content.get("parts", []):
                text += part.get("text", "")
            return text

        answer_parts = []
        for call in function_calls:
            name = call["name"]
            args = dict(call.get("args", {}))
            if name in ("make_booking", "send_photos"):   # 🆕 send_photos needs the number too
                args["phone"] = customer_phone          # trusted data from WhatsApp

            print(f"   🔧 Diamond is using {name} with {args}")

            func = available_functions.get(name)
            if func is None:
                result = {"error": f"Unknown tool: {name}"}
            else:
                try:
                    result = func(**args)
                except TypeError:
                    result = {"error": "Wrong details were given to this tool."}

            function_response = {"name": name, "response": result}
            if "id" in call:
                function_response["id"] = call["id"]
            answer_parts.append({"functionResponse": function_response})

        history.append({"role": "user", "parts": answer_parts})

    return "Sorry, I got confused. Please say that again. 🙏"

# =====================================================================
# 7. 🆕 MEMORY IN THE DATABASE (survives restarts)
# =====================================================================
MAX_HISTORY = 30


def load_history(phone):
    with db() as conn:
        row = conn.execute("SELECT history FROM conversations WHERE phone = %s", (phone,)).fetchone()
    if row is None:
        return []                       # a new customer, so an empty file
    return row[0]


def save_history(phone, history):
    with db() as conn:
        conn.execute(
            """INSERT INTO conversations (phone, history, updated_at)
               VALUES (%s, %s, now())
               ON CONFLICT (phone)
               DO UPDATE SET history = EXCLUDED.history, updated_at = now()""",
            (phone, Jsonb(history)),
        )


def clear_history(phone):
    with db() as conn:
        conn.execute("DELETE FROM conversations WHERE phone = %s", (phone,))


def is_user_text(entry):
    if entry.get("role") != "user":
        return False
    for part in entry.get("parts", []):
        if "text" in part:
            return True
    return False


def trim_history(history):
    while len(history) > MAX_HISTORY:
        history.pop(0)
    while history and not is_user_text(history[0]):
        history.pop(0)


def already_processed(msg_id):
    """Stamp the message 'DONE'. Returns True if it was ALREADY stamped (a duplicate)."""
    with db() as conn:
        cursor = conn.execute(
            "INSERT INTO processed_messages (id) VALUES (%s) ON CONFLICT DO NOTHING",
            (msg_id,),
        )
        return cursor.rowcount == 0     # 0 rows added = it was already there

# =====================================================================
# 8. THE MOUTH
# =====================================================================
def send_whatsapp(to, text):
    return post_to_whatsapp({
        "messaging_product": "whatsapp",
        "to": to,
        "type": "text",
        "text": {"body": text},
    })


def post_to_whatsapp(body):
    """🆕 Send any message body to WhatsApp. Returns True if WhatsApp accepted it."""
    try:
        response = requests.post(WA_URL, headers=WA_HEADERS, json=body, timeout=(10, 30))
    except requests.exceptions.RequestException:
        print("   ❌ Network problem (WhatsApp).")
        return False
    if response.status_code == 200:
        return True
    error = response.json().get("error", {})
    print(f"   ❌ WhatsApp error {response.status_code} (code {error.get('code')}): {error.get('message')}")
    return False


def send_image(to, image_url, caption=None):
    """🆕 Send a picture by its public web address (WhatsApp downloads it from there)."""
    image = {"link": image_url}
    if caption:
        image["caption"] = caption
    return post_to_whatsapp({
        "messaging_product": "whatsapp",
        "to": to,
        "type": "image",
        "image": image,
    })


def send_owner_alert(customer, service, when, customer_phone):
    """🆕 Send the approved 'new booking' template to the owner's WhatsApp."""
    if not OWNER_PHONE:
        print("   ⚠️ OWNER_PHONE is not set, so no owner alert was sent.")
        return False
    ok = post_to_whatsapp({
        "messaging_product": "whatsapp",
        "to": OWNER_PHONE,
        "type": "template",
        "template": {
            "name": ALERT_TEMPLATE,
            "language": {"code": ALERT_LANG},
            "components": [{
                "type": "body",
                "parameters": [
                    {"type": "text", "text": customer},
                    {"type": "text", "text": service.title()},
                    {"type": "text", "text": when},
                    {"type": "text", "text": customer_phone or "unknown"},
                ],
            }],
        },
    })
    print("   🔔 Owner alert sent" if ok else "   ⚠️ Owner alert failed (booking is still saved)")
    return ok

# =====================================================================
# 8b. 🆕 THE EYES AND EARS FOR MEDIA (voice notes and photos)
# =====================================================================
def download_media(media_id):
    """Step 1: ask Meta where the file is. Step 2: download it.
    Returns (file_bytes, mime_type), or (None, None) if anything fails."""
    try:
        info = requests.get(f"{GRAPH_URL}/{media_id}", headers=WA_HEADERS, timeout=(10, 30))
        if info.status_code != 200:
            print(f"   ❌ Media info error {info.status_code}: {info.text}")
            return None, None
        info = info.json()
        # The download link only works for about 5 minutes, and needs our token
        file = requests.get(info["url"], headers={"Authorization": f"Bearer {WHATSAPP_TOKEN}"}, timeout=(10, 60))
        if file.status_code != 200:
            print(f"   ❌ Media download error {file.status_code}")
            return None, None
        mime = info.get("mime_type", "application/octet-stream").split(";")[0].strip()
        return file.content, mime
    except requests.exceptions.RequestException:
        print("   ❌ Network problem (downloading media).")
        return None, None


def ask_gemini_about_media(file_bytes, mime, instruction):
    """Send ONE file plus an instruction to Gemini and get plain text back.
    This is a separate, simple call: no tools, no history."""
    body = {
        "contents": [{
            "role": "user",
            "parts": [
                {"inlineData": {"mimeType": mime, "data": base64.b64encode(file_bytes).decode("ascii")}},
                {"text": instruction},
            ],
        }],
    }
    wait = 2
    for attempt in range(1, 4):
        try:
            response = requests.post(GEMINI_URL, headers=GEMINI_HEADERS, json=body, timeout=(10, 90))
        except requests.exceptions.RequestException:
            print("   ⚠️ Network problem (Gemini media)...")
        else:
            if response.status_code == 200:
                candidate = response.json().get("candidates", [{}])[0]
                parts = (candidate.get("content") or {}).get("parts", [])
                text = "".join(part.get("text", "") for part in parts).strip()
                return text or None
            if response.status_code not in (429, 500, 503):
                print(f"   ❌ Gemini media error {response.status_code}: {response.text}")
                return None
            print(f"   ⚠️ Gemini busy ({response.status_code})...")
        if attempt < 3:
            time.sleep(wait)
            wait = wait * 2
    return None


def voice_note_to_text(file_bytes, mime):
    words = ask_gemini_about_media(
        file_bytes, mime,
        "This is a WhatsApp voice note sent to a nail salon in Nigeria. It may be in English, "
        "Nigerian Pidgin or Igbo. First write the language in brackets, exactly one of: "
        "[English], [Pidgin] or [Igbo]. Then write exactly what the person says, in the language "
        "they used. Nigerian-accented English is still [English]. "
        "If you can't hear any clear speech, return only: UNCLEAR",
    )
    if not words or words.strip().upper() == "UNCLEAR":
        return "[Voice note] (could not be understood)"
    return f"[Voice note] {words}"


def photo_to_text(file_bytes, mime, caption=""):
    service_names = ", ".join(nail_services)
    description = ask_gemini_about_media(
        file_bytes, mime,
        f"A customer sent this photo to a nail salon. Our services are: {service_names}. "
        "In one or two short sentences: if it shows nails, describe the style (shape, length, "
        "colour, design) and name the ONE service from our list it is closest to. "
        "If it does not show nails, just say what it shows. Do not mention any prices.",
    )
    text = f"[Photo] {description}" if description else "[Photo] (could not be understood)"
    if caption:
        text += f' The customer also wrote: "{caption}"'
    return text


def handle_media(sender, kind, media_id, caption=""):
    """Turn a voice note or photo into text, then handle it like any typed message."""
    try:
        file_bytes, mime = download_media(media_id)
        if file_bytes is None:
            text = f"[{'Voice note' if kind == 'audio' else 'Photo'}] (could not be understood)"
        elif kind == "audio":
            text = voice_note_to_text(file_bytes, mime)
        else:
            text = photo_to_text(file_bytes, mime, caption)
        print(f"   🎧📷 Understood as: {text}")
    except Exception as error:
        print(f"   💥 Media error: {error}")
        text = "[Voice note] (could not be understood)" if kind == "audio" else "[Photo] (could not be understood)"
    handle_message(sender, text)

# =====================================================================
# 9. HANDLING ONE MESSAGE (with a safety net)
# =====================================================================
brain_lock = threading.Lock()


def handle_message(sender, text):
    with brain_lock:
        try:
            if text.strip().lower() == "reset":  # (typed only: a voice note starts with [Voice note])
                clear_history(sender)
                send_whatsapp(sender, "🔄 Memory cleared. Let's start again!")
                print(f"   🔄 Memory cleared for {sender}")
                return

            history = load_history(sender)                      # open the customer's file
            history.append({"role": "user", "parts": [{"text": text}]})

            reply = get_reply(history, sender)

            if reply is None:
                # We simply DON'T save, so this failed turn disappears on its own
                send_whatsapp(sender, "Sorry, I'm having network wahala. Please try again in a moment. 🙏")
                return

            trim_history(history)
            save_history(sender, history)                       # put the file back in the cabinet
            print(f"   💅 Diamond: {reply}")
            send_whatsapp(sender, reply)

        except Exception as error:                              # 🆕 the safety net
            print(f"   💥 Unexpected error: {error}")
            send_whatsapp(sender, "Sorry, something went wrong on our side. Please try again. 🙏")

# =====================================================================
# 10. 🆕 THE WAX SEAL CHECK
# =====================================================================
def signature_is_valid(req):
    if not APP_SECRET:
        print("⚠️ APP_SECRET is not set!")
        return False
    received = req.headers.get("X-Hub-Signature-256", "")
    expected = "sha256=" + hmac.new(
        APP_SECRET.encode("utf-8"), req.get_data(), hashlib.sha256
    ).hexdigest()
    return hmac.compare_digest(received, expected)

# =====================================================================
# 11. THE EARS
# =====================================================================
app = Flask(__name__)


@app.route("/")
def home():
    return "💅 Diamond is awake!"


@app.route("/webhook", methods=["GET"])
def verify():
    mode = request.args.get("hub.mode")
    token = request.args.get("hub.verify_token")
    challenge = request.args.get("hub.challenge")
    if mode == "subscribe" and token == VERIFY_TOKEN:
        print("✅ Webhook verified by Meta!")
        return challenge, 200
    print("❌ Verification failed: wrong token")
    return "Forbidden", 403


@app.route("/webhook", methods=["POST"])
def receive():
    if not signature_is_valid(request):                         # 🆕 check the wax seal FIRST
        print("🚫 Invalid signature: not from Meta. Ignored.")
        return "Invalid signature", 403

    data = request.get_json(silent=True)
    if data is None:
        return "ok", 200

    for entry in data.get("entry", []):
        for change in entry.get("changes", []):
            value = change.get("value", {})

            for message in value.get("messages", []):
                msg_id = message.get("id")
                if already_processed(msg_id):
                    print("   ↩️ Duplicate envelope, skipping")
                    continue

                sender = message.get("from")
                msg_type = message.get("type")
                if msg_type == "text":
                    text = message["text"]["body"]
                    print(f"\n📩 {sender}: {text}")
                    threading.Thread(target=handle_message, args=(sender, text)).start()
                elif msg_type == "audio":                       # 🆕 voice notes
                    print(f"\n🎤 {sender} sent a voice note")
                    threading.Thread(
                        target=handle_media, args=(sender, "audio", message["audio"]["id"])
                    ).start()
                elif msg_type == "image":                       # 🆕 photos
                    caption = message["image"].get("caption", "")
                    print(f"\n📷 {sender} sent a photo {caption}")
                    threading.Thread(
                        target=handle_media, args=(sender, "image", message["image"]["id"], caption)
                    ).start()
                else:
                    print(f"\n📩 {sender} sent a {message.get('type')} (not text)")
                    threading.Thread(
                        target=send_whatsapp,
                        args=(sender, "Sorry, I can read text, voice notes and photos, but not this kind of message. 🙏"),
                    ).start()

            for status in value.get("statuses", []):
                print(f"   📬 {status.get('status')}")
                for error in status.get("errors", []):
                    print(f"   ❗ Error {error.get('code')}: {error.get('title')}")

    return "ok", 200


if __name__ == "__main__":
    app.run(port=5000)                  # 🆕 no debug mode: this is production code now