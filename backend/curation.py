"""큐레이션 엔진 — enabled 소스별 독립 Codex CLI 호출 (병렬) → 통합 → 추천 저장."""
from __future__ import annotations
import asyncio
import json
import os
import re
import subprocess
import uuid
from datetime import datetime
from html import unescape
from urllib.parse import urljoin
from typing import Optional

import httpx

from .config import ROOT
from .db import get_conn, resolve_agent

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)

# 동시 codex 호출 상한 (max plan rate 보호)
CONCURRENCY = 5

# 소스 1개당 prefetch 크기 상한
# 큐레이션 prompt에는 기사 URL이 반드시 필요하다. 기존 1200자 plain text는
# 홈페이지 상단 텍스트만 남기고 href를 버려서 모델이 실제 URL을 반환하기 어려웠다.
PREFETCH_MAX = 12000

# 소스 1개당 codex 호출 타임아웃
PER_SOURCE_TIMEOUT = 300  # 5분

_FALLBACK_CURATOR_SYSTEM = """당신은 CMS 블로그의 콘텐츠 큐레이터입니다.
주어진 소스에서 최근 24시간 이내 기사 중 블로그 주제로 활용할 만한 것을 0~2개 선정합니다.

CMS 관점:
- AI와 교육의 융합
- 영어 학습법, 자기주도학습
- 교육 정책·입시 트렌드
- 기술·사회 변화의 교육적 시사점"""


def _load_curator_context(agent_id: Optional[str]) -> str:
    """DB agents 테이블에서 curator 프로필 로드 → system + behavior_notes + example_output 조립."""
    a = resolve_agent(agent_id, "curator")
    if not a:
        return _FALLBACK_CURATOR_SYSTEM
    parts = [a.get("system_prompt") or _FALLBACK_CURATOR_SYSTEM]
    bn = (a.get("behavior_notes") or "").strip()
    if bn:
        parts.append("## 행동 규칙\n" + bn)
    ex = (a.get("example_output") or "").strip()
    if ex:
        parts.append("## 결과 예시\n" + ex)
    return "\n\n".join(parts)


# ------------------------------------------------------------------
# HTML strip / fetch
# ------------------------------------------------------------------
def _strip_html(text: str) -> str:
    text = re.sub(r"<script[^>]*>.*?</script>", "", text, flags=re.DOTALL | re.IGNORECASE)
    text = re.sub(r"<style[^>]*>.*?</style>", "", text, flags=re.DOTALL | re.IGNORECASE)
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def _extract_links_with_context(html: str, base_url: str, limit: int = 80) -> str:
    """홈페이지 HTML에서 기사 후보 링크를 보존한다.

    큐레이터 모델은 실제 URL을 요구받는데, plain text strip만 하면 href가 사라진다.
    그래서 a 태그의 anchor text + 절대 URL을 prompt에 같이 넣는다.
    """
    pairs: list[tuple[str, str]] = []
    seen: set[str] = set()
    for m in re.finditer(r"<a\b[^>]*?href=[\"']([^\"'#]+)[\"'][^>]*>(.*?)</a>", html, flags=re.I | re.S):
        href = unescape(m.group(1).strip())
        text = _strip_html(unescape(m.group(2))).strip()
        if not href or href.startswith(("mailto:", "tel:", "javascript:")):
            continue
        full = urljoin(base_url, href)
        # nav/footer/utility 링크 제거: 기사 후보 텍스트가 너무 짧으면 대부분 잡음이다.
        if len(text) < 8:
            continue
        if full in seen:
            continue
        seen.add(full)
        pairs.append((text[:180], full))
        if len(pairs) >= limit:
            break
    if not pairs:
        return ""
    return "\n".join(f"- {title} — {link}" for title, link in pairs)


