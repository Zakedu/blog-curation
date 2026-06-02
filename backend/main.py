"""blog-curation — FastAPI entrypoint.

실행: uvicorn backend.main:app --host 0.0.0.0 --port 8001 --reload
"""
from __future__ import annotations
import hashlib
import hmac
import html
import json
import os
import re
import secrets
import urllib.error
import urllib.parse
import urllib.request
import uuid
from typing import Optional
import asyncio
from datetime import datetime
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from .config import FRONTEND_DIR, ROOT, OPENAI_API_KEY, OPENAI_MODEL
from .db import init_db, seed_defaults_if_empty, seed_agents_if_empty, get_conn
from .curation import curate_articles
from .drafting import generate_draft
from . import longblack as lb
from . import image_gen as imggen
from . import publisher
from . import admin_import
from . import storage as storage_mod
from . import enrichment

app = FastAPI(title="blog-curation", version="0.3.0")


# ── HTTP Basic 인증 미들웨어 ────────────────────────────────────────────
# .env 의 BLOG_CURATION_AUTH_USER / BLOG_CURATION_AUTH_PASS 가 모두 채워지면
# 모든 요청에 Basic 인증을 강제. 미설정 시 인증 없이 통과 (로컬 개발용).
# ngrok / cloudflared 같은 외부 노출 시에 반드시 채울 것.
_AUTH_USER = os.getenv("BLOG_CURATION_AUTH_USER", "").strip()
_AUTH_PASS = os.getenv("BLOG_CURATION_AUTH_PASS", "").strip()
_AUTH_REALM = "blog-curation"
_AUTH_COOKIE_NAME = "bcurat_auth"
_AUTH_COOKIE_TTL = 60 * 60 * 24 * 7  # 1주일


def _credentials_match(user: str, pw: str) -> bool:
    if not _AUTH_USER or not _AUTH_PASS:
        return True
    try:
        return (
            secrets.compare_digest(user.encode("utf-8"), _AUTH_USER.encode("utf-8"))
            and secrets.compare_digest(pw.encode("utf-8"), _AUTH_PASS.encode("utf-8"))
        )
    except Exception:
        return False


def _decode_basic(token: str) -> tuple[str, str] | None:
    import base64
    try:
        decoded = base64.b64decode(token).decode("utf-8", errors="ignore")
    except Exception:
        return None
    if ":" not in decoded:
        return None
    user, _, pw = decoded.partition(":")
    return user, pw


def _is_authed(req: Request) -> bool:
    if not _AUTH_USER or not _AUTH_PASS:
        return True  # 인증 미설정 → 로컬 개발 모드

    # 1) Authorization: Basic <base64>
    auth = req.headers.get("authorization", "")
    if auth.lower().startswith("basic "):
        creds = _decode_basic(auth[6:])
        if creds and _credentials_match(*creds):
            return True

    # 2) Cookie bcurat_auth=<base64> — 처음 Basic 인증 통과한 뒤에 서버가 심는 값.
    # 이 덕에 페이지 진입 navigation 한 번만 통과하면 그 뒤 fetch/XHR 들도 같은
    # 자격을 자동으로 들고 다닐 수 있음 (브라우저가 same-origin cookie 를 자동 첨부).
    cookie_token = req.cookies.get(_AUTH_COOKIE_NAME, "")
    if cookie_token:
        creds = _decode_basic(cookie_token)
        if creds and _credentials_match(*creds):
            return True

    return False


@app.middleware("http")
async def basic_auth_middleware(request: Request, call_next):
    # /api/ping 은 헬스체크라 인증 면제, /review 는 서명 토큰 기반 읽기 전용 검수 화면이다.
    if (
        request.url.path == "/api/ping"
        or request.url.path.startswith("/review/")
        or request.url.path.startswith("/review-image/")
    ):
        return await call_next(request)

    if not _is_authed(request):
        return Response(
            status_code=401,
            content="Authentication required",
            headers={"WWW-Authenticate": f'Basic realm="{_AUTH_REALM}"'},
        )

    response = await call_next(request)

    # Authorization 헤더로 통과한 요청에는 cookie 도 같이 심어준다 (이미 있으면 갱신).
    # 같은 origin 의 모든 동기/비동기 요청에 자동으로 따라붙어서 401 사슬을 끊음.
    auth_header = request.headers.get("authorization", "")
    if auth_header.lower().startswith("basic ") and _AUTH_USER and _AUTH_PASS:
        token = auth_header[6:].strip()
        # 기존 cookie 와 같으면 굳이 다시 안 심음
        if request.cookies.get(_AUTH_COOKIE_NAME, "") != token:
            response.set_cookie(
                key=_AUTH_COOKIE_NAME,
                value=token,
                max_age=_AUTH_COOKIE_TTL,
                httponly=True,
                samesite="lax",
                secure=request.url.scheme == "https",
                path="/",
            )
    return response

_img_dir = ROOT / "data" / "generated_images"
_img_dir.mkdir(parents=True, exist_ok=True)
app.mount("/images", StaticFiles(directory=str(_img_dir)), name="images")

KINDS = {"direct", "search_only", "search_query"}


class SourceCreate(BaseModel):
    name: str
    url: Optional[str] = None
    kind: str
    note: Optional[str] = None


class SourceUpdate(BaseModel):
    name: Optional[str] = None
    url: Optional[str] = None
    kind: Optional[str] = None
    note: Optional[str] = None
    enabled: Optional[bool] = None


class CurateRequest(BaseModel):
    topic: Optional[str] = None
    agent_id: Optional[str] = None
    hours: Optional[int] = None  # 검색 윈도우 (기본 24시간, 최대 168=일주일)


class DraftGenRequest(BaseModel):
    rec_id: str
    additional: Optional[str] = None
    agent_id: Optional[str] = None
    longblack_override: Optional[dict] = None   # {"primary": "...", "secondary": "..."}
    skip_images: Optional[bool] = False
    audience: Optional[str] = None  # parent | academy | student | general


class DraftRecommendRequest(BaseModel):
    """rec_id 하나를 받아 OpenAI로 audience + 각도 + 톤 추천."""
    rec_id: str


class AgentCreate(BaseModel):
    agent_type: str
    name: str
    description: Optional[str] = ""
    system_prompt: str
    behavior_notes: Optional[str] = ""
    example_output: Optional[str] = ""
    params_json: Optional[dict] = None
    is_default: bool = False


class AgentUpdate(BaseModel):
    name: Optional[str] = None
    description: Optional[str] = None
    system_prompt: Optional[str] = None
    behavior_notes: Optional[str] = None
    example_output: Optional[str] = None
    params_json: Optional[dict] = None
    is_default: Optional[bool] = None
    is_active: Optional[bool] = None


class DraftUpdate(BaseModel):
    title: Optional[str] = None
    excerpt: Optional[str] = None
    content_html: Optional[str] = None
    category: Optional[str] = None
    tags: Optional[list] = None
    status: Optional[str] = None


