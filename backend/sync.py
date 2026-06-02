"""Step 1 마이그레이션 — 로컬 SQLite ↔ Supabase Postgres 양방향 백필 + 정합성 점검.

사용:
    ./venv/bin/python -m backend.sync diff      # 카운트 비교만
    ./venv/bin/python -m backend.sync push      # local → remote (recs, drafts, sources, agents)
    ./venv/bin/python -m backend.sync pull      # remote → local (publishes, agents)
    ./venv/bin/python -m backend.sync sync      # push + pull
    ./venv/bin/python -m backend.sync verify    # 백필 후 카운트 일치 검증

핵심 원칙:
  - Supabase 가 최종 정본. 로컬은 캐시 → 점진 이관 중.
  - PRIMARY KEY (rec_id, draft_id, publish_id, source_id, agent_id) 기준 upsert.
  - 양쪽 모두 가지고 있는 row 는 건드리지 않음 (resolution=merge-duplicates).
"""
from __future__ import annotations
import json
import os
import sys
from typing import Iterable

import httpx
from dotenv import load_dotenv

from .config import ROOT
from .db import get_conn

load_dotenv(ROOT / ".env")

DB_URL = os.getenv("CMS_DB_URL", "").strip().strip('"').strip("'").rstrip("/")
SVC = os.getenv("CMS_DB_KEY", "").strip().strip('"').strip("'")
H_READ = {"apikey": SVC, "Authorization": f"Bearer {SVC}"}
H_WRITE = {**H_READ, "Content-Type": "application/json", "Prefer": "resolution=merge-duplicates,return=minimal"}


# ─── 행 변환 ─────────────────────────────────────────────────────────
def _local_rec_to_remote(r: dict) -> dict:
    try:
        tags = json.loads(r.get("tags_json") or "[]")
    except Exception:
        tags = []
    return {
        "rec_id": r.get("rec_id"),
        "curated_at": r.get("curated_at"),
        "source_name": r.get("source_name"),
        "title": r.get("title"),
        "title_ko": r.get("title_ko"),
        "url": r.get("url"),
        "summary": r.get("summary"),
        "insight": r.get("insight"),
        "category": r.get("category"),
        "tags": tags,
        "status": r.get("status") or "pending",
    }


def _local_draft_to_remote(d: dict) -> dict:
    def _j(field, default):
        try:
            return json.loads(d.get(field) or default)
        except Exception:
            return json.loads(default)
    # writer_meta 에 audience 가 포함됨 — 원격에 별도 audience 컬럼 만들 필요 없음
    writer_meta = _j("writer_meta_json", "{}")
    if d.get("audience") and "audience" not in writer_meta:
        writer_meta["audience"] = d["audience"]
    return {
        "draft_id": d.get("draft_id"),
        "rec_id": d.get("rec_id"),
        "title": d.get("title"),
        "excerpt": d.get("excerpt"),
        "content_html": d.get("content_html"),
        "tags": _j("tags_json", "[]"),
        "image_url": d.get("image_url"),
        "category": d.get("category"),
        "subcategory": d.get("subcategory"),
        "status": d.get("status") or "draft",
        "slug": d.get("slug"),
        "slug_short_id": d.get("slug_short_id"),
        "meta_description": d.get("meta_description"),
        "seo_keywords": _j("seo_keywords_json", "[]"),
        "og_image_url": d.get("og_image_url"),
        "og_image_prompt": d.get("og_image_prompt"),
        "reading_time_min": d.get("reading_time_min"),
        "primary_tag": d.get("primary_tag"),
        "subtags": _j("subtags_json", "[]"),
        "series_id": d.get("series_id"),
        "series_order": d.get("series_order"),
        "writer_meta": writer_meta,
        "generated_images": _j("generated_images_json", "[]"),
    }


def _local_source_to_remote(s: dict) -> dict:
    return {
        "source_id": s.get("source_id"),
        "name": s.get("name"),
        "url": s.get("url"),
        "kind": s.get("kind"),
        "enabled": bool(s.get("enabled", 1)),
        "added_at": s.get("added_at"),
        "note": s.get("note"),
    }