def _extract_feed_items(xml: str, base_url: str, limit: int = 50) -> str:
    """RSS/Atom feed에서 title/link/pubDate 후보를 추출한다."""
    items: list[str] = []
    blocks = re.findall(r"<(?:item|entry)\b[\s\S]*?</(?:item|entry)>", xml, flags=re.I)
    for block in blocks[:limit]:
        title_m = re.search(r"<title[^>]*>([\s\S]*?)</title>", block, flags=re.I)
        link_m = re.search(r"<link[^>]*href=[\"']([^\"']+)[\"'][^>]*/?>", block, flags=re.I)
        if not link_m:
            link_m = re.search(r"<link[^>]*>([\s\S]*?)</link>", block, flags=re.I)
        date_m = re.search(r"<(?:pubDate|updated|published)[^>]*>([\s\S]*?)</(?:pubDate|updated|published)>", block, flags=re.I)
        title = _strip_html(unescape(title_m.group(1))) if title_m else ""
        link = unescape(link_m.group(1).strip()) if link_m else ""
        date = _strip_html(unescape(date_m.group(1))) if date_m else ""
        if title and link:
            items.append(f"- {title[:180]} — {urljoin(base_url, link)}" + (f" ({date})" if date else ""))
    return "\n".join(items)


async def _fetch_text(client: httpx.AsyncClient, url: str) -> str:
    try:
        r = await client.get(
            url,
            headers={
                "User-Agent": USER_AGENT,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            },
            timeout=12.0,
            follow_redirects=True,
        )
        if r.status_code >= 400:
            return ""
        raw = r.text
        feed_items = _extract_feed_items(raw, str(r.url))
        link_items = _extract_links_with_context(raw, str(r.url))
        plain = _strip_html(raw)
        parts = []
        if feed_items:
            parts.append("## RSS/Atom 후보\n" + feed_items)
        if link_items:
            parts.append("## 홈페이지 링크 후보\n" + link_items)
        if plain:
            parts.append("## 페이지 텍스트\n" + plain[:3000])
        return "\n\n".join(parts)[:PREFETCH_MAX]
    except Exception:
        return ""


# ------------------------------------------------------------------
# Codex CLI
# ------------------------------------------------------------------
def _extract_codex_output(stdout: str) -> str:
    m = re.search(r"\ncodex\n(.*?)\ntokens used\n", stdout, re.DOTALL)
    if m:
        return m.group(1).strip()
    parts = stdout.split("tokens used")
    if len(parts) > 1:
        tail = parts[-1]
        lines = tail.split("\n", 1)
        if len(lines) >= 2:
            return lines[1].strip()
        return tail.strip()
    return stdout.strip()


def _call_codex_exec(prompt: str, timeout: int = PER_SOURCE_TIMEOUT) -> str:
    env = os.environ.copy()
    env["TERM"] = "dumb"
    # cmux/AI Code 가 NODE_OPTIONS 에 휘발성 require 경로를 박아두면 codex CLI 가
    # 모듈을 못 찾고 즉사한다. 자식 프로세스에선 떼고 호출.
    env.pop("NODE_OPTIONS", None)
    result = subprocess.run(
        ["codex", "exec", "-s", "read-only", "--skip-git-repo-check", prompt],
        capture_output=True,
        text=True,
        timeout=timeout,
        cwd=str(ROOT),
        env=env,
        stdin=subprocess.DEVNULL,
    )
    if result.returncode != 0:
        err = (result.stderr or "")[:400] or (result.stdout or "")[:400]
        raise RuntimeError(f"codex rc={result.returncode}: {err}")
    return _extract_codex_output(result.stdout)


def _call_gpt_curate(prompt: str, timeout: int = PER_SOURCE_TIMEOUT) -> str:
    """OpenAI Chat Completions. JSON 응답을 그대로 반환."""
    from openai import OpenAI
    api_key = os.getenv("OPENAI_API_KEY")
    if not api_key:
        raise RuntimeError("OPENAI_API_KEY 미설정")
    model = os.getenv("OPENAI_MODEL", "gpt-4o-mini")
    client = OpenAI(api_key=api_key, timeout=float(timeout))
    resp = client.chat.completions.create(
        model=model,
        messages=[
            {"role": "system", "content": "You are a research curator for a Korean education magazine. Return ONLY JSON in the exact schema requested. Do not wrap in code fences if not asked."},
            {"role": "user", "content": prompt},
        ],
    )
    return resp.choices[0].message.content or ""