class PublishRequest(BaseModel):
    title: Optional[str] = None
    excerpt: Optional[str] = None
    content: Optional[str] = None
    tags: Optional[list] = None
    category: Optional[str] = None
    subcategory: Optional[str] = None
    author: Optional[str] = None
    date: Optional[str] = None
    imageUrl: Optional[str] = None
    id: Optional[str] = None  # 선택: 외부 post_id 지정


@app.on_event("startup")
async def _startup():
    init_db()
    seed_defaults_if_empty()
    seed_agents_if_empty()


@app.get("/")
async def root():
    return FileResponse(
        FRONTEND_DIR / "index.html",
        headers={"Cache-Control": "no-store, must-revalidate", "Pragma": "no-cache"},
    )


@app.get("/api/ping")
async def ping():
    return {"ok": True, "app": "blog-curation", "version": "0.3.0"}


def _review_secret() -> str:
    return (
        os.getenv("BLOG_CURATION_REVIEW_SECRET", "").strip()
        or _AUTH_PASS
        or os.getenv("CMS_DB_KEY", "").strip()
    )


def _review_token(draft_id: str) -> str:
    secret = _review_secret()
    if not secret:
        return ""
    digest = hmac.new(secret.encode("utf-8"), draft_id.encode("utf-8"), hashlib.sha256).hexdigest()
    return digest[:40]


def _valid_review_token(draft_id: str, token: str) -> bool:
    expected = _review_token(draft_id)
    return bool(expected and token and secrets.compare_digest(token, expected))


def _json_list(value: str | None) -> list:
    try:
        data = json.loads(value or "[]")
        return data if isinstance(data, list) else []
    except Exception:
        return []


def _json_dict(value: str | None) -> dict:
    try:
        data = json.loads(value or "{}")
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _review_draft_from_remote(row: dict) -> dict:
    """Map Supabase curation_drafts rows into the local review-row shape."""
    return {
        "draft_id": row.get("draft_id"),
        "rec_id": row.get("rec_id"),
        "title": row.get("title"),
        "excerpt": row.get("excerpt"),
        "content_html": row.get("content_html"),
        "tags_json": json.dumps(row.get("tags") or [], ensure_ascii=False),
        "image_url": row.get("image_url"),
        "category": row.get("category"),
        "status": row.get("status"),
        "writer_meta_json": json.dumps(row.get("writer_meta") or {}, ensure_ascii=False),
        "generated_images_json": json.dumps(row.get("generated_images") or [], ensure_ascii=False),
        "slug": row.get("slug"),
        "subcategory": row.get("subcategory"),
        "meta_description": row.get("meta_description"),
        "seo_keywords_json": json.dumps(row.get("seo_keywords") or [], ensure_ascii=False),
        "og_image_url": row.get("og_image_url"),
        "reading_time_min": row.get("reading_time_min"),
        "primary_tag": row.get("primary_tag"),
        "subtags_json": json.dumps(row.get("subtags") or [], ensure_ascii=False),
        "series_id": row.get("series_id"),
        "series_order": row.get("series_order"),
        "created_at": row.get("created_at"),
        "updated_at": row.get("updated_at"),
    }


async def _fetch_remote_review_draft(draft_id: str) -> dict | None:
    db_url = os.getenv("CMS_DB_URL", "").strip().strip('"').strip("'").rstrip("/")
    service_key = os.getenv("CMS_DB_KEY", "").strip().strip('"').strip("'")
    if not db_url or not service_key:
        return None
    select = ",".join(
        [
            "draft_id",
            "rec_id",
            "title",
            "excerpt",
            "content_html",
            "tags",
            "image_url",
            "category",
            "status",
            "writer_meta",
            "generated_images",
            "slug",
            "subcategory",
            "meta_description",
            "seo_keywords",
            "og_image_url",
            "reading_time_min",
            "primary_tag",
            "subtags",
            "series_id",
            "series_order",
            "created_at",
            "updated_at",
        ]
    )
    try:
        import httpx

        async with httpx.AsyncClient(timeout=20.0) as client:
            response = await client.get(
                f"{db_url}/rest/v1/curation_drafts",
                params={"draft_id": f"eq.{draft_id}", "select": select, "limit": "1"},
                headers={
                    "apikey": service_key,
                    "Authorization": f"Bearer {service_key}",
                },
            )
        if response.status_code >= 400:
            return None
        rows = response.json()
    except Exception:
        return None
    if not isinstance(rows, list) or not rows:
        return None
    return _review_draft_from_remote(rows[0])


def _safe_review_body(value: str | None) -> str:
    body = value or "<p>본문 비어있음</p>"
    body = re.sub(r"(?is)<script[^>]*>.*?</script>", "", body)
    body = re.sub(r"""(?is)\son\w+\s*=\s*("[^"]*"|'[^']*'|[^\s>]+)""", "", body)
    return body


def _review_image_urls(draft: dict) -> list[str]:
    urls: list[str] = []

    def add(value) -> None:
        if isinstance(value, dict):
            add(value.get("url") or value.get("src"))
            return
        if isinstance(value, list):
            for item in value:
                add(item)
            return
        text = str(value or "").strip()
        if text.startswith(("http://", "https://", "/images/")):
            urls.append(text)

    add(draft.get("image_url"))
    add(draft.get("og_image_url"))
    add(_json_list(draft.get("generated_images_json")))
    for match in re.findall(r"""(?i)<img[^>]+src=["']([^"']+)["']""", draft.get("content_html") or ""):
        add(match)

    seen: set[str] = set()
    return [url for url in urls if not (url in seen or seen.add(url))]


def _review_image_src(url: str, *, force_https: bool = False) -> str:
    # HTTPS review pages cannot load plain HTTP images. LAN review pages can,
    # and preserving the original URL avoids breaking sources without HTTPS.
    if force_https and url.startswith("http://"):
        return "https://" + url[len("http://"):]
    return url


async def _load_review_draft(draft_id: str) -> dict | None:
    remote = await _fetch_remote_review_draft(draft_id)
    if remote:
        return remote
    sql = (
        "SELECT draft_id, rec_id, title, excerpt, content_html, tags_json, image_url, category, status, "
        "writer_meta_json, generated_images_json, slug, subcategory, meta_description, seo_keywords_json, "
        "og_image_url, reading_time_min, primary_tag, subtags_json, created_at, updated_at "
        "FROM drafts WHERE draft_id = ? LIMIT 1"
    )
    with get_conn() as conn:
        row = conn.execute(sql, (draft_id,)).fetchone()
    if row:
        return dict(row)
    return None


def _review_public_image_src(url: str, *, draft_id: str, token: str, proxy_external: bool) -> str:
    url = (url or "").strip()
    if not proxy_external or not url.startswith(("http://", "https://")):
        return url
    return (
        f"/review-image/{urllib.parse.quote(draft_id)}"
        f"?token={urllib.parse.quote(token)}&url={urllib.parse.quote(url, safe='')}"
    )


