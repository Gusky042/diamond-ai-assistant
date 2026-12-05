"""
Day 16 (Lesson 15): HUMAN HANDOFF, "hands over to you".
(Built on Day 15: morning summary + reminders, and Day 14: one server for many businesses.)

New today:
  - When a customer asks for a person (or Diamond can't help), Diamond tells the customer,
    alerts the owner (template customer_needs_you) and goes QUIET in that chat.
  - She stays quiet for 12 hours, or until the owner sends "#done" from her own phone.
  - If the owner replies from the WhatsApp Business app (Coexistence), Diamond notices
    and stays quiet too.

From Day 15:

New today:
  - Every booking also gets a real time (starts_at), so the bot can do date maths.
  - 7am: the owner gets today's bookings (template daily_bookings_summary).
  - 2 hours before: the customer gets a reminder (template appointment_reminder).
  - The "clock" is the page /tasks/run?key=..., opened every 5 minutes by UptimeRobot.

The code knows HOW to be a receptionist.
Each business's settings card (in the database "clients" table) says WHO it is:
name, prices, hours, owner's phone, and which PACKAGE it pays for.

When a message arrives, Meta tells us which WhatsApp number received it
(phone_number_id). We find the client with that number and answer as them.
"""
import os
import re
import time
import hmac
import base64
import hashlib
import threading
import functools
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import requests
import psycopg
from psycopg.types.json import Jsonb
from flask import Flask, request
from dotenv import load_dotenv

print = functools.partial(print, flush=True)

# =====================================================================
# 1. SETTINGS (shared by ALL clients)
#    Business details are NOT here any more. They live in each client's card.
# =====================================================================
load_dotenv()
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
VERIFY_TOKEN = os.getenv("VERIFY_TOKEN")
APP_SECRET = os.getenv("APP_SECRET")
DATABASE_URL = os.getenv("DATABASE_URL")
PUBLIC_BASE_URL = os.getenv("PUBLIC_BASE_URL", "").rstrip("/")
TASKS_KEY = os.getenv("TASKS_KEY")          # 🆕 the password for /tasks/run (keep it secret)

GEMINI_MODEL = "gemini-3.5-flash-lite"
GEMINI_URL = f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent"
GEMINI_HEADERS = {"x-goog-api-key": GEMINI_API_KEY, "Content-Type": "application/json"}
GEMINI_UPLOAD_URL = "https://generativelanguage.googleapis.com/upload/v1beta/files"
GEMINI_FILES_URL = "https://generativelanguage.googleapis.com/v1beta"

WA_VERSION = "v25.0"
GRAPH_URL = f"https://graph.facebook.com/{WA_VERSION}"

LAGOS = ZoneInfo("Africa/Lagos")     # Render's clock is UTC, so we say which time zone we mean

# 🆕 THE PACKAGE SWITCH: what each package turns on.
FEATURES = {
    "starter":  {"handoff"},
    "standard": {"handoff", "voice_notes", "send_photos", "morning_summary", "reminders"},
    "pro":      {"handoff", "voice_notes", "send_photos", "photo_to_price", "morning_summary", "reminders"},
}

# 🆕 ADD-ONS: extras a client pays for separately, on top of any package.
#    In the card: "addons": ["video_reading"]
ADDONS = {
    "video_reading": {"video_to_text"},     # Diamond watches customer videos (costs more AI)
}


def has(client, feature):
    """Does this client's package, or one of their add-ons, include this feature?"""
    if feature in FEATURES.get(client["package"], set()):
        return True
    return any(feature in ADDONS.get(addon, set()) for addon in client.get("addons", []))

# =====================================================================
# 2. THE DATABASE
# =====================================================================
def db():
    return psycopg.connect(DATABASE_URL)


# =====================================================================
# 2b. 🆕 TURNING BOOKING TEXT INTO A REAL TIME
#     The AI writes dates like "Friday, 04 December 2026" and times like "9am" or "2:30 pm".
#     Python can't do maths with text, so we turn them into a datetime in Lagos time.
#     If we can't understand the text, we return None (no reminder, but the booking is safe).
# =====================================================================
DATE_FORMATS = ["%d %B %Y", "%d %b %Y", "%B %d %Y", "%b %d %Y", "%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y",
                "%d %B", "%d %b", "%B %d", "%b %d"]
WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
TIME_PATTERN = re.compile(r"^(\d{1,2})(?:[:.](\d{2}))?\s*(am|pm)?$")


def parse_date(text, now=None):
    now = now or datetime.now(LAGOS)
    words = str(text).lower().replace(",", " ").split()
    words = [w for w in words if w not in WEEKDAYS]                     # drop "Friday"
    words = [re.sub(r"^(\d{1,2})(st|nd|rd|th)$", r"\1", w) for w in words]   # "4th" -> "4"
    clean = " ".join(words)
    for fmt in DATE_FORMATS:
        try:
            day = datetime.strptime(clean, fmt).date()
        except ValueError:
            continue
        if "%Y" not in fmt:                                               # no year given
            day = day.replace(year=now.year)
            if day < now.date():                                          # "04 January" in December
                day = day.replace(year=now.year + 1)
        return day
    return None


def parse_time(text):
    clean = str(text).lower().replace(" ", "").replace("o'clock", "").replace("noon", "12pm")
    match = TIME_PATTERN.match(clean)
    if not match:
        return None
    hour, minute, ampm = int(match.group(1)), int(match.group(2) or 0), match.group(3)
    if ampm == "pm" and hour < 12:
        hour += 12
    elif ampm == "am" and hour == 12:
        hour = 0
    elif ampm is None and 1 <= hour <= 7:                                # "2" at a salon = 2pm
        hour += 12
    if hour > 23 or minute > 59:
        return None
    return hour, minute


def parse_when(booking_date, booking_time, now=None):
    day, clock = parse_date(booking_date, now), parse_time(booking_time)
    if not day or not clock:
        return None
    return datetime(day.year, day.month, day.day, clock[0], clock[1], tzinfo=LAGOS)