def _call_responses_curate(prompt: str, timeout: int = PER_SOURCE_TIMEOUT) -> str:
    """OpenAI Responses API + web_search tool — codex CLI / GPT chat 보다 실시간 웹 접근 가능.
    LLM 학습 데이터 안에 있는 인기 URL만 추천하는 dedup 문제 해결용.
    """
    from openai import OpenAI
    api_key = os.getenv("OPENAI_API_KEY")
    if not api_key:
        raise RuntimeError("OPENAI_API_KEY 미설정")
    model = os.getenv("OPENAI_MODEL", "gpt-4o-mini")
    client = OpenAI(api_key=api_key, timeout=float(timeout))
    resp = client.responses.create(
        model=model,
        tools=[{"type": "web_search"}],
        input=prompt,
    )
    return resp.output_text or ""


def _call_curate_engine(prompt: str, timeout: int = PER_SOURCE_TIMEOUT) -> str:
    """우선순위: USE_RESPONSES_CURATE=1 > USE_CODEX_CURATE=1 > Chat Completions.
    Responses API 는 web_search 도구가 필요할 때만 명시적으로 켠다.
    """
    if os.getenv("USE_RESPONSES_CURATE", "0") == "1":
        return _call_responses_curate(prompt, timeout)
    if os.getenv("USE_CODEX_CURATE", "0") == "1":
        return _call_codex_exec(prompt, timeout)
    return _call_gpt_curate(prompt, timeout)


def _parse_json(text: str) -> dict:
    if not text:
        return {}
    fence = re.search(r"```(?:json)?\s*(\{[\s\S]*\})\s*```", text)
    if fence:
        try:
            return json.loads(fence.group(1))
        except Exception:
            pass
    obj = re.search(r"\{[\s\S]*\}", text)
    if obj:
        try:
            return json.loads(obj.group(0))
        except Exception:
            pass
    try:
        return json.loads(text)
    except Exception:
        return {}


# ------------------------------------------------------------------
# Per-source prompts
# ------------------------------------------------------------------
def _build_direct_prompt(src: dict, prefetched_text: str, topic: Optional[str], system: str) -> str:
    topic_line = f"우선 주제: {topic}\n" if topic else ""
    return f"""{system}

{topic_line}## 소스 (직접 수집)
- 이름: {src['name']}
- URL: {src.get('url') or ''}

## 수집된 본문 ({len(prefetched_text)}자)
{prefetched_text or '(수집 실패)'}

## 작업 — CMS 매거진 글감으로 변환
위 본문에서 한국 독자에게 의미 있는 사실로 글감이 되는 최근 기사 0~2개를 고른다.
- 본문 안의 원본 사실(수치·연구·기관·인용)을 그대로 인용한다. 창작·과장 금지.
- 한국 독자(학부모/학생/강사/일반 독자) 맥락에서 의미가 있는 사실. 학원·교육 도메인이 아니어도 좋다.
- 없으면 빈 recommendations 반환

## 각 추천에 반드시 포함할 정보
1) 원문 제목·번역 제목·실제 URL
2) summary — 본문이 다룬 사실의 1~2 문장 요약 (한국어, 100~200자)
3) insight — 이 글이 한국 독자에게 어떤 의미를 가지는가, 왜 CMS 매거진에 들어올 가치가 있는가 1~2 문장.
   ⚠ 학원·교실 적용은 본문이 직접 그 영역을 다룰 때만 언급. 일반 사회·기술·문화 기사라면 학원 프레임으로 억지로 끌어오지 말 것.
   ⚠ 대상자(audience)를 단정짓지 말 것. insight 는 "왜 흥미로운가"를 답하고, 대상자 판단은 추후 에디터가 한다.
4) **글감 4종 (key_facts / quotes / data_points / korean_angle)** — 본문 사실 기반
5) tags — 한국어 키워드 5~8 개 (도메인 무관, 본문 핵심을 가리키는 자연스러운 한국어)

## 출력 (JSON만, 마크다운 코드펜스 없이)
{{"recommendations": [
  {{
    "title": "원문 제목",
    "title_ko": "한국어 번역 제목",
    "source": "{src['name']}",
    "url": "실제 URL",
    "summary": "본문 사실 1~2 문장 한국어 요약 (100~200자)",
    "insight": "이 글이 한국 독자에게 갖는 의미 1~2 문장 (학원 프레임 강요 금지)",
    "key_facts": ["본문에 있는 사실 1", "사실 2", "사실 3"],
    "quotes": ["본문에서 직접 인용 가능한 짧은 문장 1~2 개"],
    "data_points": ["수치·연도·기관 명시 1~3 개"],
    "korean_angle": "한국 독자가 받을 의미 한 문장 (영역 무관, 학원 프레임 강요 금지)",
    "category_suggestion": "education | bible",
    "subcategory_suggestion": "ai | english | policy | academy | self-directed | literacy | future | parenting",
    "tags": ["키워드1", "키워드2", ...]
  }}
]}}"""