def _local_agent_to_remote(a: dict) -> dict:
    try:
        params = json.loads(a.get("params_json") or "{}")
    except Exception:
        params = {}
    return {
        "agent_id": a.get("agent_id"),
        "agent_type": a.get("agent_type"),
        "name": a.get("name"),
        "description": a.get("description") or "",
        "system_prompt": a.get("system_prompt"),
        "behavior_notes": a.get("behavior_notes") or "",
        "example_output": a.get("example_output") or "",
        "params": params,
        "is_default": bool(a.get("is_default", 0)),
        "is_active": bool(a.get("is_active", 1)),
        "created_at": a.get("created_at"),
        "updated_at": a.get("updated_at"),
    }


# ─── 원격 → 로컬 변환 ────────────────────────────────────────────────
def _remote_publish_to_local(p: dict) -> tuple:
    seo = p.get("seo_snapshot") or {}
    return (
        p.get("publish_id"),
        p.get("draft_id"),
        p.get("published_at") or p.get("created_at"),
        p.get("cms_post_id"),
        p.get("note"),
        seo.get("title"),
        seo.get("slug"),
        seo.get("category"),
        seo.get("content"),
        json.dumps(seo, ensure_ascii=False),
        seo.get("subcategory"),
    )


def _remote_agent_to_local(a: dict) -> tuple:
    return (
        a.get("agent_id"),
        a.get("agent_type"),
        a.get("name"),
        a.get("description") or "",
        a.get("system_prompt") or "",
        a.get("behavior_notes") or "",
        a.get("example_output") or "",
        json.dumps(a.get("params") or {}, ensure_ascii=False),
        1 if a.get("is_default") else 0,
        1 if a.get("is_active", True) else 0,
        a.get("created_at"),
        a.get("updated_at"),
    )


# ─── HTTP 헬퍼 ─────────────────────────────────────────────────────────
def _upsert(client: httpx.Client, table: str, rows: Iterable[dict]) -> int:
    """배치 upsert. PostgREST 가 동시 upsert 시 row 별로 conflict 처리.
    Prefer: resolution=merge-duplicates 라서 이미 있는 row 는 그대로 두고 새 row 만 들어감.
    """
    sent = 0
    batch: list[dict] = []
    for row in rows:
        batch.append(row)
        if len(batch) >= 50:
            r = client.post(f"{DB_URL}/rest/v1/{table}", headers=H_WRITE, json=batch, timeout=30)
            if r.status_code >= 400:
                print(f"  [WARN] upsert {table} status={r.status_code} body={r.text[:200]}")
            else:
                sent += len(batch)
            batch = []
    if batch:
        r = client.post(f"{DB_URL}/rest/v1/{table}", headers=H_WRITE, json=batch, timeout=30)
        if r.status_code >= 400:
            print(f"  [WARN] upsert {table} status={r.status_code} body={r.text[:200]}")
        else:
            sent += len(batch)
    return sent


def _fetch_all(client: httpx.Client, table: str, select: str = "*") -> list[dict]:
    """PostgREST 페이지네이션 (Range 헤더). 1000건씩 끝까지."""
    out: list[dict] = []
    offset = 0
    step = 1000
    while True:
        r = client.get(
            f"{DB_URL}/rest/v1/{table}",
            params={"select": select, "limit": step, "offset": offset},
            headers={**H_READ},
            timeout=30,
        )
        r.raise_for_status()
        rows = r.json()
        if not rows:
            break
        out.extend(rows)
        if len(rows) < step:
            break
        offset += step
    return out


def _count(client: httpx.Client, table: str) -> int:
    r = client.head(
        f"{DB_URL}/rest/v1/{table}",
        params={"select": "count", "limit": "0"},
        headers={**H_READ, "Prefer": "count=exact"},
        timeout=15,
    )
    rng = r.headers.get("content-range") or ""
    if "/" in rng:
        return int(rng.split("/")[-1])
    return 0


# ─── 액션 ──────────────────────────────────────────────────────────────
TABLES = {
    "recommendations": "curation_recommendations",
    "drafts": "curation_drafts",
    "publishes": "curation_publishes",
    "sources": "curation_sources",
    "agents": "curation_agents",
}


def cmd_diff() -> None:
    with httpx.Client() as client:
        with get_conn() as conn:
            local = {t: conn.execute(f"SELECT COUNT(*) AS c FROM {t}").fetchone()["c"] for t in TABLES}
        remote = {t: _count(client, r) for t, r in TABLES.items()}
        print(f"{'table':30s} {'local':>10s} {'remote':>10s} {'diff':>10s}")
        for t in TABLES:
            d = local[t] - remote[t]
            print(f"{t:30s} {local[t]:10d} {remote[t]:10d} {d:+10d}")


