"""
Lesson 13, Part 2 (updated in Lessons 14 and 15): put a client's settings card into the database.

Run it on your laptop, from the top folder of the project:

    python days/day16/load_client.py days/day16/clients/nails-by-diamond.json

Run it again any time you change the card (new prices, new hours...).
It UPDATES the client if they're already there, so it's safe to repeat.

See every client in the database:

    python days/day16/load_client.py --list
"""

import json
import os
import re
import sys

import psycopg
from dotenv import load_dotenv
from psycopg.types.json import Jsonb

load_dotenv()                                   # reads DATABASE_URL from your .env
DATABASE_URL = os.getenv("DATABASE_URL")

PACKAGES = ("starter", "standard", "pro")
ADDONS = ("video_reading",)


# ---------------------------------------------------------------------
# 1. The clients table
# ---------------------------------------------------------------------
def create_clients_table(conn):
    """One row per business. The whole card is kept in 'settings' (JSONB).
    phone_number_id gets its own column so the bot can find a client fast."""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS clients (
            client_id        TEXT PRIMARY KEY,          -- e.g. nails-by-diamond
            phone_number_id  TEXT UNIQUE NOT NULL,      -- which WhatsApp number is theirs
            active           BOOLEAN NOT NULL DEFAULT true,
            settings         JSONB NOT NULL,            -- the whole card
            updated_at       TIMESTAMPTZ DEFAULT now()
        )
    """)


# ---------------------------------------------------------------------
# 2. Check the card BEFORE saving it
#    (a mistake here would make the bot break for that client)
# ---------------------------------------------------------------------
def check_card(card):
    """Return a list of problems. An empty list means the card is OK."""
    problems = []

    for key in ("client_id", "package", "whatsapp", "owner_phone", "business", "services"):
        if key not in card:
            problems.append(f'Missing "{key}"')
    if problems:
        return problems                 # no point checking further

    if not re.fullmatch(r"[a-z0-9-]+", card["client_id"]):
        problems.append('client_id must be small letters, numbers and - only (e.g. "nails-by-diamond")')

    if card["package"] not in PACKAGES:
        problems.append(f'package must be one of {PACKAGES}, not "{card["package"]}"')

    if "style_hints" in card and not isinstance(card["style_hints"], str):
        problems.append('style_hints must be one piece of text in quotes')

    for addon in card.get("addons", []):
        if addon not in ADDONS:
            problems.append(f'unknown add-on "{addon}". Choose from {ADDONS}')

    number_id = str(card["whatsapp"].get("phone_number_id", ""))
    if not number_id.isdigit():
        problems.append(f'whatsapp.phone_number_id must be only digits, not "{number_id}"')

    if not str(card["whatsapp"].get("token_env", "")):
        problems.append('whatsapp.token_env is missing (e.g. "WHATSAPP_TOKEN")')

    owner = str(card["owner_phone"])
    if not (owner.isdigit() and owner.startswith("234") and len(owner) == 13):
        problems.append(f'owner_phone must look like 2348012345678 (13 digits, no +), not "{owner}"')

    for name in ("name", "assistant_name", "location", "hours_text"):
        if not card["business"].get(name):
            problems.append(f'business.{name} is missing')

    services = card["services"]
    if not services:
        problems.append("services is empty")
    for service, price in services.items():
        if service != service.lower():
            problems.append(f'service "{service}" must be in small letters')
        if not isinstance(price, int) or price <= 0:
            problems.append(f'price for "{service}" must be a whole number like 5000 (no quotes, no commas)')

    for i, photo in enumerate(card.get("media", {}).get("work_photos", []), start=1):
        if photo.get("service") not in services:
            problems.append(f'work photo {i}: service "{photo.get("service")}" is not in services')
        if "describe this photo" in photo.get("looks_like", ""):
            problems.append(f'work photo {i}: write a real description in "looks_like"')

    for i, video in enumerate(card.get("media", {}).get("videos", []), start=1):
        if not str(video.get("file", "")).lower().endswith(".mp4"):
            problems.append(f'video {i}: file must be an .mp4')
        if not video.get("about"):
            problems.append(f'video {i}: write what the video shows in "about"')

    # 🆕 Lesson 14: optional "notices" (morning summary + reminders). Leave it out for the defaults.
    notices = card.get("notices", {})
    for key in ("summary_time", "summary_until"):
        if key in notices and not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", str(notices[key])):
            problems.append(f'notices.{key} must look like "07:00" (24-hour clock)')
    hours = notices.get("reminder_hours_before", 2)
    if not isinstance(hours, (int, float)) or not 0 < hours <= 48:
        problems.append("notices.reminder_hours_before must be a number from 1 to 48 (e.g. 2)")

    # 🆕 Lesson 15: optional "handoff" settings. Leave it out for the defaults (12 hours).
    quiet = card.get("handoff", {}).get("quiet_hours", 12)
    if not isinstance(quiet, (int, float)) or not 1 <= quiet <= 72:
        problems.append("handoff.quiet_hours must be a number from 1 to 72 (e.g. 12)")

    return problems


# ---------------------------------------------------------------------
# 3. Save (insert, or update if the client already exists)
# ---------------------------------------------------------------------
def save_card(conn, card):
    conn.execute(
        """INSERT INTO clients (client_id, phone_number_id, active, settings, updated_at)
           VALUES (%s, %s, %s, %s, now())
           ON CONFLICT (client_id) DO UPDATE SET
               phone_number_id = EXCLUDED.phone_number_id,
               active          = EXCLUDED.active,
               settings        = EXCLUDED.settings,
               updated_at      = now()""",
        (
            card["client_id"],
            str(card["whatsapp"]["phone_number_id"]),
            card.get("active", True),
            Jsonb(card),
        ),
    )


def list_clients(conn):
    rows = conn.execute(
        """SELECT client_id, phone_number_id, active, settings->>'package',
                  settings->'business'->>'name', updated_at
           FROM clients ORDER BY client_id"""
    ).fetchall()
    if not rows:
        print("No clients yet.")
    for client_id, number_id, active, package, name, updated in rows:
        status = "ON " if active else "OFF"
        print(f"[{status}] {client_id:<22} {name:<24} {package:<9} number ID ...{number_id[-4:]}  "
              f"updated {updated:%d %b %H:%M}")


# ---------------------------------------------------------------------
# 4. Run
# ---------------------------------------------------------------------
def main():
    if not DATABASE_URL:
        sys.exit("❌ DATABASE_URL not found. Is your .env file in the project folder?")

    if len(sys.argv) != 2:
        sys.exit("Use:  python days/day16/load_client.py <card.json>   or   --list")

    with psycopg.connect(DATABASE_URL) as conn:
        create_clients_table(conn)

        if sys.argv[1] == "--list":
            list_clients(conn)
            return

        with open(sys.argv[1], encoding="utf-8") as f:
            try:
                card = json.load(f)
            except json.JSONDecodeError as error:
                sys.exit(f"❌ The file is not valid JSON: {error}\n"
                         "   Look for a missing comma or quote near that line.")

        problems = check_card(card)
        if problems:
            print("❌ Not saved. Please fix these in the card:")
            for problem in problems:
                print("   -", problem)
            sys.exit(1)

        save_card(conn, card)
        extras = f" + {', '.join(card.get('addons', []))}" if card.get("addons") else ""
        print(f"✅ Saved {card['business']['name']} ({card['package']} package{extras})\n")
        list_clients(conn)


if __name__ == "__main__":
    main()
