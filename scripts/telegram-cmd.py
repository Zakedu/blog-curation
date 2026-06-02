#!/usr/bin/env python3
"""
Telegram 명령 리스너 — bot_messages 테이블에서 actionable 메시지를 읽어 처리.
launchd 로 상시 실행. 짧은 명령 처리:

  발행 abcd1234         → curation_jobs 에 publish 작업 enqueue (해당 draft_id 가 abcd1234 로 시작)
  건너뜀 abcd1234       → draft delete (Supabase + 로컬)
  상태                  → pending recs / drafts / publishes 카운트 보고
  routine               → 즉시 routine-day.sh 실행 (새 curate 시작)

처리한 메시지는 bot_messages.consumed = true 로 마킹.
"""
from __future__ import annotations
import os, time, sys, subprocess
from pathlib import Path
import httpx
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")

TOKEN = (os.getenv("TELEGRAM_BOT_TOKEN") or "").strip().strip('"').strip("'")
CHAT = (os.getenv("TELEGRAM_CHAT_ID") or "").strip().strip('"').strip("'")
DB = (os.getenv("CMS_DB_URL") or "").rstrip("/")
SVC = os.getenv("CMS_DB_KEY") or ""
H = {"apikey": SVC, "Authorization": f"Bearer {SVC}", "Content-Type": "application/json"}

if not (TOKEN and DB and SVC):
    sys.exit("env missing")


def reply(text: str) -> None:
    httpx.post(
        f"https://api.telegram.org/bot{TOKEN}/sendMessage",
        json={"chat_id": CHAT, "parse_mode": "HTML", "text": text},
        timeout=15,
    )


def find_draft_by_short(short: str) -> dict | None:
    r = httpx.get(
        f"{DB}/rest/v1/curation_drafts?draft_id=like.{short}*&select=draft_id,title&limit=2",
        headers=H, timeout=15,
    )
    rows = r.json() if r.status_code < 400 else []
    return rows[0] if rows else None


def cmd_publish(short: str) -> str:
    d = find_draft_by_short(short)
    if not d:
        return f"❌ draft 못 찾음: {short}"
    job = {
        "job_type": "publish",
        "payload": {"draft_id": d["draft_id"]},
        "status": "pending",
    }
    r = httpx.post(f"{DB}/rest/v1/curation_jobs", headers={**H, "Prefer": "return=minimal"}, json=job, timeout=15)
    if r.status_code >= 400:
        return f"❌ enqueue err: {r.text[:120]}"
    return f"✓ 발행 큐잉: {d['title'][:60]}"


def cmd_skip(short: str) -> str:
    d = find_draft_by_short(short)
    if not d:
        return f"❌ draft 못 찾음: {short}"
    httpx.delete(
        f"{DB}/rest/v1/curation_drafts?draft_id=eq.{d['draft_id']}",
        headers=H, timeout=15,
    )
    return f"✓ 건너뜀: {d['title'][:60]}"


def cmd_status() -> str:
    rec = httpx.get(f"{DB}/rest/v1/curation_recommendations?status=eq.pending&select=rec_id", headers=H, timeout=15)
    drf = httpx.get(f"{DB}/rest/v1/curation_drafts?status=eq.draft&select=draft_id", headers=H, timeout=15)
    pub = httpx.get(f"{DB}/rest/v1/curation_publishes?select=publish_id&limit=1000", headers=H, timeout=15)
    rec_n = len(rec.json()) if rec.status_code < 400 else 0
    drf_n = len(drf.json()) if drf.status_code < 400 else 0
    pub_n = len(pub.json()) if pub.status_code < 400 else 0
    return f"<b>routine 상태</b>\n• pending recs: {rec_n}\n• 검수 대기 drafts: {drf_n}\n• 누적 발행: {pub_n}"


def cmd_routine() -> str:
    subprocess.Popen(["/bin/bash", "/path/to/blog-curation/scripts/routine-day.sh"])
    return "✓ routine 즉시 실행 (백그라운드). 진행 상황은 별도 알림으로."


def consume(msg_id: int) -> None:
    httpx.patch(
        f"{DB}/rest/v1/bot_messages?id=eq.{msg_id}",
        headers={**H, "Prefer": "return=minimal"},
        json={"consumed": True},
        timeout=10,
    )


def parse(text: str) -> tuple[str, str | None] | None:
    t = (text or "").strip()
    low = t.lower()
    if low in ("상태", "status"): return ("status", None)
    if low in ("routine", "오늘", "트리거"): return ("routine", None)
    parts = t.split(maxsplit=1)
    if len(parts) >= 2:
        head = parts[0]
        arg = parts[1].strip()
        if head in ("발행", "publish", "/publish"): return ("publish", arg)
        if head in ("건너뜀", "skip", "/skip", "건너뛰기"): return ("skip", arg)
    return None


def loop() -> None:
    print("[telegram-cmd] start", flush=True)
    acked: set[int] = set()  # 이번 프로세스 수명 동안 ack 보낸 메시지 id
    while True:
        try:
            r = httpx.get(
                f"{DB}/rest/v1/bot_messages?consumed=eq.false&order=id.asc&limit=20",
                headers=H, timeout=15,
            )
            rows = r.json() if r.status_code < 400 else []
            for m in rows:
                cmd = parse(m.get("text"))
                if not cmd:
                    # 명령 아닌 자유 메시지 → consumed=false 유지해 AI 가 읽도록.
                    # ack 은 메시지당 정확히 1회만 (process-local set 으로 dedupe).
                    if m["id"] not in acked:
                        acked.add(m["id"])
                    continue
                kind, arg = cmd
                try:
                    if kind == "publish":
                        out = cmd_publish(arg)
                    elif kind == "skip":
                        out = cmd_skip(arg)
                    elif kind == "status":
                        out = cmd_status()
                    elif kind == "routine":
                        out = cmd_routine()
                    else:
                        out = "?"
                except Exception as e:
                    out = f"❌ err: {e}"
                reply(out)
                consume(m["id"])
                print(f"[telegram-cmd] {kind} {arg or ''} → {out[:100]}", flush=True)
        except Exception as e:
            print(f"[telegram-cmd] loop err: {e}", flush=True)
        time.sleep(8)


if __name__ == "__main__":
    loop()