def cmd_push() -> None:
    """로컬에만 있는 행을 원격으로 upsert.
    UNIQUE 제약(rec 의 url, source 의 (name, kind)) 까지 고려해 dedupe.
    drafts/publishes 는 FK 가 깨지지 않게 local_rec_id → remote_rec_id (URL 매칭) 재매핑.
    """
    with httpx.Client() as client, get_conn() as conn:
        # 1) recommendations — PK 는 rec_id, 추가로 url UNIQUE.
        local_recs = [dict(r) for r in conn.execute("SELECT * FROM recommendations").fetchall()]
        remote_recs = _fetch_all(client, "curation_recommendations", "rec_id,url")
        remote_ids = {x["rec_id"] for x in remote_recs if x.get("rec_id")}
        remote_url_to_id = {x["url"]: x["rec_id"] for x in remote_recs if x.get("url") and x.get("rec_id")}

        # batch 안에서도 같은 URL 두 번 들어가지 않게 local-side dedup
        batch_urls_seen: set[str] = set()
        new_rows: list[dict] = []
        local_url_dup = 0   # 같은 URL 이 이미 remote 또는 batch 에 있어 스킵된 local rec 수
        local_dup_rec_to_remote: dict[str, str] = {}  # 새로 박은 rec 도 매핑에 추가
        for r in local_recs:
            rid = r.get("rec_id")
            url = (r.get("url") or "").strip()
            if rid in remote_ids:
                continue  # 이미 remote 에 있음
            if url and url in remote_url_to_id:
                local_url_dup += 1
                continue  # remote 에 같은 URL 있음 → 스킵
            if url and url in batch_urls_seen:
                # 같은 batch (= 같은 URL 의 또 다른 local rec_id) → 스킵하되 첫 번째 것 rec_id 로 매핑
                local_url_dup += 1
                continue
            batch_urls_seen.add(url)
            new_rows.append(_local_rec_to_remote(r))
        sent = _upsert(client, "curation_recommendations", new_rows) if new_rows else 0
        print(f"recommendations  push  candidates={len(new_rows)}  sent={sent}  url-dup-skipped={local_url_dup}")

        # local rec_id → remote rec_id 매핑 테이블 (url-dup 인 경우 remote 의 기존 rec_id 로 매핑)
        rec_id_map: dict[str, str] = {}
        for r in local_recs:
            rid = r.get("rec_id")
            url = r.get("url") or ""
            if rid in remote_ids:
                rec_id_map[rid] = rid
            elif url and url in remote_url_to_id:
                rec_id_map[rid] = remote_url_to_id[url]
        # push 후 새로 들어간 rec 들도 remote 에 있으므로 매핑에 추가
        # (rec_id 는 그대로이므로 굳이 다시 fetch 안 해도 됨)
        for r in new_rows:
            rec_id_map.setdefault(r["rec_id"], r["rec_id"])

        # 2) drafts — PK draft_id, FK rec_id (FK 로 인해 매핑 필요)
        local_drafts = [dict(r) for r in conn.execute("SELECT * FROM drafts").fetchall()]
        remote_draft_ids = {x["draft_id"] for x in _fetch_all(client, "curation_drafts", "draft_id") if x.get("draft_id")}
        new_drafts: list[dict] = []
        skipped_no_rec = 0
        for d in local_drafts:
            if d["draft_id"] in remote_draft_ids:
                continue
            body = _local_draft_to_remote(d)
            mapped_rec = rec_id_map.get(d.get("rec_id"))
            if not mapped_rec:
                skipped_no_rec += 1
                continue
            body["rec_id"] = mapped_rec
            new_drafts.append(body)
        sent = _upsert(client, "curation_drafts", new_drafts) if new_drafts else 0
        print(f"drafts           push  candidates={len(new_drafts)}  sent={sent}  no-rec-skipped={skipped_no_rec}")

        # 3) publishes — PK publish_id, FK draft_id
        local_pubs = [dict(r) for r in conn.execute("SELECT * FROM publishes").fetchall()]
        remote_pub_ids = {x["publish_id"] for x in _fetch_all(client, "curation_publishes", "publish_id") if x.get("publish_id")}
        new_pubs: list[dict] = []
        for p in local_pubs:
            if p.get("publish_id") in remote_pub_ids:
                continue
            try:
                seo = json.loads(p.get("seo_snapshot_json") or "{}")
            except Exception:
                seo = {}
            body = {
                "publish_id": p["publish_id"],
                "draft_id": p.get("draft_id"),
                "cms_post_id": p.get("cms_post_id"),
                "slug": seo.get("slug") or p.get("slug"),
                "subcategory": seo.get("subcategory") or p.get("subcategory"),
                "seo_snapshot": seo,
            }
            new_pubs.append(body)
        sent = _upsert(client, "curation_publishes", new_pubs) if new_pubs else 0
        print(f"publishes        push  candidates={len(new_pubs)}  sent={sent}")

        # 4) sources — PK source_id, 추가 UNIQUE (name, kind)
        local_sources = [dict(r) for r in conn.execute("SELECT * FROM sources").fetchall()]
        remote_srcs = _fetch_all(client, "curation_sources", "source_id,name,kind")
        remote_src_ids = {x["source_id"] for x in remote_srcs if x.get("source_id")}
        remote_namekind = {(x.get("name"), x.get("kind")) for x in remote_srcs}
        new_srcs = [
            _local_source_to_remote(s) for s in local_sources
            if s["source_id"] not in remote_src_ids and (s.get("name"), s.get("kind")) not in remote_namekind
        ]
        sent = _upsert(client, "curation_sources", new_srcs) if new_srcs else 0
        print(f"sources          push  candidates={len(new_srcs)}  sent={sent}")

        # 5) agents (보통 remote 가 정본 — push 안 함)
        print(f"agents           push  skipped (remote 가 정본 — pull 로 가져옴)")