def _rewrite_review_body_images(body: str, *, draft_id: str, token: str, proxy_external: bool) -> str:
    def rewrite_tag(match: re.Match) -> str:
        tag = match.group(0)
        src_match = re.search(r"""(?is)\bsrc=(["'])([^"']+)\1""", tag)
        if not src_match:
            return tag
        src = _review_public_image_src(
            src_match.group(2),
            draft_id=draft_id,
            token=token,
            proxy_external=proxy_external,
        )
        tag = tag[: src_match.start(2)] + html.escape(src, quote=True) + tag[src_match.end(2) :]
        if not re.search(r"""(?is)\breferrerpolicy=""", tag):
            tag = re.sub(r"\s*/?>$", ' referrerpolicy="no-referrer">', tag, count=1)
        if not re.search(r"""(?is)\bloading=""", tag):
            tag = re.sub(r"\s*/?>$", ' loading="lazy">', tag, count=1)
        return tag

    return re.sub(r"(?is)<img\b[^>]*>", rewrite_tag, body)


def _body_has_image(body: str) -> bool:
    return bool(re.search(r"""(?i)<img[^>]+src=["'][^"']+["']""", body or ""))


@app.get("/review-image/{draft_id}")
async def public_review_image(draft_id: str, token: str = "", url: str = ""):
    if not _valid_review_token(draft_id, token):
        return Response(status_code=403, content="Invalid review image link", media_type="text/plain")

    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return Response(status_code=400, content="Invalid image URL", media_type="text/plain")

    draft = await _load_review_draft(draft_id)
    if not draft:
        return Response(status_code=404, content="Draft not found", media_type="text/plain")
    allowed_urls = set(_review_image_urls(draft))
    if url not in allowed_urls:
        return Response(status_code=403, content="Image not in draft", media_type="text/plain")

    def fetch_image() -> tuple[int, str, bytes]:
        request = urllib.request.Request(
            url,
            headers={
                "User-Agent": "Mozilla/5.0",
                "Accept": "image/avif,image/webp,image/apng,image/svg+xml,image/*,*/*;q=0.8",
                "Referer": f"{parsed.scheme}://{parsed.netloc}/",
            },
        )
        with urllib.request.urlopen(request, timeout=20) as response:
            return response.status, response.headers.get("content-type", "application/octet-stream"), response.read()

    try:
        upstream_status, upstream_content_type, upstream_content = await asyncio.to_thread(fetch_image)
    except Exception:
        return Response(status_code=502, content="Image fetch failed", media_type="text/plain")

    if upstream_status >= 400:
        return Response(status_code=502, content="Image upstream failed", media_type="text/plain")
    media_type = upstream_content_type.split(";", 1)[0]
    return Response(
        content=upstream_content,
        media_type=media_type,
        headers={"Cache-Control": "public, max-age=1800"},
    )


@app.get("/review/{draft_id}")
async def public_draft_review(request: Request, draft_id: str, token: str = ""):
    if not _valid_review_token(draft_id, token):
        return Response(
            status_code=403,
            content="Invalid or expired review link",
            media_type="text/plain; charset=utf-8",
        )

    draft = await _load_review_draft(draft_id)
    if not draft:
        return Response(status_code=404, content="Draft not found", media_type="text/plain; charset=utf-8")

    tags = _json_list(draft.get("tags_json"))
    keywords = _json_list(draft.get("seo_keywords_json"))
    writer_meta = _json_dict(draft.get("writer_meta_json"))
    images = _review_image_urls(draft)
    title = html.escape(draft.get("title") or "(제목 없음)")
    excerpt = html.escape(draft.get("excerpt") or "")
    audience = html.escape(str(writer_meta.get("audience") or draft.get("category") or "general"))
    status = html.escape(draft.get("status") or "draft")
    category = html.escape(draft.get("category") or "-")
    tag_text = html.escape(", ".join(str(x) for x in tags[:12]) or "-")
    keyword_text = html.escape(", ".join(str(x) for x in keywords[:12]) or "-")
    meta_description = html.escape(draft.get("meta_description") or "")
    forwarded_proto = (request.headers.get("x-forwarded-proto") or "").split(",", 1)[0].strip().lower()
    force_https_images = (forwarded_proto or request.url.scheme) == "https"
    raw_body = _safe_review_body(draft.get("content_html"))
    image_html = ""
    if images and not _body_has_image(raw_body):
        hero_src = _review_public_image_src(
            images[0],
            draft_id=draft_id,
            token=token,
            proxy_external=force_https_images,
        )
        image_html = (
            f'<figure><img src="{html.escape(hero_src)}" '
            'alt="" loading="eager" referrerpolicy="no-referrer" /></figure>'
        )
    image_list = "".join(
        f'<li><a href="{html.escape(_review_image_src(url, force_https=force_https_images))}" '
        f'target="_blank" rel="noopener noreferrer">{html.escape(url)}</a></li>'
        for url in images[:8]
    ) or "<li>-</li>"
    body = _rewrite_review_body_images(
        raw_body,
        draft_id=draft_id,
        token=token,
        proxy_external=force_https_images,
    )
    page = f"""<!doctype html>
<html lang="ko">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>{title} · 초안 검수</title>
  <style>
    :root {{
      --color-primary-500: #0066FF;
      --color-accent-500: #FF6B35;
      --color-neutral-900: #0F172A;
      --color-neutral-700: #334155;
      --color-neutral-500: #64748B;
      --color-neutral-200: #E2E8F0;
      --color-neutral-50: #F8FAFC;
    }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      font-family: Pretendard, Inter, system-ui, -apple-system, BlinkMacSystemFont, sans-serif;
      color: var(--color-neutral-900);
      background: var(--color-neutral-50);
      line-height: 1.6;
    }}
    main {{ max-width: 880px; margin: 0 auto; padding: 32px 20px 64px; }}
    header {{ border-bottom: 1px solid var(--color-neutral-200); padding-bottom: 20px; margin-bottom: 28px; }}
    .eyebrow {{ color: var(--color-primary-500); font-size: 13px; font-weight: 700; margin-bottom: 8px; }}
    h1 {{ font-size: clamp(28px, 5vw, 42px); line-height: 1.25; margin: 0 0 12px; letter-spacing: 0; }}
    .excerpt {{ color: var(--color-neutral-700); font-size: 17px; margin: 0; }}
    .meta {{ display: flex; flex-wrap: wrap; gap: 8px; margin-top: 16px; }}
    .badge {{ border: 1px solid var(--color-neutral-200); border-radius: 9999px; padding: 4px 10px; font-size: 12px; background: white; color: var(--color-neutral-700); }}
    figure {{ margin: 24px 0; }}
    img {{ width: 100%; height: auto; border-radius: 10px; display: block; }}
    article {{ background: white; border: 1px solid var(--color-neutral-200); border-radius: 10px; padding: 24px; }}
    article h2, article h3 {{ line-height: 1.25; margin-top: 28px; }}
    article p {{ margin: 14px 0; }}
    section {{ margin-top: 24px; padding-top: 20px; border-top: 1px solid var(--color-neutral-200); }}
    h2 {{ font-size: 18px; line-height: 1.25; margin: 0 0 10px; }}
    .small {{ color: var(--color-neutral-500); font-size: 13px; }}
    a {{ color: var(--color-primary-500); word-break: break-all; }}
    ul {{ padding-left: 20px; }}
  </style>
</head>
<body>
  <main>
    <header>
      <div class="eyebrow">초안 검수 · 읽기 전용</div>
      <h1>{title}</h1>
      <p class="excerpt">{excerpt}</p>
      <div class="meta">
        <span class="badge">status {status}</span>
        <span class="badge">category {category}</span>
        <span class="badge">audience {audience}</span>
      </div>
    </header>
    {image_html}
    <article>{body}</article>
    <section>
      <h2>SEO / 분류</h2>
      <p class="small">meta: {meta_description or "-"}</p>
      <p class="small">tags: {tag_text}</p>
      <p class="small">keywords: {keyword_text}</p>
    </section>
    <section>
      <h2>이미지 후보</h2>
      <ul class="small">{image_list}</ul>
    </section>
    <section>
      <p class="small">수정·발행은 Discord 카드의 발행 버튼 또는 인증된 관리자 화면에서 처리한다.</p>
    </section>
  </main>
</body>
</html>"""
    return Response(content=page, media_type="text/html; charset=utf-8")


