#!/usr/bin/env python3
"""Post daily blog curation recommendations to Discord."""
from __future__ import annotations

import argparse
from collections import Counter
import datetime as dt
import json
import os
import sqlite3
import time
import urllib.error
import urllib.request
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DB = ROOT / "data" / "blogcuration.db"
DEFAULT_STATE = ROOT / "data" / "discord-curation-posts.json"
DEFAULT_CHANNEL_ID = "000000000000000000"
LOCAL_SECRETS_ENV = Path(".env")
LOCAL_ENV = ROOT / ".env"
DISCORD_API = "https://discord.com/api/v10"
MAX_MESSAGE_LEN = 1900
DETAIL_CHUNK_LEN = MAX_MESSAGE_LEN - 40
DEFAULT_ADMIN_URL = "https://example.com/admin"
EMBED_COLOR = 0x0066FF
THREAD_AUTO_ARCHIVE_MINUTES = 1440


def load_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.exists():
        return values
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key:
            values[key] = value
    return values


def load_env() -> dict[str, str]:
    env = {}
    env.update(load_env_file(LOCAL_SECRETS_ENV))
    env.update(load_env_file(LOCAL_ENV))
    env.update(os.environ)
    return env


def target_date(value: str | None) -> str:
    if value:
        return value
    return dt.datetime.now().astimezone().strftime("%Y-%m-%d")


def fetch_rows(db_path: Path, day: str) -> list[sqlite3.Row]:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute(
            """
            SELECT
              rec_id,
              curated_at,
              source_name,
              title,
              title_ko,
              url,
              summary,
              insight,
              category,
              tags_json,
              status
            FROM recommendations
            WHERE date(datetime(replace(curated_at, 'Z', ''), '+9 hours')) = ?
            ORDER BY source_name COLLATE NOCASE, title COLLATE NOCASE
            """,
            (day,),
        ).fetchall()
    finally:
        conn.close()


def status_counts(rows: list[sqlite3.Row]) -> str:
    return format_counter(Counter(clean_text(row["status"], "unknown") for row in rows))


def clean_text(value: object, fallback: str = "") -> str:
    if value is None:
        return fallback
    text = str(value).strip()
    return text or fallback


def compact_text(value: object, limit: int, fallback: str = "") -> str:
    text = " ".join(clean_text(value, fallback).split())
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 3)].rstrip() + "..."


def display_title(row: sqlite3.Row) -> str:
    return clean_text(row["title_ko"]) or clean_text(row["title"], "(제목 없음)")


def parse_tags(value: object) -> list[str]:
    text = clean_text(value)
    if not text:
        return []
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        data = [part.strip() for part in text.split(",")]

    if isinstance(data, dict):
        data = data.get("tags") or data.get("items") or []
    if not isinstance(data, list):
        return []
    return [tag for tag in (clean_text(item) for item in data) if tag]


def format_counter(counts: Counter[str], limit: int = 5) -> str:
    if not counts:
        return "없음"
    return ", ".join(f"{name} {count}건" for name, count in counts.most_common(limit))


def category_counts(rows: list[sqlite3.Row]) -> str:
    return format_counter(Counter(clean_text(row["category"], "미분류") for row in rows))


def source_counts(rows: list[sqlite3.Row]) -> str:
    return format_counter(Counter(clean_text(row["source_name"], "출처 없음") for row in rows))


def tag_counts(rows: list[sqlite3.Row]) -> str:
    counts: Counter[str] = Counter()
    for row in rows:
        counts.update(parse_tags(row["tags_json"]))
    return format_counter(counts)


def kst_time(value: str) -> str:
    text = value.replace("Z", "+00:00")
    try:
        ts = dt.datetime.fromisoformat(text)
    except ValueError:
        return value
    return ts.astimezone(dt.timezone(dt.timedelta(hours=9))).strftime("%Y-%m-%d %H:%M KST")


def batch_window(rows: list[sqlite3.Row]) -> str:
    times = sorted({clean_text(row["curated_at"]) for row in rows if clean_text(row["curated_at"])})
    if not times:
        return "없음"
    kst_times = [kst_time(value) for value in times]
    if len(kst_times) == 1:
        return kst_times[0]
    return f"{kst_times[0]} - {kst_times[-1]}"


