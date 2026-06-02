#!/usr/bin/env python3
"""
Telegram getUpdates 폴링 → bot_messages 테이블 mirror.
webhook DNS 가 막힌 동안 임시 대안. launchd 로 상시 실행.
"""
from __future__ import annotations
import os, time, sys, json
from pathlib import Path
import httpx
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")

TOKEN = (os.getenv("TELEGRAM_BOT_TOKEN") or "").strip().strip('"').strip("'")
DB = (os.getenv("CMS_DB_URL") or "").rstrip("/")
SVC = os.getenv("CMS_DB_KEY") or ""
ALLOWED = {(os.getenv("TELEGRAM_CHAT_ID") or "").strip().strip('"').strip("'")}

if not (TOKEN and DB and SVC):
    sys.exit("env 부족")

H = {"apikey": SVC, "Authorization": f"Bearer {SVC}", "Content-Type": "application/json"}
STATE = ROOT / "data" / ".telegram_offset"
STATE.parent.mkdir(parents=True, exist_ok=True)


def load_offset() -> int:
    try: return int(STATE.read_text().strip() or 0)
    except: return 0


def save_offset(v: int) -> None:
    STATE.write_text(str(v))


def main():
    offset = load_offset()
    print(f"[telegram-poll] starting, offset={offset}", flush=True)
    while True:
        try:
            r = httpx.get(
                f"https://api.telegram.org/bot{TOKEN}/getUpdates",
                params={"offset": offset, "timeout": 25, "allowed_updates": '["message"]'},
                timeout=40,
            )
            data = r.json().get("result", [])
            if data:
                with httpx.Client(timeout=15) as c:
                    for u in data:
                        offset = max(offset, u["update_id"] + 1)
                        m = u.get("message", {})
                        if not m.get("text"):
                            continue
                        chat_id = m.get("chat", {}).get("id")
                        if ALLOWED and ALLOWED != {""} and str(chat_id) not in ALLOWED:
                            continue
                        body = {
                            "update_id": u["update_id"],
                            "chat_id": chat_id,
                            "from_user_id": m.get("from", {}).get("id"),
                            "username": m.get("from", {}).get("username")
                                       or m.get("from", {}).get("first_name") or None,
                            "text": str(m.get("text", "")).strip(),
                            "reply_to_message_id": (m.get("reply_to_message") or {}).get("message_id"),
                            "telegram_message_id": m.get("message_id"),
                            "date_tg": (
                                __import__("datetime").datetime.fromtimestamp(
                                    m["date"], tz=__import__("datetime").timezone.utc
                                ).isoformat() if m.get("date") else None
                            ),
                        }
                        rr = c.post(
                            f"{DB}/rest/v1/bot_messages",
                            headers={**H, "Prefer": "return=minimal"},
                            json=body,
                        )
                        if rr.status_code >= 400:
                            print(f"[telegram-poll] insert err {rr.status_code}: {rr.text[:120]}", flush=True)
                save_offset(offset)
        except Exception as e:
            print(f"[telegram-poll] err: {e}", flush=True)
            time.sleep(5)


if __name__ == "__main__":
    main()