def setup_database():
    """Create or upgrade the tables. Safe to run every time the server starts."""
    with db() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS clients (
                client_id        TEXT PRIMARY KEY,
                phone_number_id  TEXT UNIQUE NOT NULL,
                active           BOOLEAN NOT NULL DEFAULT true,
                settings         JSONB NOT NULL,
                updated_at       TIMESTAMPTZ DEFAULT now()
            )
        """)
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
        # 🆕 Every booking now says which business it belongs to.
        conn.execute("ALTER TABLE bookings ADD COLUMN IF NOT EXISTS client_id TEXT")
        # Bookings made before today were all Nails by Diamond's (one-time fix-up).
        conn.execute("UPDATE bookings SET client_id = 'nails-by-diamond' WHERE client_id IS NULL")

        # 🆕 A REAL time for each booking ("Friday, 04 December 2026" + "9am" is just text),
        #    and a note of when we reminded the customer, so we never remind twice.
        conn.execute("ALTER TABLE bookings ADD COLUMN IF NOT EXISTS starts_at TIMESTAMPTZ")
        conn.execute("ALTER TABLE bookings ADD COLUMN IF NOT EXISTS reminded_at TIMESTAMPTZ")

        # 🆕 One row per business per day = "this morning's summary was sent".
        conn.execute("""
            CREATE TABLE IF NOT EXISTS owner_summaries (
                client_id TEXT NOT NULL,
                day DATE NOT NULL,
                sent_at TIMESTAMPTZ DEFAULT now(),
                PRIMARY KEY (client_id, day)
            )
        """)

        # 🆕 Day 16: chats the owner has taken over. While "until" is in the future,
        #    the assistant stays quiet with this customer.
        conn.execute("""
            CREATE TABLE IF NOT EXISTS handoffs (
                client_id TEXT NOT NULL,
                phone TEXT NOT NULL,
                customer TEXT,
                reason TEXT,
                started_at TIMESTAMPTZ DEFAULT now(),
                until TIMESTAMPTZ NOT NULL,
                PRIMARY KEY (client_id, phone)
            )
        """)

        # 🆕 One-time fix-up: give old bookings a real time if we can read their text.
        old = conn.execute(
            "SELECT id, booking_date, booking_time FROM bookings WHERE starts_at IS NULL"
        ).fetchall()
        fixed = 0
        for booking_id, booking_date, booking_time in old:
            when = parse_when(booking_date, booking_time)
            if when:
                conn.execute("UPDATE bookings SET starts_at = %s WHERE id = %s", (when, booking_id))
                fixed += 1
        if old:
            print(f"🗓️ Gave {fixed} of {len(old)} older bookings a real time")

        # 🆕 Chat history per (business, customer). The same customer can chat with two
        #    different salons, and those must be two separate files.
        conn.execute("""
            CREATE TABLE IF NOT EXISTS chats (
                client_id TEXT NOT NULL,
                phone TEXT NOT NULL,
                history JSONB NOT NULL,
                updated_at TIMESTAMPTZ DEFAULT now(),
                PRIMARY KEY (client_id, phone)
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
# 3. 🆕 FINDING THE CLIENT
#    Cards are read from the database at most once a minute (a "cache"),
#    so we don't ask the database on every single message.
#    After you run load_client.py, the bot sees the change within 60 seconds.
# =====================================================================
CACHE_SECONDS = 60
_clients = {}            # phone_number_id -> card
_clients_loaded_at = 0
_clients_lock = threading.Lock()


def refresh_clients(force=False):
    global _clients, _clients_loaded_at
    with _clients_lock:
        if not force and time.time() - _clients_loaded_at < CACHE_SECONDS:
            return
        with db() as conn:
            rows = conn.execute(
                "SELECT phone_number_id, settings FROM clients WHERE active = true"
            ).fetchall()
        _clients = {number_id: card for number_id, card in rows}
        _clients_loaded_at = time.time()


def find_client(phone_number_id):
    """Return the card for this WhatsApp number, or None if no active client has it."""
    try:
        refresh_clients()
    except Exception as error:
        print(f"   ⚠️ Could not refresh clients ({error}). Using the last copy.")
    return _clients.get(str(phone_number_id))

# =====================================================================
# 4. TOOLS (every tool now gets the client first)
# =====================================================================
def get_price(client, service):
    service = service.strip().lower()
    services = client["services"]
    if service not in services:
        return {"found": False, "message": f"We don't offer {service}."}
    return {"found": True, "service": service, "price": services[service]}


PENDING_SECONDS = 2 * 60 * 60           # a confirmation question is valid for 2 hours
_pending_bookings = {}                  # (client_id, phone) -> booking waiting for a "yes"
_pending_guard = threading.Lock()
_turns = {}                             # (client_id, phone) -> id of the customer's latest message


def booking_key(customer_name, service, booking_date, booking_time):
    """Details in a fixed form, so 'Saturday ' and 'saturday' count as the same."""
    def tidy(value):
        value = str(value).lower().replace(",", " ").replace(":00", "").replace(" pm", "pm").replace(" am", "am")
        return " ".join(word.lstrip("0") or "0" for word in value.split())   # "05" == "5"
    return tuple(tidy(x) for x in (customer_name, service, booking_date, booking_time))


def new_turn(client, phone):
    _turns[(client["client_id"], phone)] = time.time_ns()


def current_turn(client, phone):
    return _turns.get((client["client_id"], phone))


def make_booking(client, customer_name, service, booking_date, booking_time, phone=None):
    service = service.strip().lower()
    services = client["services"]
    if service not in services:
        return {"success": False, "message": f"We don't offer {service}."}

    for day in client["business"].get("closed_days", []):
        if day.lower() in booking_date.lower():
            return {"success": False, "message": f"We are closed on {day.title()}s. Please choose another day."}

    with db() as conn:
        # 🆕 Only THIS business's bookings can clash. Another salon's 2pm is not our 2pm.
        taken = conn.execute(
            """SELECT 1 FROM bookings
               WHERE client_id = %s
                 AND lower(trim(booking_date)) = lower(trim(%s))
                 AND lower(trim(booking_time)) = lower(trim(%s))""",
            (client["client_id"], booking_date, booking_time),
        ).fetchone()
        if taken:
            return {"success": False, "message": "That time is already taken. Please choose another time."}

        # 🆕 THE CONFIRMATION LOCK: the AI sometimes skips "Shall I confirm?", so the
        #    code enforces it. The first call only remembers the booking and asks the AI
        #    to confirm with the customer. It is saved only on a LATER message from the
        #    customer, with exactly the same details.
        details = booking_key(customer_name, service, booking_date, booking_time)
        key = (client["client_id"], phone)
        with _pending_guard:
            pending = _pending_bookings.get(key)
            confirmed = (
                pending is not None
                and pending["details"] == details
                and pending["turn"] != current_turn(client, phone)       # customer has replied since
                and time.time() - pending["asked_at"] < PENDING_SECONDS
            )
            if not confirmed:
                _pending_bookings[key] = {"details": details, "turn": current_turn(client, phone),
                                          "asked_at": time.time()}
        if not confirmed:
            return {
                "success": False,
                "needs_confirmation": True,
                "message": "NOT BOOKED YET. Repeat the name, service, date and time to the customer "
                           "and ask them to confirm. Only call make_booking again after they say yes.",
            }
        with _pending_guard:
            _pending_bookings.pop(key, None)

        starts_at = parse_when(booking_date, booking_time)          # 🆕 the real time (or None)
        if starts_at is None:
            print(f"   ⚠️ [{client['client_id']}] Could not read '{booking_date}' / '{booking_time}' "
                  "as a time: this booking gets no reminder.")
        row = conn.execute(
            """INSERT INTO bookings (client_id, customer, phone, service, booking_date, booking_time, starts_at)
               VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING id""",
            (client["client_id"], customer_name, phone, service, booking_date, booking_time, starts_at),
        ).fetchone()

    send_owner_alert(client, customer_name, service, f"{booking_date}, {booking_time}", phone)

    return {
        "success": True,
        "booking_number": row[0],
        "service": service,
        "date": booking_date,
        "time": booking_time,
        "price": services[service],
    }


PHOTO_GAP_SECONDS = 1.5


def send_photos(client, kind, phone=None):
    """Send the price list picture, or the numbered work photos."""
    if not has(client, "send_photos"):
        return {"sent": False, "message": "Photos are not part of this package."}
    if not PUBLIC_BASE_URL:
        return {"sent": False, "message": "Photos are not set up yet."}
    media = client.get("media", {})

    if kind == "price_list":
        image = media.get("price_list_image")
        if not image:
            return {"sent": False, "message": "We don't have a price list picture yet."}
        ok = send_image(client, phone, f"{PUBLIC_BASE_URL}/static/{image}", "Our price list")
        return {"sent": ok}

    if kind == "work_photos":
        sent = []
        for number, photo in enumerate(media.get("work_photos", []), start=1):
            caption = f"{number}. {photo['service'].title()}"
            if number > 1:
                time.sleep(PHOTO_GAP_SECONDS)       # so the photos arrive in order 1, 2, 3
            if send_image(client, phone, f"{PUBLIC_BASE_URL}/static/{photo['file']}", caption):
                sent.append({"photo_number": number, "service": photo["service"], "looks_like": photo["looks_like"]})
        return {"sent": bool(sent), "photos": sent}

    return {"sent": False, "message": f"Unknown kind: {kind}"}


def send_video(client, video_number, phone=None):
    """🆕 Send ONE of the salon's videos. Only used when the customer ASKS for a video."""
    if not has(client, "send_photos"):
        return {"sent": False, "message": "Videos are not part of this package."}
    videos = client.get("media", {}).get("videos", [])
    try:
        video = videos[int(video_number) - 1]
    except (ValueError, IndexError):
        return {"sent": False, "message": f"There is no video number {video_number}."}
    ok = send_video_file(client, phone, f"{PUBLIC_BASE_URL}/static/{video['file']}")
    return {"sent": ok, "video": video["about"]}


# =====================================================================
# 4b. 🆕 HUMAN HANDOFF
# =====================================================================
DEFAULT_HANDOFF = {
    "quiet_hours": 12,                    # how long the assistant stays quiet in that chat
    "template": "customer_needs_you",
    "lang": "en",
}


def handoff_settings(client):
    return {**DEFAULT_HANDOFF, **client.get("handoff", {})}


def hours_text(hours):
    hours = float(hours)
    return f"{int(hours)} hours" if hours == int(hours) else f"{hours} hours"


def pause_chat(client, phone, hours, customer=None, reason=None):
    """Start (or stretch) the quiet time for this customer."""
    until = datetime.now(LAGOS) + timedelta(hours=float(hours))
    with db() as conn:
        conn.execute(
            """INSERT INTO handoffs (client_id, phone, customer, reason, until)
               VALUES (%s, %s, %s, %s, %s)
               ON CONFLICT (client_id, phone) DO UPDATE SET
                   until = GREATEST(handoffs.until, EXCLUDED.until),
                   customer = COALESCE(EXCLUDED.customer, handoffs.customer),
                   reason = COALESCE(EXCLUDED.reason, handoffs.reason)""",
            (client["client_id"], phone, customer, reason, until),
        )
    return until


def is_paused(client, phone):
    """Is the owner handling this customer right now?"""
    with db() as conn:
        row = conn.execute(
            "SELECT until FROM handoffs WHERE client_id = %s AND phone = %s AND until > %s",
            (client["client_id"], phone, datetime.now(LAGOS)),
        ).fetchone()
    return row is not None


def end_pause(client, phone=None):
    """The owner is done. phone=None ends ALL of this business's paused chats."""
    with db() as conn:
        if phone:
            rows = conn.execute(
                "DELETE FROM handoffs WHERE client_id = %s AND phone = %s RETURNING phone",
                (client["client_id"], phone)).fetchall()
        else:
            rows = conn.execute(
                "DELETE FROM handoffs WHERE client_id = %s RETURNING phone",
                (client["client_id"],)).fetchall()
    return [r[0] for r in rows]


def paused_chats(client):
    with db() as conn:
        return conn.execute(
            """SELECT phone, customer, until FROM handoffs
               WHERE client_id = %s AND until > %s ORDER BY until""",
            (client["client_id"], datetime.now(LAGOS)),
        ).fetchall()


def hand_over_to_owner(client, reason, customer_name=None, phone=None):
    """The AI calls this when the customer needs a real person."""
    owner = client.get("owner_phone")
    if not owner or not phone:
        return {"handed_over": False,
                "message": "The owner can't be reached right now. Apologise, and say the customer "
                           "can try again a little later."}
    settings = handoff_settings(client)
    name = (customer_name or "").strip() or "A customer"
    ok = send_template(client, owner, settings["template"],
                       [name, phone, reason, hours_text(settings["quiet_hours"])], settings["lang"])
    if not ok:
        print(f"   ⚠️ [{client['client_id']}] Handoff alert failed, so the chat is NOT paused")
        return {"handed_over": False,
                "message": "The owner could not be alerted right now. Apologise, and say the customer "
                           "can try again a little later. Keep helping with anything you can."}
    pause_chat(client, phone, settings["quiet_hours"], customer_name, reason)
    print(f"   🙋 [{client['client_id']}] Handed over to the owner: {reason}")
    return {"handed_over": True,
            "message": "The owner has been told and will reply in this chat. Tell the customer that "
                       "kindly, in ONE short message, and do not ask any more questions."}


# =====================================================================
# 4c. 🆕 THE OWNER'S COMMANDS (sent from the owner's own phone to the business number)
#     #done          -> the assistant answers the paused customer(s) again
#     #done 234...   -> only that customer
#     #paused        -> list who is waiting for the owner
# =====================================================================
def owner_command(client, text):
    words = text.strip().split()
    command = words[0].lower()
    if command == "#paused":
        rows = paused_chats(client)
        if not rows:
            return "No chats are paused. Your assistant is answering everyone. ✅"
        lines = [f"- {customer or 'Customer'} ({phone}) until {nice_time(until.astimezone(LAGOS))}"
                 for phone, customer, until in rows]
        return "Paused chats (waiting for you):\n" + "\n".join(lines) + "\n\nSend #done to hand them all back."
    if command == "#done":
        phone = "".join(ch for ch in "".join(words[1:]) if ch.isdigit()) or None
        if phone and phone.startswith("0") and len(phone) == 11:      # 0803... -> 234803...
            phone = "234" + phone[1:]
        ended = end_pause(client, phone)
        if not ended:
            return "There was no paused chat to hand back." if not phone else f"{phone} was not paused."
        return f"✅ Your assistant is answering again ({len(ended)} chat{'s' if len(ended) != 1 else ''})."
    return "Commands: #paused (see waiting chats), #done (hand all back), #done 2348012345678 (one chat)."


available_functions = {
    "get_price": get_price,
    "make_booking": make_booking,
    "send_photos": send_photos,
    "send_video": send_video,
    "hand_over_to_owner": hand_over_to_owner,
}


def build_tools(client):
    """🆕 Each client only gets the tools their package includes."""
    kind = client["business"].get("type", "service")
    declarations = [
        {
            "name": "get_price",
            "description": f"Look up the official price of ONE {kind} service. Always use this before telling a customer any price.",
            "parameters": {
                "type": "object",
                "properties": {"service": {"type": "string", "description": "The service name"}},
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
                    "service": {"type": "string", "description": "The service"},
                    "booking_date": {"type": "string", "description": "The exact date in this format: Weekday, DD Month YYYY (e.g. Monday, 07 December 2026)"},
                    "booking_time": {"type": "string", "description": "The time, e.g. 11am or 3pm"},
                },
                "required": ["customer_name", "service", "booking_date", "booking_time"],
            },
        },
    ]
    if has(client, "handoff"):
        declarations.append({
            "name": "hand_over_to_owner",
            "description": "Pass this chat to the owner (a real person). Use it when the customer asks to talk to "
                           "a person, the owner or a manager; has a complaint; wants to cancel or change a booking; "
                           "or asks something you cannot answer from what you know. Never guess instead.",
            "parameters": {
                "type": "object",
                "properties": {
                    "reason": {"type": "string",
                               "description": "In a few plain English words, what the customer needs (e.g. 'wants to change her Saturday booking')"},
                    "customer_name": {"type": "string",
                                      "description": "The customer's name, only if they told you. Leave empty otherwise."},
                },
                "required": ["reason"],
            },
        })
    if has(client, "send_photos"):
        declarations.append({
            "name": "send_photos",
            "description": "Send pictures to the customer: the full price list, or numbered photos of our past work. Use it when the customer asks for the price list, menu, all prices, or to see our work.",
            "parameters": {
                "type": "object",
                "properties": {
                    "kind": {"type": "string", "enum": ["price_list", "work_photos"],
                             "description": "price_list for the menu picture, work_photos for pictures of past work"}
                },
                "required": ["kind"],
            },
        })
    if has(client, "send_photos") and client.get("media", {}).get("videos"):
        declarations.append({
            "name": "send_video",
            "description": "Send ONE of our videos. Only use this when the customer ASKS for a video "
                           "(or asks how to find us and we have a directions video).",
            "parameters": {
                "type": "object",
                "properties": {"video_number": {"type": "integer", "description": "The number from the list of our videos"}},
                "required": ["video_number"],
            },
        })
    return [{"functionDeclarations": declarations}]