# ------------------------------------------------------------------
# Agents
# ------------------------------------------------------------------
AGENT_TYPES = {"curator", "writer"}


def _row_to_agent(r) -> dict:
    d = dict(r)
    try:
        d["params"] = json.loads(d.pop("params_json") or "{}")
    except Exception:
        d["params"] = {}
    return d


@app.get("/api/agents")
async def list_agents(agent_type: Optional[str] = None, include_inactive: bool = False):
    sql = "SELECT * FROM agents"
    wheres: list = []
    args: list = []
    if not include_inactive:
        wheres.append("is_active = 1")
    if agent_type:
        if agent_type not in AGENT_TYPES:
            raise HTTPException(400, f"invalid agent_type: {agent_type}")
        wheres.append("agent_type = ?")
        args.append(agent_type)
    if wheres:
        sql += " WHERE " + " AND ".join(wheres)
    sql += " ORDER BY agent_type, is_default DESC, updated_at DESC"
    with get_conn() as conn:
        rows = conn.execute(sql, args).fetchall()
    return [_row_to_agent(r) for r in rows]


@app.get("/api/agents/{aid}")
async def get_agent_route(aid: str):
    with get_conn() as conn:
        r = conn.execute("SELECT * FROM agents WHERE agent_id = ?", (aid,)).fetchone()
    if not r:
        raise HTTPException(404, "not found")
    return _row_to_agent(r)


@app.post("/api/agents")
async def create_agent(body: AgentCreate):
    if body.agent_type not in AGENT_TYPES:
        raise HTTPException(400, f"invalid agent_type: {body.agent_type}")
    name = (body.name or "").strip()
    if not name:
        raise HTTPException(400, "name required")
    if not (body.system_prompt or "").strip():
        raise HTTPException(400, "system_prompt required")
    aid = str(uuid.uuid4())
    with get_conn() as conn:
        if body.is_default:
            conn.execute(
                "UPDATE agents SET is_default = 0 WHERE agent_type = ?",
                (body.agent_type,),
            )
        conn.execute(
            "INSERT INTO agents (agent_id, agent_type, name, description, system_prompt, "
            "behavior_notes, example_output, params_json, is_default, is_active) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1)",
            (
                aid, body.agent_type, name, body.description or "",
                body.system_prompt, body.behavior_notes or "", body.example_output or "",
                json.dumps(body.params_json or {}, ensure_ascii=False),
                1 if body.is_default else 0,
            ),
        )
        conn.commit()
    return {"agent_id": aid}


@app.patch("/api/agents/{aid}")
async def update_agent(aid: str, body: AgentUpdate):
    with get_conn() as conn:
        row = conn.execute("SELECT agent_type FROM agents WHERE agent_id = ?", (aid,)).fetchone()
        if not row:
            raise HTTPException(404, "not found")
        agent_type = row["agent_type"]
        fields: list = []
        values: list = []
        for col in ("name", "description", "system_prompt", "behavior_notes", "example_output"):
            v = getattr(body, col)
            if v is not None:
                fields.append(f"{col} = ?")
                values.append(v)
        if body.params_json is not None:
            fields.append("params_json = ?")
            values.append(json.dumps(body.params_json, ensure_ascii=False))
        if body.is_default is not None:
            if body.is_default:
                conn.execute(
                    "UPDATE agents SET is_default = 0 WHERE agent_type = ? AND agent_id != ?",
                    (agent_type, aid),
                )
                fields.append("is_default = ?")
                values.append(1)
            else:
                fields.append("is_default = ?")
                values.append(0)
        if body.is_active is not None:
            fields.append("is_active = ?")
            values.append(1 if body.is_active else 0)
        if not fields:
            return {"ok": True, "updated": 0}
        fields.append("updated_at = CURRENT_TIMESTAMP")
        values.append(aid)
        conn.execute(f"UPDATE agents SET {', '.join(fields)} WHERE agent_id = ?", values)
        conn.commit()
    return {"ok": True}


@app.delete("/api/agents/{aid}")
async def delete_agent(aid: str):
    with get_conn() as conn:
        cur = conn.execute("DELETE FROM agents WHERE agent_id = ?", (aid,))
        conn.commit()
        if cur.rowcount == 0:
            raise HTTPException(404, "not found")
    return {"ok": True}


# ------------------------------------------------------------------
# LongBlack read-only assets
# ------------------------------------------------------------------
@app.get("/api/longblack/status")
async def longblack_status():
    return {
        "available": lb.is_available(),
        "db_path": str(lb.LONGBLACK_DB),
    }


@app.get("/api/longblack/categories")
async def longblack_categories():
    return lb.list_categories()


@app.get("/api/longblack/pack")
async def longblack_pack(primary: str, secondary: str):
    pack = lb.get_persona_pack(primary, secondary)
    if not pack:
        raise HTTPException(404, f"no pack for {primary} / {secondary}")
    return pack