def admin_url_from_env(env: dict[str, str]) -> str:
    return clean_text(env.get("CMS_ADMIN_URL"), DEFAULT_ADMIN_URL).rstrip("/")


def valid_http_url(value: str) -> bool:
    return value.startswith("https://") or value.startswith("http://")


def build_admin_components(admin_url: str) -> list[dict[str, object]]:
    if not valid_http_url(admin_url):
        return []
    return [
        {
            "type": 1,
            "components": [
                {
                    "type": 2,
                    "style": 5,
                    "label": "관리자에서 보기",
                    "url": admin_url,
                }
            ],
        }
    ]


def card_field(name: str, value: str, inline: bool = False) -> dict[str, object]:
    return {"name": name, "value": compact_text(value, 1024, "없음"), "inline": inline}


def build_card_payload(day: str, rows: list[sqlite3.Row], admin_url: str) -> dict[str, object]:
    description = "상세 추천 목록은 아래 thread에 정리되어 있습니다."
    if not rows:
        description = "오늘 생성된 추천은 없습니다."
    fields = [
        card_field("기준일", day, True),
        card_field("추천", f"{len(rows)}건", True),
        card_field("상태", status_counts(rows), True),
        card_field("배치", batch_window(rows), False),
        card_field("카테고리", category_counts(rows), True),
        card_field("출처", source_counts(rows), True),
        card_field("태그", tag_counts(rows), False),
    ]
    payload: dict[str, object] = {
        "content": f"{day} CMS 큐레이션 리뷰 카드입니다.",
        "allowed_mentions": {"parse": []},
        "embeds": [
            {
                "title": "CMS 큐레이션 리뷰",
                "description": description,
                "color": EMBED_COLOR,
                "fields": fields,
                "timestamp": dt.datetime.now(dt.timezone.utc).isoformat().replace("+00:00", "Z"),
            }
        ],
    }
    components = build_admin_components(admin_url)
    if components:
        payload["components"] = components
    return payload


def format_discord_url(value: object) -> str:
    return clean_text(value).replace("<", "").replace(">", "")


def format_recommendation(idx: int, row: sqlite3.Row) -> str:
    title = compact_text(display_title(row), 180, "(제목 없음)")
    source = compact_text(row["source_name"], 90, "출처 없음")
    status = compact_text(row["status"], 40, "unknown")
    category = compact_text(row["category"], 80, "미분류")
    tags = ", ".join(parse_tags(row["tags_json"])[:8])
    summary = compact_text(row["summary"], 360)
    insight = compact_text(row["insight"], 300)
    url = format_discord_url(row["url"])
    rec_id = compact_text(row["rec_id"], 80)

    lines = [
        f"{idx}. {title}",
        f"- 출처: {source} · 상태: {status} · 분류: {category}",
    ]
    if url:
        lines.append(f"- URL: <{compact_text(url, 700)}>")
    if summary:
        lines.append(f"- 요약: {summary}")
    if insight:
        lines.append(f"- 관점: {insight}")
    if tags:
        lines.append(f"- 태그: {compact_text(tags, 180)}")
    if rec_id:
        lines.append(f"- ID: {rec_id}")
    return "\n".join(lines)


def split_long_block(text: str, limit: int) -> list[str]:
    parts: list[str] = []
    remaining = text
    while len(remaining) > limit:
        cut = remaining.rfind("\n", 0, limit)
        if cut < limit // 2:
            cut = remaining.rfind(" ", 0, limit)
        if cut < limit // 2:
            cut = limit
        parts.append(remaining[:cut].rstrip())
        remaining = remaining[cut:].lstrip()
    if remaining:
        parts.append(remaining)
    return parts


def pack_detail_chunks(header: str, blocks: list[str], limit: int) -> list[str]:
    chunks: list[str] = []
    current = header
    for block in blocks:
        for part in split_long_block(block, limit):
            candidate = f"{current}\n\n{part}" if current else part
            if len(candidate) <= limit:
                current = candidate
                continue
            if current:
                chunks.append(current)
            current = part
    if current:
        chunks.append(current)
    return chunks