# =====================================================================
# 5. THE BRIEFING (built from the client's card)
# =====================================================================
def build_system_prompt(client):
    b = client["business"]
    today = datetime.now(LAGOS).strftime("%A, %d %B %Y")
    service_names = ", ".join(name.title() for name in client["services"])
    kind = b.get("type", "business")

    if has(client, "handoff"):
        handoff_rule = (
            "- If the customer asks for a person, the owner or a manager, has a complaint, wants to\n"
            "  cancel or change a booking, or asks something you can't answer, use hand_over_to_owner.\n"
            "  Never invent an answer. Never promise to \"get back\" to them yourself.")
    else:
        handoff_rule = ('- Never promise to "get back" to anyone or to contact the owner. You can\'t send\n'
                        "  messages later on your own.")

    prompt = f"""
You are {b['assistant_name']}, the friendly WhatsApp receptionist for {b['name']},
a {kind} in {b['location']}. Today is {today}.
You are an AI assistant (a virtual receptionist). If someone asks what you are, say so honestly.

Services we offer: {service_names}.
Opening hours: {b['hours_text']}
{("How we match a style to a service: " + client["style_hints"]) if client.get("style_hints") else ""}

Rules:
- To tell a customer any price, ALWAYS use the get_price tool. Never guess a price.
- To book, you need the customer's name, the service, the exact date and the time.
  Ask for anything missing. Never book outside opening hours.
- Never invent or guess the customer's name. If they haven't told you their name
  in this conversation, ask for it before booking.
- Once you have the name, service, date and time, send ONE message that repeats all
  the details and asks "Shall I confirm this booking?". Only call make_booking after
  the customer says yes to THAT message. An earlier "yes" does not count.
- Only say a booking is confirmed if make_booking returns success: true. If it returns
  needs_confirmation, it is NOT booked: repeat the details and ask the customer to confirm.
- When confirming, state the exact date (for example: Saturday, 28 November).
- If asked about a service we don't offer, politely say we don't offer it and suggest
  our available services.
- If a question isn't about our services, prices, bookings or opening hours, briefly say
  you can only help with those, then offer to help with a booking.
{handoff_rule}
- LANGUAGE: reply in English by default. Reply in Pidgin only if the customer's latest
  message is written in Pidgin.
- Short messages like a name ("Ada"), "yes", "ok", "no", a time ("2pm") or a number have
  NO language. For those, keep the language the customer last wrote or spoke in.
- Never mix the two: a reply is either fully English or fully Pidgin. Only names, service
  names, prices, dates and times stay as they are.
- Keep replies short: 1 to 3 sentences. Use *single stars* for bold. Never use ** or #.
- Always answer in ONE complete message.
- The customer may send several messages quickly; they arrive together, one per line.
  Answer ALL of them together in ONE reply.
"""
    if has(client, "voice_notes"):
        prompt += """
Voice notes:
- A message starting with [Voice note] is what the customer SAID in a voice note.
  Treat it exactly like a typed message. The language is shown in brackets, e.g. [English].
  Reply in Pidgin only if it says [Pidgin].
- If a voice note couldn't be understood, kindly ask the customer to type instead.
"""
    if has(client, "photo_to_price"):
        prompt += """
Photos from customers:
- A message starting with [Photo] describes a picture the customer sent. If it shows a
  style we do, say which of our services it is closest to, use get_price for that
  service, and say the final price is confirmed at the appointment, because detailed
  designs can cost more. If the photo is not about our services, politely say so.
- If a photo couldn't be understood, kindly ask the customer to describe what they want.
- If several [Photo] lines arrive together, answer about each one in the same reply,
  numbered (Photo 1, Photo 2...), with the closest service and price for each.
"""
    if has(client, "video_to_text"):
        prompt += """
Videos from customers:
- A message starting with [Video] describes a video the customer sent (what it shows,
  and anything the person says in it). Treat it like a [Photo]: name the closest
  service, use get_price, and say the final price is confirmed at the appointment.
  If the person speaks in the video, answer what they said too.
- Reply in TEXT. Do NOT send a video back unless the customer asks for one.
- If a video couldn't be understood, kindly ask for a screenshot or a short description.
"""
    if has(client, "send_photos"):
        prompt += """
Sending pictures:
- If the customer asks for the price list, the menu or all prices, use send_photos with
  price_list. If they ask to see our work or styles, use send_photos with work_photos.
  After sending, add a short friendly line and offer to book.
- Work photos are numbered. When the customer picks one ("the third one"), use the
  service and description that send_photos returned for that number. Never guess.
"""
        videos = client.get("media", {}).get("videos", [])
        if videos:
            listed = "\n".join(f"  {i}. {v['about']}" for i, v in enumerate(videos, start=1))
            prompt += f"""
Our videos (send with send_video ONLY when the customer asks for a video, or asks how
to find us and one of these is a directions video; never send one just because the
customer sent us a video):
{listed}
"""
    return prompt

