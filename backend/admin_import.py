"""example.com Admin 의 기존 blog_recommendations 를 로컬 recommendations 로 임포트."""
from __future__ import annotations
import json
import uuid
from typing import Optional

import httpx

from .config import CMS_DB_URL, CMS_DB_KEY
from .db import get_conn


def is_configured() -> bool:
    return bool(CMS_DB_URL and CMS_DB_KEY)


async def fetch_cms_recommendations(limit: int = 500, status: Optional[str] = None) -> list[dict]:
    if not is_configured():
        raise RuntimeError("import DB not configured (CMS_DB_URL / _SERVICE_KEY)")
    url = f"{CMS_DB_URL}/rest/v1/blog_recommendations"
    params = {
        "select": "id,title,title_ko,source,url,summary,insight,category_suggestion,tags,status,curated_at",
        "order": "curated_at.desc",
        "limit": str(max(1, min(limit, 1000))),
    }
    if status:
        params["status"] = f"eq.{status}"
    async with httpx.AsyncClient(timeout=30.0) as c:
        r = await c.get(
            url,
            params=params,
            headers={
                "apikey": CMS_DB_KEY,
                "Authorization": f"Bearer {CMS_DB_KEY}",
            },
        )
        if r.status_code >= 400:
            raise RuntimeError(f"fetch HTTP {r.status_code}: {r.text[:300]}")
        return r.json()


def upsert_recommendations(rows: list[dict]) -> dict:
    added = 0
    skipped = 0
    with get_conn() as conn:
        existing = set()
        for r in conn.execute("SELECT url FROM recommendations").fetchall():
            u = (r["url"] or "").strip()
            if u:
                existing.add(u)

        for row in rows:
            url = (row.get("url") or "").strip()
            if not url or url in existing:
                skipped += 1
                continue
            tags = row.get("tags")
            if tags is None:
                tags = []
            elif isinstance(tags, str):
                try:
                    tags = json.loads(tags)
                except Exception:
                    tags = [t.strip() for t in tags.split(",") if t.strip()]
            if not isinstance(tags, list):
                tags = []
            rid = str(uuid.uuid4())
            conn.execute(
                "INSERT INTO recommendations "
                "(rec_id, curated_at, source_name, title, title_ko, url, summary, insight, category, tags_json, status) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    rid,
                    row.get("curated_at"),
                    row.get("source"),
                    row.get("title") or "",
                    row.get("title_ko") or "",
                    url,
                    row.get("summary"),
                    row.get("insight"),
                    row.get("category_suggestion") or "education",
                    json.dumps(tags, ensure_ascii=False),
                    row.get("status") or "pending",
                ),
            )
            existing.add(url)
            added += 1
        conn.commit()
    return {"added": added, "skipped": skipped}