@app.get("/api/longblack/sentences")
async def longblack_sentences(
    primary: Optional[str] = None,
    secondary: Optional[str] = None,
    sentence_type: Optional[str] = None,
    q: Optional[str] = None,
    limit: int = 50,
):
    with lb._lb_conn() as c:
        sql = (
            "SELECT sentence_type, sentence_text, pattern_text, why_it_works, score, "
            "primary_category, secondary_category, title "
            "FROM writing_curated_sentences"
        )
        args: list = []
        wh: list = []
        if primary:
            wh.append("primary_category = ?"); args.append(primary)
        if secondary:
            wh.append("secondary_category = ?"); args.append(secondary)
        if sentence_type:
            wh.append("sentence_type = ?"); args.append(sentence_type)
        if q:
            wh.append("sentence_text LIKE ?"); args.append(f"%{q}%")
        if wh:
            sql += " WHERE " + " AND ".join(wh)
        sql += " ORDER BY CAST(score AS REAL) DESC LIMIT ?"
        args.append(max(1, min(limit, 500)))
        rows = c.execute(sql, args).fetchall()
    return [dict(r) for r in rows]


@app.get("/api/longblack/sentence_types")
async def longblack_sentence_types():
    with lb._lb_conn() as c:
        rows = c.execute(
            "SELECT DISTINCT sentence_type FROM writing_curated_sentences "
            "WHERE sentence_type IS NOT NULL AND sentence_type != '' ORDER BY sentence_type"
        ).fetchall()
    return [r[0] for r in rows]


@app.post("/api/longblack/match/{rec_id}")
async def longblack_match(rec_id: str):
    with get_conn() as conn:
        r = conn.execute(
            "SELECT rec_id, title, title_ko, url, summary, insight, category, source_name, tags_json "
            "FROM recommendations WHERE rec_id = ?", (rec_id,)
        ).fetchone()
    if not r:
        raise HTTPException(404, "recommendation not found")
    rec = dict(r)
    try:
        rec["tags"] = json.loads(rec.pop("tags_json") or "[]")
    except Exception:
        rec["tags"] = []
    match = lb.match_category_via_codex(rec)
    if not match:
        raise HTTPException(500, "match failed")
    pack = lb.get_persona_pack(match["primary_category"], match["secondary_category"])
    return {"match": match, "pack": pack}


# ------------------------------------------------------------------
# Image gen status
# ------------------------------------------------------------------
@app.get("/api/imagegen/status")
async def imagegen_status():
    return {
        "available": imggen.has_api_key(),
        "model": imggen.OPENAI_IMAGE_MODEL,
    }


# ------------------------------------------------------------------
# Publishing to example.com
# ------------------------------------------------------------------
@app.get("/api/cms/status")
async def cms_status():
    from .config import CMS_SUPABASE_URL, CMS_DB_URL
    return {
        "configured": publisher.is_configured(),
        "storage_configured": storage_mod.is_configured(),
        "import_configured": admin_import.is_configured(),
        "publish_project": CMS_SUPABASE_URL,
        "import_project": CMS_DB_URL,
    }


@app.post("/api/import/cms-recommendations")
async def import_cms_recs(limit: int = 500, status: Optional[str] = None):
    if not admin_import.is_configured():
        raise HTTPException(500, "service role key not configured")
    try:
        rows = await admin_import.fetch_cms_recommendations(limit=limit, status=status)
    except Exception as e:
        raise HTTPException(500, f"fetch failed: {e}")
    result = admin_import.upsert_recommendations(rows)
    return {"fetched": len(rows), **result}


@app.get("/api/cms/categories")
async def cms_categories():
    try:
        cats = await publisher.fetch_cms_categories()
    except Exception as e:
        raise HTTPException(500, f"fetch categories failed: {e}")
    return cats


def _parse_draft_json_fields(d: dict) -> dict:
    for source, target, default in [
        ("tags_json", "tags", []),
        ("seo_keywords_json", "seo_keywords", []),
        ("subtags_json", "subtags", []),
        ("writer_meta_json", "writer_meta", {}),
        ("generated_images_json", "generated_images", []),
    ]:
        if source not in d:
            continue
        raw = d.pop(source)
        try:
            parsed = json.loads(raw or ("{}" if isinstance(default, dict) else "[]"))
        except Exception:
            parsed = default
        d[target] = parsed if isinstance(parsed, type(default)) else default
    return d


async def _load_draft_row(draft_id: str) -> dict:
    remote = await _fetch_remote_review_draft(draft_id)
    if remote:
        return _parse_draft_json_fields(dict(remote))

    with get_conn() as conn:
        r = conn.execute("SELECT * FROM drafts WHERE draft_id = ?", (draft_id,)).fetchone()
    if not r:
        raise HTTPException(404, "draft not found")
    d = dict(r)
    return _parse_draft_json_fields(d)


@app.post("/api/drafts/{draft_id}/publish")
async def publish_draft_route(draft_id: str, body: PublishRequest):
    if not publisher.is_configured():
        raise HTTPException(500, "cms Supabase not configured (.env: CMS_SUPABASE_URL / _ANON_KEY)")
    draft = await _load_draft_row(draft_id)
    override = {k: v for k, v in body.dict().items() if v is not None and v != ""}
    post_body = publisher.build_post_body(draft, override)
    try:
        resp = await publisher.publish_post(post_body)
    except Exception as e:
        raise HTTPException(500, f"publish failed: {e}")

    publish_id = str(uuid.uuid4())
    seo_snapshot = {
        "slug": post_body.get("slug"),
        "slug_short_id": post_body.get("slug_short_id"),
        "canonical_path": post_body.get("canonical_path"),
        "meta_description": post_body.get("meta_description"),
        "seo_keywords": post_body.get("seo_keywords") or [],
        "og_image_url": post_body.get("og_image_url"),
        "reading_time_min": post_body.get("reading_time_min"),
        "primary_tag": post_body.get("primary_tag"),
    }
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO publishes (publish_id, draft_id, cms_post_id, note, slug, subcategory, seo_snapshot_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                publish_id, draft_id, post_body["id"], "ok",
                post_body.get("slug"), post_body.get("subcategory"),
                json.dumps(seo_snapshot, ensure_ascii=False),
            ),
        )
        conn.execute(
            "UPDATE drafts SET status = 'published', updated_at = CURRENT_TIMESTAMP WHERE draft_id = ?",
            (draft_id,),
        )
        conn.commit()
    return {
        "ok": True,
        "publish_id": publish_id,
        "cms_post_id": post_body["id"],
        "public_url": publisher.public_url(post_body["id"]),
        "post_body": post_body,
        "supabase_response": resp,
    }


@app.get("/api/publishes")
async def list_publishes(limit: int = 100):
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT p.publish_id, p.draft_id, p.published_at, p.cms_post_id, p.note, "
            "d.title, d.category, d.excerpt FROM publishes p "
            "LEFT JOIN drafts d ON d.draft_id = p.draft_id "
            "ORDER BY p.published_at DESC LIMIT ?",
            (limit,),
        ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["public_url"] = publisher.public_url(d["cms_post_id"]) if d.get("cms_post_id") else None
        out.append(d)
    return out


