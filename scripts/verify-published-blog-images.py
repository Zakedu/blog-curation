#!/usr/bin/env python3
"""Verify published CMS blog image health.

Read-only check:
  - recent curation_publishes rows
  - published URL HTTP status
  - og_image_url HEAD 200 and width >= 1200
  - inline <img> HEAD 200 and non-empty alt

On failure, post a compact warning to #cms-drafts.
"""
from __future__ import annotations

import argparse
import hashlib
import html
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any

import httpx

ROOT = Path("/path/to/blog-curation")
ENV_PATHS = [
    ROOT / ".env",
    Path(".env"),
    Path(".env"),
]
STATE_DIR = ROOT / "data" / "publish-verify-state"
DEFAULT_CHANNEL_ID = "000000000000000000"
IMG_TAG_RE = re.compile(r"(?is)<img\b[^>]*>")
SRC_ATTR_RE = re.compile(r"""(?is)\bsrc=(["'])([^"']+)\1""")
ALT_ATTR_RE = re.compile(r"""(?is)\balt=(["'])([^"']*)\1""")


def load_env() -> None:
    for path in ENV_PATHS:
        if not path.exists():
            continue
        for line in path.read_text(errors="ignore").splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#") or "=" not in stripped:
                continue
            key, value = stripped.split("=", 1)
            os.environ.setdefault(key, value.strip().strip('"').strip("'"))


def image_size(data: bytes) -> tuple[int | None, int | None]:
    if data.startswith(b"\x89PNG\r\n\x1a\n") and len(data) >= 24:
        return int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big")
    if data.startswith((b"GIF87a", b"GIF89a")) and len(data) >= 10:
        return int.from_bytes(data[6:8], "little"), int.from_bytes(data[8:10], "little")
    if data.startswith(b"\xff\xd8"):
        i = 2
        while i + 9 < len(data):
            if data[i] != 0xFF:
                i += 1
                continue
            marker = data[i + 1]
            i += 2
            if marker in (0xD8, 0xD9):
                continue
            length = int.from_bytes(data[i:i + 2], "big")
            if length < 2:
                break
            if marker in {0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF}:
                return int.from_bytes(data[i + 5:i + 7], "big"), int.from_bytes(data[i + 3:i + 5], "big")
            i += length
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP" and len(data) >= 30 and data[12:16] == b"VP8X":
        return int.from_bytes(data[24:27], "little") + 1, int.from_bytes(data[27:30], "little") + 1
    return None, None


def extract_inline_images(content: str) -> list[dict[str, str]]:
    images: list[dict[str, str]] = []
    for tag in IMG_TAG_RE.findall(content or ""):
        src = SRC_ATTR_RE.search(tag)
        if not src:
            continue
        alt = ALT_ATTR_RE.search(tag)
        images.append({
            "src": html.unescape(src.group(2)).strip(),
            "alt": html.unescape(alt.group(2)).strip() if alt else "",
        })
    return images


def public_url(row: dict[str, Any]) -> str:
    snapshot = row.get("seo_snapshot") or {}
    canonical = (snapshot.get("canonical_path") or "").strip()
    if canonical.startswith("/"):
        return f"https://example.com{canonical}"
    post_id = row.get("cms_post_id") or snapshot.get("id")
    return f"https://example.com/posts/{post_id}" if post_id else "https://example.com/blog"


def fetch_publishes(limit: int) -> list[dict[str, Any]]:
    db_url = os.environ.get("CMS_DB_URL", "").strip().rstrip("/")
    key = os.environ.get("CMS_DB_KEY", "").strip()
    if not db_url or not key:
        raise RuntimeError("CMS_DB_URL / CMS_DB_KEY missing")
    headers = {"apikey": key, "Authorization": f"Bearer {key}"}
    params = {
        "select": "publish_id,draft_id,cms_post_id,slug,published_at,seo_snapshot",
        "order": "published_at.desc",
        "limit": str(limit),
    }
    with httpx.Client(timeout=30.0) as client:
        response = client.get(f"{db_url}/rest/v1/curation_publishes", headers=headers, params=params)
        if response.status_code >= 400:
            raise RuntimeError(f"curation_publishes HTTP {response.status_code}: {response.text[:400]}")
        return response.json()


def check_http_url(client: httpx.Client, url: str, *, label: str) -> list[str]:
    issues: list[str] = []
    try:
        response = client.get(url, follow_redirects=True, timeout=20.0)
    except httpx.HTTPError as exc:
        return [f"{label} GET failed: {url} ({exc})"]
    if response.status_code >= 400:
        issues.append(f"{label} GET {response.status_code}: {url}")
    return issues