def _build_search_prompt(src: dict, kind: str, topic: Optional[str], system: str, hours: int = 24) -> str:
    topic_line = f"우선 주제: {topic}\n" if topic else ""
    hint = (
        "이 매체의 홈페이지를 직접 확인하거나 웹 검색해서" if kind == "search_only"
        else "웹 검색으로 site: 연산자 또는 매체명 쿼리를 사용해서"
    )
    return f"""{system}

{topic_line}## 소스 ({kind})
- 이름: {src['name']}
- 사이트: {src.get('url') or ''}

## 작업
{hint} {src['name']}의 최근 {hours}시간 이내 ({max(1, hours // 24)}일) 기사 중 한국 독자에게 의미 있는 0~2개를 고르세요.
- 실제 존재하는 URL만 반환 (존재 불확실하면 포함하지 말 것)
- 없으면 빈 recommendations 반환
- 만들어내거나 짐작 금지
- 학원·교육 도메인 기사가 아니어도 좋음. 한국 독자(학부모/학생/강사/일반 독자) 관점에서 의미가 있으면 됨.

## insight 작성 원칙
- "왜 이 글이 CMS 매거진에 들어올 가치가 있는가 / 한국 독자에게 어떤 의미인가" 를 답한다.
- 학원·교실 적용은 본문이 직접 그 영역을 다룰 때만 언급. 일반 기사라면 학원 프레임으로 억지로 끌어오지 말 것.
- 대상자(audience)를 단정짓지 말 것. 대상자 판단은 추후 에디터가 한다.

## 출력 (JSON만, 마크다운 코드펜스 없이)
{{"recommendations": [
  {{
    "title": "원문 제목",
    "title_ko": "한국어 번역 제목",
    "source": "{src['name']}",
    "url": "실제 URL",
    "summary": "본문 사실 1~2 문장 한국어 요약 (100~200자)",
    "insight": "이 글이 한국 독자에게 갖는 의미 1~2 문장 (학원 프레임 강요 금지)",
    "key_facts": ["본문 사실 1", "사실 2"],
    "quotes": ["원문 인용 짧은 문장"],
    "data_points": ["수치·연도·기관"],
    "korean_angle": "한국 독자가 받을 의미 한 문장 (영역 무관)",
    "category_suggestion": "education | bible",
    "subcategory_suggestion": "ai | english | policy | academy | self-directed | literacy | future | parenting",
    "tags": ["키워드1", "키워드2"]
  }}
]}}"""


# ------------------------------------------------------------------
# Per-source tasks
# ------------------------------------------------------------------
async def _curate_direct(src: dict, prefetched: str, topic: Optional[str], system: str, sem: asyncio.Semaphore) -> tuple[dict, list, Optional[str]]:
    prompt = _build_direct_prompt(src, prefetched, topic, system)
    async with sem:
        loop = asyncio.get_event_loop()
        try:
            raw = await loop.run_in_executor(None, _call_curate_engine, prompt, PER_SOURCE_TIMEOUT)
            recs = _parse_json(raw).get("recommendations") or []
            return (src, recs, None)
        except Exception as e:
            return (src, [], str(e)[:200])


async def _curate_search(src: dict, kind: str, topic: Optional[str], system: str, sem: asyncio.Semaphore, hours: int = 24) -> tuple[dict, list, Optional[str]]:
    prompt = _build_search_prompt(src, kind, topic, system, hours=hours)
    async with sem:
        loop = asyncio.get_event_loop()
        try:
            raw = await loop.run_in_executor(None, _call_curate_engine, prompt, PER_SOURCE_TIMEOUT)
            recs = _parse_json(raw).get("recommendations") or []
            return (src, recs, None)
        except Exception as e:
            return (src, [], str(e)[:200])


