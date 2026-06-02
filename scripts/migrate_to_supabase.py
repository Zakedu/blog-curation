"""Phase A 데이터 이전 — SQLite (blog-curation) → Supabase Postgres (curation_*)

사용법:
  1) Supabase SQL Editor 에서 supabase/migrations/20260424_curation_schema.sql 먼저 실행 (테이블 생성)
  2) .env 에 CMS_DB_URL (projB) + CMS_DB_KEY (service role) 확인
  3) python scripts/migrate_to_supabase.py

PostgREST (service role) 로 INSERT 만 하므로 DB pw 불필요.
이미 있는 URL (recommendations) / name+kind (sources) 는 중복 skip.
"""
from __future__ import annotations
import json
import os
import sqlite3
import sys
from pathlib import Path
from typing import Iterable

import httpx
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")

DB_URL = os.getenv("CMS_DB_URL", "").rstrip("/")
SVC = os.getenv("CMS_DB_KEY", "")
if not (DB_URL and SVC):
    print("CMS_DB_URL / _SERVICE_KEY missing in .env", file=sys.stderr)
    sys.exit(2)

SQLITE = ROOT / "data" / "blogcuration.db"
if not SQLITE.exists():
    print(f"sqlite not found: {SQLITE}", file=sys.stderr)
    sys.exit(2)

HEADERS = {
    "apikey": SVC,
    "Authorization": f"Bearer {SVC}",
    "Content-Type": "application/json",
    "Prefer": "resolution=ignore-duplicates,return=representation",
}


def _rows(conn: sqlite3.Connection, table: str) -> list[dict]:
    conn.row_factory = sqlite3.Row
    cur = conn.execute(f"SELECT * FROM {table}")
    rows = [dict(r) for r in cur.fetchall()]
    return rows


def _post(table: str, rows: list[dict], json_cols: Iterable[str] = ()) -> None:
    if not rows:
        print(f"[{table}] 0 rows — skip")
        return
    # SQLite _json suffix → Supabase column name
    cleaned = []
    for r in rows:
        r = dict(r)
        for jc in json_cols:
            src = jc + "_json"
            if src in r:
                try:
                    r[jc] = json.loads(r.pop(src) or "null")
                except Exception:
                    r[jc] = None
            elif jc in r and isinstance(r[jc], str):
                try:
                    r[jc] = json.loads(r[jc])
                except Exception:
                    pass
        r.pop("id", None)  # drop legacy sqlite id if any
        cleaned.append(r)

    url = f"{DB_URL}/rest/v1/{table}"
    chunk = 50
    total = 0
    for i in range(0, len(cleaned), chunk):
        payload = cleaned[i:i + chunk]
        r = httpx.post(url, headers=HEADERS, json=payload, timeout=60.0)
        if r.status_code >= 400:
            print(f"[{table}] HTTP {r.status_code} at chunk {i}: {r.text[:400]}")
            continue
        returned = r.json() if r.text else []
        total += len(returned) if isinstance(returned, list) else 0
    print(f"[{table}] inserted ~{total} / {len(cleaned)}")


def main() -> None:
    print(f"migrating {SQLITE} → {DB_URL}")
    conn = sqlite3.connect(str(SQLITE))

    # sources — PK 자동 재발급 위해 source_id 드롭
    src = _rows(conn, "sources")
    for r in src:
        r.pop("source_id", None)
    _post("curation_sources", src)

    # recommendations — rec_id 유지
    recs = _rows(conn, "recommendations")
    for r in recs:
        r["rec_id"] = r.pop("rec_id")
    _post("curation_recommendations", recs, json_cols=("tags",))

    # agents
    agents = _rows(conn, "agents")
    for r in agents:
        r["params"] = json.loads(r.pop("params_json") or "{}") if isinstance(r.get("params_json"), str) else {}
        r.pop("params_json", None)
        r["is_default"] = bool(r.get("is_default"))
        r["is_active"] = bool(r.get("is_active"))
    _post("curation_agents", agents)

    # drafts
    drafts = _rows(conn, "drafts")
    _post(
        "curation_drafts", drafts,
        json_cols=("tags", "seo_keywords", "subtags", "writer_meta", "generated_images"),
    )

    # publishes — seo_snapshot
    pubs = _rows(conn, "publishes")
    for r in pubs:
        src = r.pop("seo_snapshot_json", None)
        if src:
            try:
                r["seo_snapshot"] = json.loads(src)
            except Exception:
                r["seo_snapshot"] = {}
    _post("curation_publishes", pubs)

    conn.close()
    print("done")


if __name__ == "__main__":
    main()