# =====================================================================
# 6. THE BRAIN
# =====================================================================
LANGUAGE_REMINDER = (
    "(Note from the system, not the customer: reply in the language of the customer's "
    "message just above: English unless it is written in Pidgin. If it is only a name, "
    "yes/no/ok, a time or a number, use the language the customer last wrote or spoke in. "
    "Write the whole reply in ONE language, never mixed.)"
)


def with_language_reminder(history):
    """Add a reminder after the customer's latest message, for this call only (not saved)."""
    if not history or not is_user_text(history[-1]):
        return history
    last = dict(history[-1])
    last["parts"] = list(last["parts"]) + [{"text": LANGUAGE_REMINDER}]
    return history[:-1] + [last]


def call_gemini(client, history):
    body = {
        "systemInstruction": {"parts": [{"text": build_system_prompt(client)}]},
        "contents": with_language_reminder(history),
        "tools": build_tools(client),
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


def get_reply(client, history, customer_phone):
    for step in range(5):
        content = call_gemini(client, history)
        if content is None:
            return None
        history.append(content)

        function_calls = [part["functionCall"] for part in content.get("parts", []) if "functionCall" in part]
        if not function_calls:
            return "".join(part.get("text", "") for part in content.get("parts", []))

        answer_parts = []
        for call in function_calls:
            name = call["name"]
            args = dict(call.get("args", {}))
            if name in ("make_booking", "send_photos", "send_video", "hand_over_to_owner"):
                args["phone"] = customer_phone          # trusted data from WhatsApp
            print(f"   🔧 [{client['client_id']}] {name} {args}")

            func = available_functions.get(name)
            if func is None:
                result = {"error": f"Unknown tool: {name}"}
            else:
                try:
                    result = func(client, **args)       # 🆕 the client goes in first
                except TypeError:
                    result = {"error": "Wrong details were given to this tool."}

            function_response = {"name": name, "response": result}
            if "id" in call:
                function_response["id"] = call["id"]
            answer_parts.append({"functionResponse": function_response})

        history.append({"role": "user", "parts": answer_parts})

    return "Sorry, I got confused. Please say that again. 🙏"

# =====================================================================
# 7. MEMORY (one file per business + customer)
# =====================================================================
MAX_HISTORY = 30


def load_history(client, phone):
    with db() as conn:
        row = conn.execute(
            "SELECT history FROM chats WHERE client_id = %s AND phone = %s",
            (client["client_id"], phone),
        ).fetchone()
    return row[0] if row else []


def save_history(client, phone, history):
    with db() as conn:
        conn.execute(
            """INSERT INTO chats (client_id, phone, history, updated_at)
               VALUES (%s, %s, %s, now())
               ON CONFLICT (client_id, phone)
               DO UPDATE SET history = EXCLUDED.history, updated_at = now()""",
            (client["client_id"], phone, Jsonb(history)),
        )


def clear_history(client, phone):
    with db() as conn:
        conn.execute("DELETE FROM chats WHERE client_id = %s AND phone = %s", (client["client_id"], phone))


def is_user_text(entry):
    return entry.get("role") == "user" and any("text" in part for part in entry.get("parts", []))


def trim_history(history):
    while len(history) > MAX_HISTORY:
        history.pop(0)
    while history and not is_user_text(history[0]):
        history.pop(0)


def already_processed(msg_id):
    with db() as conn:
        cursor = conn.execute(
            "INSERT INTO processed_messages (id) VALUES (%s) ON CONFLICT DO NOTHING", (msg_id,)
        )
        return cursor.rowcount == 0

# =====================================================================
# 8. THE MOUTH (sends from the CLIENT'S number, with the client's token)
# =====================================================================
def wa_headers(client):
    token = os.getenv(client["whatsapp"].get("token_env", "WHATSAPP_TOKEN"))
    return {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}


# 🆕 IDs of messages the assistant sent itself. If Meta ever "echoes" one back to us,
#    we must not mistake it for the owner typing in the app.
_own_messages = []
_own_guard = threading.Lock()


def remember_own_message(message_id):
    if not message_id:
        return
    with _own_guard:
        _own_messages.append(message_id)
        del _own_messages[:-500]               # keep only the latest 500


def is_own_message(message_id):
    with _own_guard:
        return message_id in _own_messages


def post_to_whatsapp(client, body):
    url = f"{GRAPH_URL}/{client['whatsapp']['phone_number_id']}/messages"
    try:
        response = requests.post(url, headers=wa_headers(client), json=body, timeout=(10, 30))
    except requests.exceptions.RequestException:
        print(f"   ❌ [{client['client_id']}] Network problem (WhatsApp).")
        return False
    if response.status_code == 200:
        try:                                   # 🆕 remember what WE sent (see message_echoes)
            for sent in response.json().get("messages", []):
                remember_own_message(sent.get("id"))
        except ValueError:
            pass
        return True
    error = response.json().get("error", {})
    print(f"   ❌ [{client['client_id']}] WhatsApp error {response.status_code} "
          f"(code {error.get('code')}): {error.get('message')}")
    return False


def send_whatsapp(client, to, text):
    return post_to_whatsapp(client, {
        "messaging_product": "whatsapp", "to": to, "type": "text", "text": {"body": text},
    })


def send_image(client, to, image_url, caption=None):
    image = {"link": image_url}
    if caption:
        image["caption"] = caption
    return post_to_whatsapp(client, {
        "messaging_product": "whatsapp", "to": to, "type": "image", "image": image,
    })


def send_video_file(client, to, video_url, caption=None):
    video = {"link": video_url}
    if caption:
        video["caption"] = caption
    return post_to_whatsapp(client, {
        "messaging_product": "whatsapp", "to": to, "type": "video", "video": video,
    })


def send_owner_alert(client, customer, service, when, customer_phone):
    owner = client.get("owner_phone")
    if not owner:
        print(f"   ⚠️ [{client['client_id']}] No owner_phone, so no alert was sent.")
        return False
    wa = client["whatsapp"]
    ok = post_to_whatsapp(client, {
        "messaging_product": "whatsapp",
        "to": owner,
        "type": "template",
        "template": {
            "name": wa.get("alert_template", "new_booking_alert"),
            "language": {"code": wa.get("alert_lang", "en")},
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
    print(f"   🔔 [{client['client_id']}] Owner alert sent" if ok
          else f"   ⚠️ [{client['client_id']}] Owner alert failed (booking is still saved)")
    return ok

# =====================================================================
# 8b. 🆕 MORNING SUMMARY AND REMINDERS
#     Nothing here runs by itself. The page /tasks/run is opened every 5 minutes
#     (by UptimeRobot), and each time we check: is anything due right now?
#     The database remembers what was already sent, so nothing is ever sent twice.
# =====================================================================
DEFAULT_NOTICES = {
    "summary_time": "07:00",              # when the owner gets today's bookings
    "summary_until": "12:00",             # if the server was down all morning, skip it after this
    "reminder_hours_before": 2,           # when the customer gets a reminder
    "summary_template": "daily_bookings_summary",
    "reminder_template": "appointment_reminder",
    "lang": "en",
}
MAX_PARAM_CHARS = 900                     # WhatsApp limits how long a template value can be


def notices(client):
    """The client's notice settings, with our defaults for anything they didn't set."""
    return {**DEFAULT_NOTICES, **client.get("notices", {})}


def clock_today(text, now):
    hour, minute = (int(x) for x in text.split(":"))
    return now.replace(hour=hour, minute=minute, second=0, microsecond=0)


def nice_time(when):
    """9:00 -> '9am', 14:30 -> '2:30pm'"""
    text = when.strftime("%I:%M%p").lstrip("0").lower()
    return text.replace(":00", "")


def nice_day(when):
    return when.strftime("%A, %d %B")                   # "Friday, 04 December"


def param(text):
    """Template values can't have new lines, tabs or long runs of spaces."""
    return " ".join(str(text).split()) or "-"


def send_template(client, to, name, values, lang="en"):
    return post_to_whatsapp(client, {
        "messaging_product": "whatsapp",
        "to": to,
        "type": "template",
        "template": {
            "name": name,
            "language": {"code": lang},
            "components": [{
                "type": "body",
                "parameters": [{"type": "text", "text": param(v)} for v in values],
            }],
        },
    })


def summary_list(rows):
    """'10am Ada - Acrylic; 2pm Oge - Gel Polish' (shortened if the day is very busy)."""
    parts = [f"{nice_time(starts_at.astimezone(LAGOS))} {customer} - {service.title()}"
             for customer, service, starts_at in rows]
    text = "; ".join(parts)
    while len(text) > MAX_PARAM_CHARS and parts:
        parts.pop()
        text = "; ".join(parts) + f"; and {len(rows) - len(parts)} more"
    return text


def run_morning_summary(client, now):
    """Send the owner today's bookings, once a day, between summary_time and summary_until."""
    if not has(client, "morning_summary") or not client.get("owner_phone"):
        return False
    settings = notices(client)
    if not (clock_today(settings["summary_time"], now) <= now < clock_today(settings["summary_until"], now)):
        return False

    cid, today = client["client_id"], now.date()
    with db() as conn:
        # Claim today's summary FIRST. If two checks run at once, only one wins.
        claimed = conn.execute(
            """INSERT INTO owner_summaries (client_id, day) VALUES (%s, %s)
               ON CONFLICT DO NOTHING RETURNING day""",
            (cid, today),
        ).fetchone()
        if not claimed:
            return False                                    # already sent today
        start_of_day = now.replace(hour=0, minute=0, second=0, microsecond=0)
        rows = conn.execute(
            """SELECT customer, service, starts_at FROM bookings
               WHERE client_id = %s AND starts_at >= %s AND starts_at < %s
               ORDER BY starts_at""",
            (cid, start_of_day, start_of_day + timedelta(days=1)),
        ).fetchall()

    listing = summary_list(rows) if rows else "no bookings yet"
    ok = send_template(client, client["owner_phone"], settings["summary_template"],
                       [nice_day(now), listing, len(rows)], settings["lang"])
    if ok:
        print(f"   ☀️ [{cid}] Morning summary sent ({len(rows)} booking(s))")
    else:
        with db() as conn:                                  # let the next check try again
            conn.execute("DELETE FROM owner_summaries WHERE client_id = %s AND day = %s", (cid, today))
        print(f"   ⚠️ [{cid}] Morning summary failed, will retry")
    return ok


def run_reminders(client, now):
    """Remind customers whose appointment starts within the next few hours."""
    if not has(client, "reminders"):
        return 0
    settings = notices(client)
    before = timedelta(hours=float(settings["reminder_hours_before"]))
    cid, sent = client["client_id"], 0
    with db() as conn:
        due = conn.execute(
            """SELECT id, customer, phone, service, starts_at FROM bookings
               WHERE client_id = %s AND reminded_at IS NULL AND phone IS NOT NULL
                 AND starts_at > %s AND starts_at <= %s
                 AND created_at <= starts_at - %s""",       # booked at the last minute = no reminder
            (cid, now, now + before, before),
        ).fetchall()

    for booking_id, customer, phone, service, starts_at in due:
        with db() as conn:
            # Claim this reminder FIRST, so it can never go out twice.
            claimed = conn.execute(
                "UPDATE bookings SET reminded_at = now() WHERE id = %s AND reminded_at IS NULL RETURNING id",
                (booking_id,),
            ).fetchone()
        if not claimed:
            continue
        local = starts_at.astimezone(LAGOS)
        ok = send_template(client, phone, settings["reminder_template"],
                           [customer, service.title(), client["business"]["name"],
                            f"{nice_day(local)} at {nice_time(local)}"],
                           settings["lang"])
        if ok:
            sent += 1
            print(f"   ⏰ [{cid}] Reminder sent to {customer} for {nice_time(local)}")
        else:
            with db() as conn:                              # try again on the next check
                conn.execute("UPDATE bookings SET reminded_at = NULL WHERE id = %s", (booking_id,))
            print(f"   ⚠️ [{cid}] Reminder to {customer} failed, will retry")
    return sent


_tasks_lock = threading.Lock()


def run_tasks(now=None):
    """One check for every client. Returns what was sent."""
    now = now or datetime.now(LAGOS)
    report = {"summaries": 0, "reminders": 0, "errors": 0}
    if not _tasks_lock.acquire(blocking=False):            # a check is already running
        report["busy"] = True
        return report
    try:
        refresh_clients()
        for client in list(_clients.values()):
            try:                                            # one client's problem never stops the others
                report["summaries"] += int(run_morning_summary(client, now))
                report["reminders"] += run_reminders(client, now)
            except Exception as error:
                report["errors"] += 1
                print(f"   ❌ [{client.get('client_id')}] Task error: {error}")
    finally:
        _tasks_lock.release()
    return report

# =====================================================================
# 9. VOICE NOTES AND PHOTOS
# =====================================================================
def download_media(client, media_id):
    try:
        headers = wa_headers(client)
        info = requests.get(f"{GRAPH_URL}/{media_id}", headers=headers, timeout=(10, 30))
        if info.status_code != 200:
            print(f"   ❌ Media info error {info.status_code}: {info.text}")
            return None, None
        info = info.json()
        file = requests.get(info["url"], headers={"Authorization": headers["Authorization"]}, timeout=(10, 60))
        if file.status_code != 200:
            print(f"   ❌ Media download error {file.status_code}")
            return None, None
        mime = info.get("mime_type", "application/octet-stream").split(";")[0].strip()
        return file.content, mime
    except requests.exceptions.RequestException:
        print("   ❌ Network problem (downloading media).")
        return None, None


INLINE_LIMIT_BYTES = 12 * 1024 * 1024    # bigger files go through Gemini's file upload


def upload_to_gemini(file_bytes, mime):
    """🆕 For big files (long videos): upload to Gemini's file storage, wait until it's
    ready, and return its address. Gemini deletes these files by itself after 48 hours."""
    start = requests.post(
        GEMINI_UPLOAD_URL,
        headers={
            "x-goog-api-key": GEMINI_API_KEY,
            "X-Goog-Upload-Protocol": "resumable",
            "X-Goog-Upload-Command": "start",
            "X-Goog-Upload-Header-Content-Length": str(len(file_bytes)),
            "X-Goog-Upload-Header-Content-Type": mime,
            "Content-Type": "application/json",
        },
        json={"file": {"display_name": "customer-media"}},
        timeout=(10, 30),
    )
    upload_url = start.headers.get("x-goog-upload-url")
    if start.status_code != 200 or not upload_url:
        print(f"   ❌ Gemini upload start error {start.status_code}: {start.text}")
        return None
    done = requests.post(
        upload_url,
        headers={"X-Goog-Upload-Offset": "0", "X-Goog-Upload-Command": "upload, finalize",
                 "Content-Length": str(len(file_bytes))},
        data=file_bytes,
        timeout=(10, 120),
    )
    if done.status_code != 200:
        print(f"   ❌ Gemini upload error {done.status_code}: {done.text}")
        return None
    file = done.json()["file"]
    for _ in range(30):                   # videos need a moment to be processed
        if file.get("state") == "ACTIVE":
            return file["uri"]
        if file.get("state") == "FAILED":
            print("   ❌ Gemini could not process the file.")
            return None
        time.sleep(2)
        check = requests.get(f"{GEMINI_FILES_URL}/{file['name']}",
                             headers={"x-goog-api-key": GEMINI_API_KEY}, timeout=(10, 30))
        if check.status_code == 200:
            file = check.json()
    print("   ❌ Gemini took too long to process the file.")
    return None


def ask_gemini_about_media(file_bytes, mime, instruction):
    if len(file_bytes) <= INLINE_LIMIT_BYTES:
        media_part = {"inlineData": {"mimeType": mime, "data": base64.b64encode(file_bytes).decode("ascii")}}
    else:
        uri = upload_to_gemini(file_bytes, mime)
        if uri is None:
            return None
        media_part = {"fileData": {"mimeType": mime, "fileUri": uri}}
    body = {"contents": [{"role": "user", "parts": [media_part, {"text": instruction}]}]}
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
                return "".join(part.get("text", "") for part in parts).strip() or None
            if response.status_code not in (429, 500, 503):
                print(f"   ❌ Gemini media error {response.status_code}: {response.text}")
                return None
            print(f"   ⚠️ Gemini busy ({response.status_code})...")
        if attempt < 3:
            time.sleep(wait)
            wait = wait * 2
    return None


def voice_note_to_text(client, file_bytes, mime):
    kind = client["business"].get("type", "business")
    words = ask_gemini_about_media(
        file_bytes, mime,
        f"This is a WhatsApp voice note sent to a {kind} in Nigeria. It may be in English, "
        "Nigerian Pidgin or Igbo. First write the language in brackets, exactly one of: "
        "[English], [Pidgin] or [Igbo]. Then write exactly what the person says, in the language "
        "they used. Nigerian-accented English is still [English]. "
        "If you can't hear any clear speech, return only: UNCLEAR",
    )
    if not words or words.strip().upper() == "UNCLEAR":
        return "[Voice note] (could not be understood)"
    return f"[Voice note] {words}"


def photo_to_text(client, file_bytes, mime, caption=""):
    kind = client["business"].get("type", "business")
    service_names = ", ".join(client["services"])
    description = ask_gemini_about_media(
        file_bytes, mime,
        f"A customer sent this photo to a {kind}. Our services are: {service_names}. "
        "In one or two short sentences: describe what the photo shows (style, shape, length, "
        "colour, design) and name the ONE service from our list it is closest to. "
        "If it has nothing to do with our services, just say what it shows. Do not mention any prices."
        + style_hints_line(client),
    )
    text = f"[Photo] {description}" if description else "[Photo] (could not be understood)"
    if caption:
        text += f' The customer also wrote: "{caption}"'
    return text


def style_hints_line(client):
    """🆕 The salon's own rules for matching a style to a service (from the card)."""
    hints = client.get("style_hints")
    return f" Use the salon's own rules to choose the service: {hints}" if hints else ""


def video_to_text(client, file_bytes, mime, caption=""):
    """🆕 Gemini WATCHES the video (about 1 picture per second) and LISTENS to its sound."""
    kind = client["business"].get("type", "business")
    service_names = ", ".join(client["services"])
    description = ask_gemini_about_media(
        file_bytes, mime,
        f"A customer sent this video to a {kind} in Nigeria. Our services are: {service_names}. "
        "In two or three short sentences: describe the style shown (shape, length, colour, design) "
        "and name the ONE service from our list it is closest to. If the person speaks, write what "
        "they say (English, Pidgin or Igbo) after 'The person says:'. If it has nothing to do with "
        "our services, just say what it shows. Do not mention any prices."
        + style_hints_line(client),
    )
    text = f"[Video] {description}" if description else "[Video] (could not be understood)"
    if caption:
        text += f' The customer also wrote: "{caption}"'
    return text


# 🆕 What a customer gets when their business's package doesn't include a feature
TYPE_PLEASE = "Sorry, I can only read typed messages. Please type your question and I'll help right away. 🙏"
DESCRIBE_PLEASE = "Thanks for the photo! I can't look at pictures, so please type the service or style you want and I'll help. 🙏"
VIDEO_PLEASE = "Thanks for the video! I can't watch videos, so please type the service or style you want and I'll help. 🙏"


MEDIA_LABEL = {"audio": "Voice note", "image": "Photo", "video": "Video"}


def handle_media(client, sender, kind, media_id, caption=""):
    failed = f"[{MEDIA_LABEL[kind]}] (could not be understood)"
    try:
        file_bytes, mime = download_media(client, media_id)
        if file_bytes is None:
            text = failed
        elif kind == "audio":
            text = voice_note_to_text(client, file_bytes, mime)
        elif kind == "video":
            text = video_to_text(client, file_bytes, mime, caption)
        else:
            text = photo_to_text(client, file_bytes, mime, caption)
        print(f"   🎧📷🎬 Understood as: {text}")
    except Exception as error:
        print(f"   💥 Media error: {error}")
        text = failed
    queue_message(client, sender, text, from_media=True)

# =====================================================================
# 10. HANDLING ONE MESSAGE
#     🆕 One lock per (business, customer) instead of one lock for everyone,
#        so a slow reply for one salon never makes another salon wait.
# =====================================================================
_locks = {}
_locks_guard = threading.Lock()

FALLBACK_REPLY = "Sorry, I'm having a small problem right now. Please try again in a few minutes. 🙏"


def lock_for(client, sender):
    key = (client["client_id"], sender)
    with _locks_guard:
        if key not in _locks:
            _locks[key] = threading.Lock()
        return _locks[key]


def is_owner(client, sender):
    return str(client.get("owner_phone", "")) == str(sender)


def handle_message(client, sender, text):
    with lock_for(client, sender):
        try:
            # 🆕 The owner's commands, from her own phone
            if is_owner(client, sender) and text.strip().startswith("#"):
                send_whatsapp(client, sender, owner_command(client, text))
                return

            # 🆕 The owner is handling this customer: stay quiet
            if has(client, "handoff") and is_paused(client, sender):
                print(f"   🤫 [{client['client_id']}] Paused (owner is handling {sender}), no reply")
                return

            if text.strip().lower() == "reset":
                clear_history(client, sender)
                with _pending_guard:
                    _pending_bookings.pop((client["client_id"], sender), None)
                send_whatsapp(client, sender, "🔄 Memory cleared. Let's start again!")
                return

            new_turn(client, sender)            # 🆕 a new message from the customer
            history = load_history(client, sender)
            history.append({"role": "user", "parts": [{"text": text}]})
            reply = get_reply(client, history, sender)

            if reply is None:
                send_whatsapp(client, sender, FALLBACK_REPLY)       # never leave a customer in silence
                return

            trim_history(history)
            save_history(client, sender, history)
            print(f"   💬 [{client['client_id']}] {reply}")
            send_whatsapp(client, sender, reply)

        except Exception as error:
            # 🆕 The safety net: one client's problem stays inside this one message.
            print(f"   💥 [{client['client_id']}] Unexpected error: {error}")
            send_whatsapp(client, sender, FALLBACK_REPLY)

# =====================================================================
# 10b. 🆕 WAIT AND COMBINE
#      Customers often send several messages in a row ("Hi" / "how much" / "for acrylic",
#      or 3 photos at once). WhatsApp delivers each one separately. Instead of 3 replies,
#      we wait until the customer has been quiet for a few seconds, then answer once.
# =====================================================================
QUIET_SECONDS = 3
_inbox = {}       # (client_id, sender) -> {"client", "texts": [...], "pending": 0, "timer"}
_inbox_guard = threading.Lock()


def _box(client, sender):
    key = (client["client_id"], sender)
    if key not in _inbox:
        _inbox[key] = {"client": client, "texts": [], "pending": 0, "timer": None}
    return key, _inbox[key]


def _restart_timer(key, box):
    if box["timer"]:
        box["timer"].cancel()
    box["timer"] = threading.Timer(QUIET_SECONDS, _flush, args=(key,))
    box["timer"].start()


def media_started(client, sender):
    """A voice note or photo is being turned into text: don't answer until it's ready."""
    with _inbox_guard:
        key, box = _box(client, sender)
        box["pending"] += 1
        if box["timer"]:
            box["timer"].cancel()


def queue_message(client, sender, text, from_media=False):
    with _inbox_guard:
        key, box = _box(client, sender)
        box["texts"].append(text)
        if from_media:
            box["pending"] -= 1
        _restart_timer(key, box)


def _flush(key):
    with _inbox_guard:
        box = _inbox.get(key)
        if box is None:
            return
        if box["pending"] > 0:          # a photo/voice note is still being read: wait for it
            box["timer"] = None
            return
        _inbox.pop(key)
    texts = box["texts"]
    if texts:
        handle_message(box["client"], key[1], "\n".join(texts))

# =====================================================================
# 11. THE WAX SEAL CHECK
# =====================================================================
def signature_is_valid(req):
    if not APP_SECRET:
        print("⚠️ APP_SECRET is not set!")
        return False
    received = req.headers.get("X-Hub-Signature-256", "")
    expected = "sha256=" + hmac.new(APP_SECRET.encode("utf-8"), req.get_data(), hashlib.sha256).hexdigest()
    return hmac.compare_digest(received, expected)

# =====================================================================
# 12. THE EARS
# =====================================================================
app = Flask(__name__)


@app.route("/")
def home():
    return "💬 AI assistants are awake!"


@app.route("/health")
def health():
    """🆕 For UptimeRobot: says OK only if the server AND the database are working."""
    try:
        with db() as conn:
            count = conn.execute("SELECT count(*) FROM clients WHERE active = true").fetchone()[0]
        return {"status": "ok", "active_clients": count}, 200
    except Exception as error:
        print(f"🩺 Health check failed: {error}")
        return {"status": "error"}, 503


@app.route("/tasks/run")
def tasks_run():
    """🆕 THE CLOCK. UptimeRobot opens this every 5 minutes with the secret key."""
    if not TASKS_KEY:
        return {"status": "error", "message": "TASKS_KEY is not set"}, 503
    if not hmac.compare_digest(request.args.get("key", ""), TASKS_KEY):
        return "Forbidden", 403
    report = run_tasks()
    if report["summaries"] or report["reminders"]:
        print(f"🕖 Tasks: {report}")
    return {"status": "ok", **report}, 200


@app.route("/webhook", methods=["GET"])
def verify():
    if request.args.get("hub.mode") == "subscribe" and request.args.get("hub.verify_token") == VERIFY_TOKEN:
        print("✅ Webhook verified by Meta!")
        return request.args.get("hub.challenge"), 200
    return "Forbidden", 403


def start(target, *args):
    threading.Thread(target=target, args=args).start()


@app.route("/webhook", methods=["POST"])
def receive():
    if not signature_is_valid(request):
        print("🚫 Invalid signature: not from Meta. Ignored.")
        return "Invalid signature", 403

    data = request.get_json(silent=True) or {}

    for entry in data.get("entry", []):
        for change in entry.get("changes", []):
            value = change.get("value", {})

            # 🆕 WHICH BUSINESS WAS MESSAGED?
            number_id = value.get("metadata", {}).get("phone_number_id")
            client = find_client(number_id)

            for status in value.get("statuses", []):
                print(f"   📬 {status.get('status')}")
                for error in status.get("errors", []):
                    print(f"   ❗ Error {error.get('code')}: {error.get('title')}")

            # 🆕 COEXISTENCE: the owner replied from the WhatsApp Business app.
            #    Stay quiet in that chat, so we don't talk over her.
            for echo in value.get("message_echoes", []):
                customer = echo.get("to")
                if is_own_message(echo.get("id")):
                    continue                           # that was the assistant, not the owner
                if client is not None and customer and has(client, "handoff"):
                    pause_chat(client, customer, handoff_settings(client)["quiet_hours"])
                    print(f"   🙋 [{client['client_id']}] Owner replied to {customer} from the app: quiet")

            if not value.get("messages"):
                continue
            if client is None:
                print(f"🤷 Message for number ID {number_id}, but no active client has it. Ignored.")
                continue

            for message in value["messages"]:
                if already_processed(message.get("id")):
                    print("   ↩️ Duplicate envelope, skipping")
                    continue

                sender = message.get("from")
                msg_type = message.get("type")
                tag = client["client_id"]

                # 🆕 While the owner handles this customer, don't spend AI on photos/voice notes
                if msg_type != "text" and has(client, "handoff") and is_paused(client, sender):
                    print(f"\n🤫 [{tag}] {sender} sent a {msg_type} while paused: owner is handling it")
                    continue

                if msg_type == "text":
                    text = message["text"]["body"]
                    print(f"\n📩 [{tag}] {sender}: {text}")
                    queue_message(client, sender, text)

                elif msg_type == "audio":
                    print(f"\n🎤 [{tag}] {sender} sent a voice note")
                    if has(client, "voice_notes"):
                        media_started(client, sender)
                        start(handle_media, client, sender, "audio", message["audio"]["id"])
                    else:
                        start(send_whatsapp, client, sender, TYPE_PLEASE)

                elif msg_type == "image":
                    caption = message["image"].get("caption", "")
                    print(f"\n📷 [{tag}] {sender} sent a photo {caption}")
                    if has(client, "photo_to_price"):
                        media_started(client, sender)
                        start(handle_media, client, sender, "image", message["image"]["id"], caption)
                    elif caption:
                        # No photo reading in this package, but we can still answer the words
                        queue_message(client, sender, f"(The customer sent a photo we can't see.) {caption}")
                    else:
                        start(send_whatsapp, client, sender, DESCRIBE_PLEASE)

                elif msg_type == "video":                     # 🆕 customer videos
                    caption = message["video"].get("caption", "")
                    print(f"\n🎬 [{tag}] {sender} sent a video {caption}")
                    if has(client, "video_to_text"):
                        media_started(client, sender)
                        start(handle_media, client, sender, "video", message["video"]["id"], caption)
                    elif caption:
                        queue_message(client, sender, f"(The customer sent a video we can't watch.) {caption}")
                    else:
                        start(send_whatsapp, client, sender, VIDEO_PLEASE)

                else:
                    print(f"\n📩 [{tag}] {sender} sent a {msg_type} (not supported)")
                    start(send_whatsapp, client, sender,
                          "Sorry, I can't read this kind of message. Please type your question. 🙏")

    return "ok", 200


if __name__ == "__main__":
    app.run(port=5000)