# ------------------------------------------------------------------
# Orchestration
# ------------------------------------------------------------------
async def curate_articles(topic: Optional[str] = None, agent_id: Optional[str] = None, hours: int = 24) -> dict:
    system = _load_curator_context(agent_id)

    with get_conn() as conn:
        rows = conn.execute(
            "SELECT source_id, name, url, kind FROM sources WHERE enabled = 1 ORDER BY kind, name"
        ).fetchall()
    sources = [dict(r) for r in rows]
    direct = [s for s in sources if s["kind"] == "direct" and s.get("url")]
    search_only = [s for s in sources if s["kind"] == "search_only"]
    search_query = [s for s in sources if s["kind"] == "search_query"]

    # Step 1: prefetch direct sources in parallel (httpx)
    async with httpx.AsyncClient() as client:
        prefetch_results = await asyncio.gather(
            *(_fetch_text(client, s["url"]) for s in direct),
            return_exceptions=False,
        )
    prefetch_map = {direct[i]["source_id"]: prefetch_results[i] for i in range(len(direct))}

    # Step 2: dispatch per-source codex tasks
    sem = asyncio.Semaphore(CONCURRENCY)
    tasks = []
    for s in direct:
        tasks.append(_curate_direct(s, prefetch_map.get(s["source_id"], ""), topic, system, sem))
    for s in search_only:
        tasks.append(_curate_search(s, "search_only", topic, system, sem, hours))
    for s in search_query:
        tasks.append(_curate_search(s, "search_query", topic, system, sem, hours))

    results = await asyncio.gather(*tasks)

    # Step 3: merge + dedupe by URL
    all_recs: list[dict] = []
    per_source_stat: list[dict] = []
    for src, recs, err in results:
        per_source_stat.append({
            "source_id": src["source_id"],
            "name": src["name"],
            "kind": src["kind"],
            "count": len(recs),
            "error": err,
        })
        for r in recs:
            if not isinstance(r, dict):
                continue
            r["__source_kind"] = src["kind"]
            r["__source_id"] = src["source_id"]
            all_recs.append(r)

    seen_urls: set[str] = set()
    deduped: list[dict] = []
    for r in all_recs:
        url = (r.get("url") or "").strip()
        if not url or url in seen_urls:
            continue
        title = (r.get("title") or r.get("title_ko") or "").strip()
        if not title:
            continue
        seen_urls.add(url)
        deduped.append(r)

    # Step 4: save
    saved = []
    now_iso = datetime.utcnow().isoformat(timespec="seconds") + "Z"
    with get_conn() as conn:
        for r in deduped:
            rid = str(uuid.uuid4())
            conn.execute(
                "INSERT INTO recommendations "
                "(rec_id, curated_at, source_name, title, title_ko, url, summary, insight, category, tags_json, status) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending')",
                (
                    rid, now_iso,
                    r.get("source"), r.get("title") or "", r.get("title_ko") or "",
                    r.get("url"), r.get("summary"), r.get("insight"),
                    r.get("category_suggestion"),
                    json.dumps(r.get("tags") or [], ensure_ascii=False),
                ),
            )
            saved.append({
                "rec_id": rid,
                "curated_at": now_iso,
                "source_name": r.get("source"),
                "title": r.get("title") or "",
                "title_ko": r.get("title_ko") or "",
                "url": r.get("url"),
                "summary": r.get("summary"),
                "insight": r.get("insight"),
                "category": r.get("category_suggestion"),
                "tags": r.get("tags") or [],
                "status": "pending",
            })
        conn.commit()

    ok_count = sum(1 for s in per_source_stat if s["error"] is None)
    err_count = sum(1 for s in per_source_stat if s["error"] is not None)
    return {
        "ok": True,
        "curated_at": now_iso,
        "count": len(saved),
        "recommendations": saved,
        "sources_used": {
            "direct": len(direct),
            "search_only": len(search_only),
            "search_query": len(search_query),
        },
        "per_source": per_source_stat,
        "stat": {
            "sources_ok": ok_count,
            "sources_err": err_count,
            "raw_total": len(all_recs),
            "deduped": len(deduped),
        },
    }