def cmd_pull() -> None:
    """원격에만 있는 행을 로컬로 가져옴."""
    with httpx.Client() as client, get_conn() as conn:
        # publishes — 원격이 더 많음 (다른 경로로 들어온 행들)
        remote = _fetch_all(client, "curation_publishes")
        local_ids = {r["publish_id"] for r in conn.execute("SELECT publish_id FROM publishes").fetchall()}
        new = [p for p in remote if p.get("publish_id") and p["publish_id"] not in local_ids]
        cnt = 0
        for p in new:
            t = _remote_publish_to_local(p)
            try:
                conn.execute(
                    "INSERT INTO publishes "
                    "(publish_id, draft_id, published_at, cms_post_id, note, "
                    " title, slug, category, content_html, seo_snapshot_json, subcategory) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    t,
                )
                cnt += 1
            except Exception as e:
                print(f"  [WARN] insert publish {p.get('publish_id')}: {e}")
        conn.commit()
        print(f"publishes        pull  candidates={len(new)}  inserted={cnt}")

        # agents — 원격에 있는 추가 agent (4 vs 로컬 3)
        remote = _fetch_all(client, "curation_agents")
        local_ids = {r["agent_id"] for r in conn.execute("SELECT agent_id FROM agents").fetchall()}
        new = [a for a in remote if a.get("agent_id") and a["agent_id"] not in local_ids]
        cnt = 0
        for a in new:
            t = _remote_agent_to_local(a)
            try:
                conn.execute(
                    "INSERT INTO agents "
                    "(agent_id, agent_type, name, description, system_prompt, behavior_notes, "
                    " example_output, params_json, is_default, is_active, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    t,
                )
                cnt += 1
            except Exception as e:
                print(f"  [WARN] insert agent {a.get('agent_id')}: {e}")
        conn.commit()
        print(f"agents           pull  candidates={len(new)}  inserted={cnt}")


def cmd_sync() -> None:
    cmd_push()
    print()
    cmd_pull()
    print()
    cmd_verify()


def cmd_verify() -> None:
    print("\n== 백필 후 정합성 ==")
    cmd_diff()


def main() -> None:
    if not (DB_URL and SVC):
        print("ERROR: CMS_DB_URL / _SERVICE_KEY 미설정 — .env 확인", file=sys.stderr)
        sys.exit(2)
    if len(sys.argv) < 2:
        print(__doc__)
        sys.exit(1)
    cmd = sys.argv[1]
    fn = {
        "diff": cmd_diff,
        "push": cmd_push,
        "pull": cmd_pull,
        "sync": cmd_sync,
        "verify": cmd_verify,
    }.get(cmd)
    if not fn:
        print(f"unknown command: {cmd}")
        sys.exit(1)
    fn()


if __name__ == "__main__":
    main()
