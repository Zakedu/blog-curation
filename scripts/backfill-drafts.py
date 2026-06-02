#!/usr/bin/env python3
"""
로컬 SQLite 에 만든 초안 중 Supabase curation_drafts 에 없는 것만 업서트.
worker.py 가 폴링 중 httpx 타임아웃으로 죽어서 mirror 놓친 경우 복구용.
"""
import os, httpx, sys

DB = os.getenv("CMS_DB_URL", "").rstrip("/")
SVC = os.getenv("CMS_DB_KEY", "")
LOCAL = os.getenv("BLOG_CURATION_LOCAL_URL", "http://localhost:8001").rstrip("/")
if not DB or not SVC:
    print("CMS_DB_URL / _SERVICE_KEY not set", file=sys.stderr); sys.exit(1)

H = {"apikey": SVC, "Authorization": f"Bearer {SVC}", "Content-Type": "application/json"}

def main():
    with httpx.Client(timeout=30) as c:
        remote = c.get(f"{DB}/rest/v1/curation_drafts?select=draft_id", headers=H)
        remote.raise_for_status()
        remote_ids = {r["draft_id"] for r in remote.json()}
        print(f"remote drafts: {len(remote_ids)}")

        local = c.get(f"{LOCAL}/api/drafts?limit=500&include_published=true")
        local.raise_for_status()
        local_drafts = local.json()
        print(f"local drafts: {len(local_drafts)}")

        missing = [d for d in local_drafts if d["draft_id"] not in remote_ids]
        print(f"missing (to upsert): {len(missing)}")

        ok = err = 0
        for d in missing:
            body = {
                "draft_id": d["draft_id"],
                "rec_id": d.get("rec_id"),
                "title": d.get("title"),
                "excerpt": d.get("excerpt"),
                "content_html": d.get("content_html"),
                "tags": d.get("tags") or [],
                "image_url": d.get("image_url"),
                "category": d.get("category"),
                "subcategory": d.get("subcategory"),
                "status": d.get("status") or "draft",
                "slug": d.get("slug"),
                "slug_short_id": d.get("slug_short_id"),
                "meta_description": d.get("meta_description"),
                "seo_keywords": d.get("seo_keywords") or [],
                "og_image_url": d.get("og_image_url"),
                "og_image_prompt": d.get("og_image_prompt"),
                "reading_time_min": d.get("reading_time_min"),
                "primary_tag": d.get("primary_tag"),
                "subtags": d.get("subtags") or [],
                "series_id": d.get("series_id"),
                "series_order": d.get("series_order"),
                "writer_meta": d.get("writer_meta") or {},
                "generated_images": d.get("generated_images") or [],
            }
            r = c.post(
                f"{DB}/rest/v1/curation_drafts",
                headers={**H, "Prefer": "resolution=merge-duplicates,return=minimal"},
                json=body,
            )
            if r.status_code < 400:
                ok += 1
                print(f"  OK  {d['draft_id'][:8]} · {d.get('title','')[:50]}")
            else:
                err += 1
                print(f"  ERR {d['draft_id'][:8]} · {r.status_code} · {r.text[:140]}")
        print(f"done: {ok} upserted, {err} errors")

if __name__ == "__main__":
    main()