# ------------------------------------------------------------------
# SEO Enrichment (Step 7)
# ------------------------------------------------------------------
@app.get("/api/enrichment/backlog")
async def enrichment_backlog(include_published: bool = True):
    rows = enrichment.list_drafts_needing_seo(include_published=include_published)
    return {"count": len(rows), "items": rows}


class EnrichRunRequest(BaseModel):
    draft_ids: Optional[list[str]] = None  # None → backlog 전체


@app.post("/api/enrichment/run")
async def enrichment_run(body: EnrichRunRequest):
    if body.draft_ids is None:
        rows = enrichment.list_drafts_needing_seo(include_published=True)
        ids = [r["draft_id"] for r in rows]
    else:
        ids = body.draft_ids
    if not ids:
        return {"job_id": None, "message": "nothing to enrich"}
    job_id = enrichment.start_enrich_job(ids)
    return {"job_id": job_id, "queued": len(ids)}


@app.get("/api/enrichment/jobs")
async def enrichment_jobs():
    return enrichment.list_enrich_jobs()


@app.post("/api/enrichment/kv-run")
async def enrichment_kv_run(category: str = "education"):
    """cms KV 에 이미 발행된 post 중 slug 없는 것들 일괄 보강 (category 필터)."""
    job_id = enrichment.start_kv_enrich_job(category)
    return {"job_id": job_id, "category": category}


@app.get("/api/enrichment/jobs/{job_id}")
async def enrichment_job(job_id: str):
    j = enrichment.get_enrich_job(job_id)
    if not j:
        raise HTTPException(404, "not found")
    return j


@app.delete("/api/publishes/{publish_id}")
async def unpublish(publish_id: str):
    """cms 에서 post 삭제 + publishes 레코드 정리."""
    with get_conn() as conn:
        r = conn.execute(
            "SELECT draft_id, cms_post_id FROM publishes WHERE publish_id = ?",
            (publish_id,),
        ).fetchone()
    if not r:
        raise HTTPException(404, "not found")
    draft_id = r["draft_id"]
    post_id = r["cms_post_id"]
    try:
        await publisher.delete_post(post_id)
    except Exception as e:
        raise HTTPException(500, f"delete on cms failed: {e}")
    with get_conn() as conn:
        conn.execute("DELETE FROM publishes WHERE publish_id = ?", (publish_id,))
        conn.execute(
            "UPDATE drafts SET status = 'draft', updated_at = CURRENT_TIMESTAMP WHERE draft_id = ?",
            (draft_id,),
        )
        conn.commit()
    return {"ok": True}


# ------------------------------------------------------------------
# Sources
# ------------------------------------------------------------------
@app.get("/api/sources")
async def list_sources():
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT source_id, name, url, kind, enabled, added_at, note "
            "FROM sources ORDER BY kind, name"
        ).fetchall()
    return [dict(r) for r in rows]


@app.post("/api/sources")
async def create_source(body: SourceCreate):
    if body.kind not in KINDS:
        raise HTTPException(400, f"invalid kind: {body.kind}")
    name = (body.name or "").strip()
    if not name:
        raise HTTPException(400, "name required")
    url = (body.url or "").strip() or None
    sid = str(uuid.uuid4())
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO sources (source_id, name, url, kind, note, enabled) "
            "VALUES (?, ?, ?, ?, ?, 1)",
            (sid, name, url, body.kind, body.note),
        )
        conn.commit()
    return {"source_id": sid}


@app.patch("/api/sources/{sid}")
async def update_source(sid: str, body: SourceUpdate):
    fields: list[str] = []
    values: list = []
    if body.name is not None:
        fields.append("name = ?"); values.append(body.name.strip())
    if body.url is not None:
        fields.append("url = ?"); values.append(body.url.strip() or None)
    if body.kind is not None:
        if body.kind not in KINDS:
            raise HTTPException(400, f"invalid kind: {body.kind}")
        fields.append("kind = ?"); values.append(body.kind)
    if body.note is not None:
        fields.append("note = ?"); values.append(body.note)
    if body.enabled is not None:
        fields.append("enabled = ?"); values.append(1 if body.enabled else 0)
    if not fields:
        return {"ok": True, "updated": 0}
    values.append(sid)
    with get_conn() as conn:
        cur = conn.execute(
            f"UPDATE sources SET {', '.join(fields)} WHERE source_id = ?", values
        )
        conn.commit()
        if cur.rowcount == 0:
            raise HTTPException(404, "not found")
    return {"ok": True}


@app.delete("/api/sources/{sid}")
async def delete_source(sid: str):
    with get_conn() as conn:
        cur = conn.execute("DELETE FROM sources WHERE source_id = ?", (sid,))
        conn.commit()
        if cur.rowcount == 0:
            raise HTTPException(404, "not found")
    return {"ok": True}


# ------------------------------------------------------------------
# Curation (codex CLI)
# ------------------------------------------------------------------
@app.post("/api/curate/run")
async def curate_run(body: Optional[CurateRequest] = None):
    topic = (body.topic.strip() if body and body.topic else None) or None
    agent_id = body.agent_id if body else None
    raw_hours = body.hours if body else None
    hours = max(1, min(168, int(raw_hours))) if raw_hours else 24
    try:
        result = await curate_articles(topic, agent_id=agent_id, hours=hours)
    except Exception as e:
        raise HTTPException(500, f"curate failed: {e}")

    # 원격 Supabase 미러링 — worker 경유 안 해도 일관성 보장.
    # Prefer: resolution=merge-duplicates 로 중복 url 안전.
    import os, httpx
    DB_URL = (os.getenv("CMS_DB_URL") or os.getenv("CMS_DB_URL", "")).strip().strip('"').strip("'").rstrip("/")
    SVC = (os.getenv("CMS_DB_KEY") or os.getenv("CMS_DB_KEY", "")).strip().strip('"').strip("'")
    recs = result.get("recommendations") or []
    mirrored = 0
    if DB_URL and SVC and recs:
        H = {"apikey": SVC, "Authorization": f"Bearer {SVC}", "Content-Type": "application/json",
             "Prefer": "resolution=merge-duplicates,return=minimal"}
        async with httpx.AsyncClient() as client:
            for rec in recs:
                body_row = {
                    "rec_id": rec.get("rec_id"),
                    "curated_at": rec.get("curated_at"),
                    "source_name": rec.get("source_name"),
                    "title": rec.get("title"),
                    "title_ko": rec.get("title_ko"),
                    "url": rec.get("url"),
                    "summary": rec.get("summary"),
                    "insight": rec.get("insight"),
                    "category": rec.get("category"),
                    "tags": rec.get("tags") or [],
                    "status": rec.get("status") or "pending",
                }
                try:
                    r = await client.post(f"{DB_URL}/rest/v1/curation_recommendations",
                                          headers=H, json=body_row, timeout=15)
                    if r.status_code < 400:
                        mirrored += 1
                except Exception:
                    pass
    result["supabase_mirrored"] = mirrored
    return result