def build_detail_messages(day: str, rows: list[sqlite3.Row]) -> list[str]:
    """1 추천 = 1 메시지. 사용자가 reaction(👍/❌/📝)으로 개별 분류 가능."""
    header = (
        f"**CMS 큐레이션 · {day} · 추천 {len(rows)}건**\n"
        f"👍 keep   📝 초안 발행   ❌ skip   ← 각 추천에 reaction 클릭"
    )
    if not rows:
        return [header + "\n\n추천된 항목이 없습니다."]
    msgs = [header]
    for idx, row in enumerate(rows, start=1):
        block = format_recommendation(idx, row)
        # 단일 추천이 한도 초과 시에만 split (드뭄)
        for part in split_long_block(block, DETAIL_CHUNK_LEN):
            msgs.append(part)
    return msgs


def read_state(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {}


def write_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


def discord_request(
    token: str,
    method: str,
    path: str,
    payload: dict[str, object] | None = None,
) -> dict[str, object]:
    data = None
    headers = {
        "Authorization": f"Bot {token}",
        "User-Agent": "cms-blog-curation-discord/1.0",
    }
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(
        f"{DISCORD_API}{path}",
        data=data,
        headers=headers,
        method=method,
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            body = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="replace")[:500]
        raise RuntimeError(f"Discord request failed HTTP {e.code} {method} {path}: {body}") from e
    if not body:
        return {}
    try:
        parsed = json.loads(body)
    except json.JSONDecodeError as e:
        raise RuntimeError(f"Discord returned invalid JSON for {method} {path}: {body[:500]}") from e
    if not isinstance(parsed, dict):
        raise RuntimeError(f"Discord returned unexpected JSON for {method} {path}: {body[:500]}")
    return parsed


def post_message(token: str, channel_id: str, payload: dict[str, object]) -> dict[str, object]:
    return discord_request(token, "POST", f"/channels/{channel_id}/messages", payload)


def create_thread(token: str, channel_id: str, message_id: str, name: str) -> dict[str, object]:
    payload = {
        "name": compact_text(name, 100, "CMS 큐레이션"),
        "auto_archive_duration": THREAD_AUTO_ARCHIVE_MINUTES,
    }
    return discord_request(token, "POST", f"/channels/{channel_id}/messages/{message_id}/threads", payload)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--date", help="KST date, YYYY-MM-DD")
    parser.add_argument("--channel-id")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--state", type=Path, default=DEFAULT_STATE)
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args()

    env = load_env()
    token = env.get("DISCORD_BOT_TOKEN", "").strip()
    admin_url = admin_url_from_env(env)
    channel_id = (args.channel_id or env.get("DISCORD_CURATION_CHANNEL_ID", "") or DEFAULT_CHANNEL_ID).strip()
    if not token:
        raise SystemExit("DISCORD_BOT_TOKEN is missing")
    if not channel_id:
        raise SystemExit("DISCORD_CURATION_CHANNEL_ID is missing")

    day = target_date(args.date)
    state = read_state(args.state)
    if state.get(day) and not args.force:
        print(f"discord curation already posted for {day}")
        return 0

    rows = fetch_rows(args.db, day)
    card = post_message(token, channel_id, build_card_payload(day, rows, admin_url))
    card_message_id = clean_text(card.get("id"))
    if not card_message_id:
        raise RuntimeError("Discord card response did not include a message id")
    print(f"posted discord curation card for {day}")
    time.sleep(0.7)

    thread = create_thread(token, channel_id, card_message_id, f"{day} CMS 큐레이션 리뷰")
    thread_id = clean_text(thread.get("id"))
    if not thread_id:
        raise RuntimeError("Discord thread response did not include a thread id")
    print(f"created discord curation thread for {day}")
    time.sleep(0.7)

    thread_messages = build_detail_messages(day, rows)
    for idx, message in enumerate(thread_messages, start=1):
        post_message(token, thread_id, {"content": message, "allowed_mentions": {"parse": []}})
        print(f"posted discord thread message {idx}/{len(thread_messages)} for {day}")
        time.sleep(0.7)

    state[day] = {
        "card_message_id": card_message_id,
        "thread_id": thread_id,
        "thread_message_count": len(thread_messages),
        "sent_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "channel_id": channel_id,
        "row_count": len(rows),
    }
    write_state(args.state, state)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