def check_image(client: httpx.Client, url: str, *, label: str, min_width: int | None = None) -> list[str]:
    issues: list[str] = []
    if not url.startswith(("http://", "https://")):
        return [f"{label} is not absolute HTTP(S): {url}"]
    try:
        head = client.head(url, follow_redirects=True, timeout=20.0)
    except httpx.HTTPError as exc:
        return [f"{label} HEAD failed: {url} ({exc})"]
    if head.status_code >= 400:
        issues.append(f"{label} HEAD {head.status_code}: {url}")
    try:
        get = client.get(
            url,
            follow_redirects=True,
            headers={"Accept": "image/avif,image/webp,image/apng,image/svg+xml,image/*,*/*;q=0.8"},
            timeout=40.0,
        )
    except httpx.HTTPError as exc:
        issues.append(f"{label} GET failed: {url} ({exc})")
        return issues
    if get.status_code >= 400:
        issues.append(f"{label} GET {get.status_code}: {url}")
        return issues
    content_type = (get.headers.get("content-type") or "").split(";", 1)[0].lower()
    if content_type and not (content_type.startswith("image/") or content_type == "application/octet-stream"):
        issues.append(f"{label} content-type not image: {content_type} {url}")
    width, _height = image_size(get.content)
    if min_width and (width is None or width < min_width):
        issues.append(f"{label} width < {min_width}: {width or 'unknown'} {url}")
    return issues


def verify_row(client: httpx.Client, row: dict[str, Any]) -> dict[str, Any]:
    snapshot = row.get("seo_snapshot") or {}
    content = snapshot.get("content") or ""
    url = public_url(row)
    issues: list[str] = []
    issues.extend(check_http_url(client, url, label="published page"))

    og_url = (snapshot.get("og_image_url") or snapshot.get("imageUrl") or "").strip()
    if not og_url:
        issues.append("og_image_url/imageUrl empty")
    else:
        issues.extend(check_image(client, og_url, label="og_image", min_width=1200))

    for idx, image in enumerate(extract_inline_images(content), start=1):
        src = image["src"]
        if not image["alt"]:
            issues.append(f"inline image #{idx} alt empty: {src}")
        issues.extend(check_image(client, src, label=f"inline image #{idx}", min_width=None))

    return {
        "publish_id": row.get("publish_id"),
        "draft_id": row.get("draft_id"),
        "post_id": row.get("cms_post_id"),
        "published_at": row.get("published_at"),
        "url": url,
        "title": snapshot.get("title") or row.get("slug") or "",
        "image_count": len(extract_inline_images(content)),
        "issues": issues,
    }


def should_alert(signature: str, throttle_seconds: int) -> bool:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    state_file = STATE_DIR / "last-alert.json"
    now = int(time.time())
    if state_file.exists():
        try:
            prev = json.loads(state_file.read_text())
            if prev.get("signature") == signature and now - int(prev.get("ts", 0)) < throttle_seconds:
                return False
        except Exception:
            pass
    state_file.write_text(json.dumps({"signature": signature, "ts": now}, ensure_ascii=False))
    return True


def post_discord_alert(failures: list[dict[str, Any]]) -> None:
    token = os.environ.get("DISCORD_BOT_TOKEN", "").strip()
    channel_id = os.environ.get("CMS_DRAFTS_DISCORD_CHANNEL_ID", DEFAULT_CHANNEL_ID).strip()
    if not token or not channel_id:
        print("[warn] DISCORD_BOT_TOKEN or channel id missing; alert skipped", file=sys.stderr)
        return
    lines = ["⚠ CMS 블로그 발행 이미지 검증 실패"]
    for item in failures[:5]:
        lines.append(f"\n{item.get('title') or item.get('post_id')}\n{item['url']}")
        for issue in item["issues"][:6]:
            lines.append(f"- {issue}")
    if len(failures) > 5:
        lines.append(f"\n외 {len(failures) - 5}건 추가 실패가 있다.")
    text = "\n".join(lines)[:1900]
    response = httpx.post(
        f"https://discord.com/api/v10/channels/{channel_id}/messages",
        headers={"Authorization": f"Bot {token}", "Content-Type": "application/json"},
        json={"content": text},
        timeout=20.0,
    )
    if response.status_code >= 400:
        raise RuntimeError(f"Discord alert HTTP {response.status_code}: {response.text[:300]}")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--limit", type=int, default=20)
    parser.add_argument("--no-alert", action="store_true")
    parser.add_argument("--alert-throttle-seconds", type=int, default=21600)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()

    load_env()
    rows = fetch_publishes(args.limit)
    with httpx.Client(timeout=45.0, headers={"User-Agent": "CMS-publish-image-verify/1.0"}) as client:
        reports = [verify_row(client, row) for row in rows]
    failures = [item for item in reports if item["issues"]]
    payload = {
        "checked": len(reports),
        "failed": len(failures),
        "reports": reports,
    }
    print(json.dumps(payload, ensure_ascii=False, indent=2 if args.json else None))
    if failures and not args.no_alert:
        signature = hashlib.sha256(json.dumps(failures, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        if should_alert(signature, args.alert_throttle_seconds):
            post_discord_alert(failures)
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