@app.get("/api/recommendations")
async def list_recs(
    limit: int = 100,
    status: Optional[str] = None,
    since_hours: Optional[int] = 24,
    include_drafted: bool = False,
):
    sql = (
        "SELECT rec_id, curated_at, source_name, title, title_ko, url, summary, "
        "insight, category, tags_json, status FROM recommendations"
    )
    args: list = []
    wheres: list = []
    if status:
        wheres.append("status = ?")
        args.append(status)
    elif not include_drafted:
        # 기본: 초안 생성된 추천은 숨김 (다음 단계인 drafts 탭으로 이동됨)
        wheres.append("(status IS NULL OR status = 'pending')")
    if since_hours is not None and since_hours > 0:
        from datetime import datetime as _dt, timedelta as _td
        cutoff = (_dt.utcnow() - _td(hours=since_hours)).isoformat(timespec="seconds") + "Z"
        wheres.append("curated_at >= ?")
        args.append(cutoff)
    if wheres:
        sql += " WHERE " + " AND ".join(wheres)
    sql += " ORDER BY curated_at DESC, rec_id DESC LIMIT ?"
    args.append(limit)
    with get_conn() as conn:
        rows = conn.execute(sql, args).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        try:
            d["tags"] = json.loads(d.pop("tags_json") or "[]")
        except Exception:
            d["tags"] = []
        out.append(d)
    return out


@app.delete("/api/recommendations/{rec_id}")
async def delete_rec(rec_id: str):
    with get_conn() as conn:
        cur = conn.execute("DELETE FROM recommendations WHERE rec_id = ?", (rec_id,))
        conn.commit()
        if cur.rowcount == 0:
            raise HTTPException(404, "not found")
    return {"ok": True}


# ------------------------------------------------------------------
# Drafts
# ------------------------------------------------------------------
_draft_jobs: dict[str, dict] = {}
_JOB_LIMIT = 200


def _now_iso() -> str:
    return datetime.utcnow().isoformat(timespec="seconds") + "Z"


def _prune_draft_jobs() -> None:
    if len(_draft_jobs) <= _JOB_LIMIT:
        return
    # oldest finished jobs 먼저 제거
    items = sorted(
        _draft_jobs.items(),
        key=lambda kv: (0 if kv[1].get("status") == "running" else 1, kv[1].get("started_at", "")),
        reverse=False,
    )
    to_drop = len(_draft_jobs) - _JOB_LIMIT
    for k, v in items:
        if to_drop <= 0:
            break
        if v.get("status") != "running":
            _draft_jobs.pop(k, None)
            to_drop -= 1


async def _run_draft_job(job_id: str, body: DraftGenRequest) -> None:
    try:
        # audience validation: 4개 중 하나만, 아니면 general
        audience = (body.audience or "general").strip().lower()
        if audience not in ("parent", "academy", "student", "general"):
            audience = "general"
        d = await generate_draft(
            body.rec_id,
            body.additional,
            agent_id=body.agent_id,
            longblack_override=body.longblack_override,
            skip_images=bool(body.skip_images),
            audience=audience,
        )
        j = _draft_jobs.get(job_id)
        if j is not None:
            j["status"] = "done"
            j["draft_id"] = d.get("draft_id")
            j["draft_title"] = d.get("title")
            j["finished_at"] = _now_iso()
            j["writer_mode"] = (d.get("writer_meta") or {}).get("mode")
    except Exception as e:
        j = _draft_jobs.get(job_id)
        if j is not None:
            j["status"] = "error"
            j["error"] = str(e)[:500]
            j["finished_at"] = _now_iso()


@app.post("/api/drafts/recommend")
async def drafts_recommend(body: DraftRecommendRequest):
    """추천(rec) 한 건을 받아 OpenAI로 audience + 각도 + 톤 + must-include 추천.
    어드민의 'STEP 1 · 초안 준비' 화면이 진입 직후 호출 → 4개 라디오를 미리 채움.
    빠른 응답 (5~10초). 실패해도 graceful fallback (audience='general').
    """
    with get_conn() as conn:
        row = conn.execute(
            "SELECT rec_id, title, title_ko, url, summary, insight, category, tags_json, source_name "
            "FROM recommendations WHERE rec_id = ?",
            (body.rec_id,),
        ).fetchone()
    if not row:
        raise HTTPException(404, "recommendation not found")
    rec = dict(row)
    try:
        tags = json.loads(rec.get("tags_json") or "[]")
    except Exception:
        tags = []

    sys_prompt = (
        "너는 CMS 블로그 에디터다. 추천 기사 메타를 보고 "
        "이 글을 누구에게(audience), 어떤 각도(key_angle)로, 어떤 톤으로 써야 할지 추천한다.\n"
        "audience 는 다음 4가지 중 정확히 하나만 선택:\n"
        "  - parent: 한국 중·고등 자녀를 둔 학부모\n"
        "  - academy: 한국 학원 강사·과외·학교 교사\n"
        "  - student: 한국 중3~재수생\n"
        "  - general: 위 셋 어디에도 자연스럽게 맞지 않는 일반 한국 독자 (학원/교육 연결이 인위적이면 무조건 general)\n"
        "출력은 JSON 객체 하나만. 마크다운 fence 금지."
    )
    user_prompt = (
        f"## 추천 메타\n"
        f"- 매체: {rec.get('source_name') or '?'}\n"
        f"- 원문 제목: {rec.get('title') or ''}\n"
        f"- 한국어 제목 후보: {rec.get('title_ko') or ''}\n"
        f"- 한줄 요약: {rec.get('summary') or ''}\n"
        f"- 한국 적용 인사이트: {rec.get('insight') or ''}\n"
        f"- 카테고리: {rec.get('category') or 'general'}\n"
        f"- 태그: {', '.join(tags) if tags else '(없음)'}\n\n"
        "## 출력 JSON 스키마\n"
        "{\n"
        '  "audience": "parent | academy | student | general",\n'
        '  "key_angle": "이 글이 다룰 핵심 각도를 한 문장 (한국어, 50~80자)",\n'
        '  "tone_brief": "어떤 톤으로 써야 하는지 한 줄 (예: 분석적·관찰자 시점, 감정 과잉 금지)",\n'
        '  "must_include": ["빠뜨리면 안되는 데이터/사실/인용 1~3개"],\n'
        '  "rationale": "audience 선택 이유를 한 두 문장으로 (한국어, 80~150자)"\n'
        "}\n\n"
        "## 판단 가이드\n"
        "- 본문이 직접 교육·학습·입시·학원을 다루지 않으면 audience='general' 이 정답.\n"
        "- 학부모/강사/학생 중 어느 한 집단에게 명백히 가장 의미가 큰 글이면 그쪽 선택.\n"
        "- 애매하면 general 로 가서 본문 주제 그대로 마무리하는 게 안전.\n"
    )

    fallback = {
        "audience": "general",
        "key_angle": rec.get("summary") or rec.get("title_ko") or rec.get("title") or "",
        "tone_brief": "분석적·관찰자 시점. 감정 과잉 금지.",
        "must_include": [],
        "rationale": "AI 추천값을 잠시 만들지 못해 기본값으로 채웠다. 화면에서 대상과 톤을 직접 조정할 수 있다.",
    }
    api_key = OPENAI_API_KEY
    if not api_key:
        return {"ok": True, "rec_id": body.rec_id, **fallback, "engine": "fallback", "model": "fallback"}

    try:
        from openai import AsyncOpenAI

        client = AsyncOpenAI(api_key=api_key, timeout=30.0)
        resp = await client.chat.completions.create(
            model=OPENAI_MODEL,
            messages=[
                {"role": "system", "content": sys_prompt},
                {"role": "user", "content": user_prompt},
            ],
            response_format={"type": "json_object"},
        )
        text = (resp.choices[0].message.content or "").strip()
        import re as _re
        m = _re.search(r"\{[\s\S]*\}", text)
        parsed = json.loads(m.group(0)) if m else {}
        audience = (parsed.get("audience") or "general").strip().lower()
        if audience not in ("parent", "academy", "student", "general"):
            audience = "general"
        must = parsed.get("must_include") or []
        if not isinstance(must, list):
            must = []
        return {
            "ok": True,
            "rec_id": body.rec_id,
            "audience": audience,
            "key_angle": (parsed.get("key_angle") or fallback["key_angle"])[:400],
            "tone_brief": (parsed.get("tone_brief") or fallback["tone_brief"])[:300],
            "must_include": [str(x)[:200] for x in must[:5]],
            "rationale": (parsed.get("rationale") or fallback["rationale"])[:500],
            "engine": "openai",
            "model": resp.model or OPENAI_MODEL,
        }
    except Exception as e:
        print(f"[drafts_recommend] failed: {e}", flush=True)
        return {
            "ok": True,
            "rec_id": body.rec_id,
            **fallback,
            "engine": "fallback",
            "model": "fallback",
            "fallback_reason": str(e)[:200],
        }


