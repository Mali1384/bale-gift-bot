import logging
import os
import re
import signal
import sqlite3
import time
from datetime import datetime, timezone
from typing import Any

import requests
from dotenv import load_dotenv

load_dotenv()

TOKEN = os.getenv("BALE_BOT_TOKEN", "").strip()
API_BASE = f"https://tapi.bale.ai/bot{TOKEN}"
DB_PATH = os.getenv("DATABASE_PATH", "data/bot.sqlite3")
POLL_TIMEOUT = int(os.getenv("POLL_TIMEOUT", "25"))
KEYWORDS = ("پاکت", "هدیه", "جایزه", "طلا", "نقدی", "gift", "envelope")
RUNNING = True

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)s %(message)s",
)
log = logging.getLogger("bale-gift-bot")


def db() -> sqlite3.Connection:
    os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS envelope_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            update_id INTEGER UNIQUE NOT NULL,
            chat_id TEXT NOT NULL,
            chat_title TEXT,
            sender_id TEXT,
            sender_name TEXT,
            message_id TEXT,
            message_text TEXT,
            detected_at TEXT NOT NULL
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS settings (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        )
    """)
    conn.commit()
    return conn


def api(method: str, payload: dict[str, Any] | None = None, params: dict[str, Any] | None = None):
    if not TOKEN:
        raise RuntimeError("BALE_BOT_TOKEN تنظیم نشده است.")
    url = f"{API_BASE}/{method}"
    response = requests.post(url, json=payload or {}, params=params, timeout=40)
    response.raise_for_status()
    body = response.json()
    if not body.get("ok"):
        raise RuntimeError(f"Bale API {method}: {body}")
    return body.get("result")


def is_group(chat: dict[str, Any]) -> bool:
    return chat.get("type") in ("group", "supergroup")


def normalize(text: str) -> str:
    return text.replace("ي", "ی").replace("ك", "ک").lower()


def detect_envelope(text: str) -> bool:
    value = normalize(text)
    return any(normalize(word) in value for word in KEYWORDS)


def store_event(update_id: int, message: dict[str, Any]) -> bool:
    chat = message.get("chat") or {}
    sender = message.get("from") or {}
    text = message.get("text") or message.get("caption") or ""
    try:
        with db() as conn:
            conn.execute(
                """INSERT INTO envelope_events
                (update_id, chat_id, chat_title, sender_id, sender_name,
                 message_id, message_text, detected_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    update_id, str(chat.get("id", "")), chat.get("title", ""),
                    str(sender.get("id", "")),
                    " ".join(x for x in [sender.get("first_name"), sender.get("last_name")] if x),
                    str(message.get("message_id", "")), text[:4000],
                    datetime.now(timezone.utc).isoformat(),
                ),
            )
        return True
    except sqlite3.IntegrityError:
        return False


def send_group_message(chat_id: Any, text: str):
    api("sendMessage", {"chat_id": chat_id, "text": text})


def report(chat_id: Any):
    with db() as conn:
        total = conn.execute("SELECT COUNT(*) FROM envelope_events WHERE chat_id=?", (str(chat_id),)).fetchone()[0]
        recent = conn.execute(
            "SELECT detected_at, sender_name, message_text FROM envelope_events "
            "WHERE chat_id=? ORDER BY id DESC LIMIT 5", (str(chat_id),)
        ).fetchall()
    lines = [f"گزارش پاکت‌های شناسایی‌شده در این گروه: {total}"]
    if recent:
        lines.append("\nآخرین موارد:")
        for detected_at, sender, body in recent:
            stamp = detected_at.replace("T", " ")[:16]
            snippet = re.sub(r"\s+", " ", body or "")[:100]
            lines.append(f"• {stamp} | {sender or 'نامشخص'} | {snippet}")
    else:
        lines.append("هنوز موردی ثبت نشده است.")
    lines.append("\nتوجه: این نسخه فقط پیام‌های مرتبط را شناسایی و ثبت می‌کند؛ بازکردن/دریافت خودکار پاکت در API رسمیِ تأییدشده این پروژه پیاده‌سازی نشده است.")
    send_group_message(chat_id, "\n".join(lines))


def handle_update(update: dict[str, Any]):
    message = update.get("message") or update.get("edited_message")
    if not message:
        return
    chat = message.get("chat") or {}
    # Strictly ignore private chats.
    if not is_group(chat):
        return

    text = message.get("text") or ""
    if text.strip().split(" ", 1)[0] in ("/report", "/report@"):
        report(chat.get("id"))
        return

    if text.startswith("/start") or text.startswith("/help"):
        send_group_message(
            chat.get("id"),
            "ربات پایش پاکت فعال است.\n"
            "پیام‌های مرتبط با پاکت نقدی/طلا را در همین گروه شناسایی و ثبت می‌کنم.\n"
            "برای گزارش، دستور /report را بفرستید.\n"
            "این نسخه پاکت را باز نمی‌کند و ادعای دریافت جایزه ندارد.",
        )
        return

    if detect_envelope(text):
        if store_event(int(update.get("update_id", 0)), message):
            log.info("Envelope-like message recorded in group %s", chat.get("id"))
            # Keep the group quiet: no automatic reply for every detection.


def stop(*_):
    global RUNNING
    RUNNING = False


def main():
    global RUNNING
    if not TOKEN:
        raise SystemExit("خطا: ابتدا BALE_BOT_TOKEN را در فایل .env قرار دهید.")
    db().close()
    me = api("getMe")
    log.info("Bot started: %s", me.get("username", me.get("id", "unknown")))
    offset = None

    while RUNNING:
        try:
            params = {"timeout": POLL_TIMEOUT}
            if offset is not None:
                params["offset"] = offset
            updates = api("getUpdates", params=params)
            for update in updates or []:
                offset = int(update["update_id"]) + 1
                try:
                    handle_update(update)
                except Exception:
                    log.exception("Failed to process update %s", update.get("update_id"))
        except requests.RequestException:
            log.exception("Network/API connection error; retrying in 5 seconds")
            time.sleep(5)
        except Exception:
            log.exception("Polling error; retrying in 5 seconds")
            time.sleep(5)

    log.info("Bot stopped")


if __name__ == "__main__":
    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGTERM, stop)
    main()