@app.post("/api/drafts/generate")
async def drafts_generate(body: DraftGenRequest):
    # 추천 기본 메타만 미리 로드 (UI 진행 표시용)
    with get_conn() as conn:
        r = conn.execute(
            "SELECT title, title_ko, source_name FROM recommendations WHERE rec_id = ?",
            (body.rec_id,),
        ).fetchone()
    if not r:
        raise HTTPException(404, "recommendation not found")

    job_id = str(uuid.uuid4())
    _draft_jobs[job_id] = {
        "job_id": job_id,
        "rec_id": body.rec_id,
        "rec_title": (r["title_ko"] or r["title"] or ""),
        "rec_source": r["source_name"] or "",
        "status": "running",
        "started_at": _now_iso(),
        "finished_at": None,
        "draft_id": None,
        "draft_title": None,
        "writer_mode": None,
        "error": None,
    }
    _prune_draft_jobs()
    asyncio.create_task(_run_draft_job(job_id, body))
    return {
        "ok": True,
        "job_id": job_id,
        "status": "running",
        "rec_id": body.rec_id,
        "message": "initiated — poll /api/draft-jobs for progress",
    }


@app.get("/api/draft-jobs")
async def list_draft_jobs():
    jobs = list(_draft_jobs.values())
    jobs.sort(key=lambda x: x.get("started_at", ""), reverse=True)
    return jobs[:100]


@app.get("/api/draft-jobs/{job_id}")
async def get_draft_job(job_id: str):
    j = _draft_jobs.get(job_id)
    if not j:
        raise HTTPException(404, "draft job not found")
    return j


@app.delete("/api/draft-jobs/{job_id}")
async def ack_draft_job(job_id: str):
    _draft_jobs.pop(job_id, None)
    return {"ok": True}


@app.get("/api/drafts")
async def list_drafts(limit: int = 100, include_published: bool = False):
    sql = (
        "SELECT draft_id, rec_id, title, excerpt, content_html, tags_json, image_url, category, status, "
        "writer_meta_json, generated_images_json, "
        "slug, slug_short_id, subcategory, meta_description, seo_keywords_json, "
        "og_image_url, og_image_prompt, reading_time_min, primary_tag, subtags_json, "
        "series_id, series_order, "
        "created_at, updated_at "
        "FROM drafts"
    )
    args: list = []
    if not include_published:
        # 기본: 발행된 초안은 숨김 (다음 단계인 publishes 탭으로 이동됨)
        sql += " WHERE status IS NULL OR status != 'published'"
    sql += " ORDER BY created_at DESC LIMIT ?"
    args.append(limit)
    with get_conn() as conn:
        rows = conn.execute(sql, args).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        try:
            d["tags"] = json.loads(d.pop("tags_json") or "[]")
        except Exception:
            d["tags"] = []
        try:
            d["writer_meta"] = json.loads(d.pop("writer_meta_json") or "{}")
        except Exception:
            d["writer_meta"] = {}
        try:
            d["generated_images"] = json.loads(d.pop("generated_images_json") or "[]")
        except Exception:
            d["generated_images"] = []
        try:
            d["seo_keywords"] = json.loads(d.pop("seo_keywords_json") or "[]")
        except Exception:
            d["seo_keywords"] = []
        try:
            d["subtags"] = json.loads(d.pop("subtags_json") or "[]")
        except Exception:
            d["subtags"] = []
        out.append(d)
    return out


@app.patch("/api/drafts/{draft_id}")
async def update_draft(draft_id: str, body: DraftUpdate):
    fields: list[str] = []
    values: list = []
    if body.title is not None:
        fields.append("title = ?"); values.append(body.title)
    if body.excerpt is not None:
        fields.append("excerpt = ?"); values.append(body.excerpt)
    if body.content_html is not None:
        fields.append("content_html = ?"); values.append(body.content_html)
    if body.category is not None:
        fields.append("category = ?"); values.append(body.category)
    if body.tags is not None:
        fields.append("tags_json = ?"); values.append(json.dumps(body.tags, ensure_ascii=False))
    if body.status is not None:
        fields.append("status = ?"); values.append(body.status)
    fields.append("updated_at = CURRENT_TIMESTAMP")
    values.append(draft_id)
    with get_conn() as conn:
        cur = conn.execute(
            f"UPDATE drafts SET {', '.join(fields)} WHERE draft_id = ?", values
        )
        conn.commit()
        if cur.rowcount == 0:
            raise HTTPException(404, "not found")
    return {"ok": True}


@app.delete("/api/drafts/{draft_id}")
async def delete_draft(draft_id: str):
    with get_conn() as conn:
        cur = conn.execute("DELETE FROM drafts WHERE draft_id = ?", (draft_id,))
        conn.commit()
        if cur.rowcount == 0:
            raise HTTPException(404, "not found")
    return {"ok": True}
