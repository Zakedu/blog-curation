"""초안 생성 엔진 — recommendation → OpenAI → CMS 블로그 HTML 본문.

톤 원칙: 마케팅·광고 금지, 분석 칼럼(HBR/NYT op-ed) 톤.
금지 패턴은 SYSTEM_PROMPT의 "금지" 섹션 참고.
"""
from __future__ import annotations
import asyncio
import json
import os
import re
import urllib.request
import uuid
from html import unescape
from typing import Optional
from urllib.parse import urljoin

import httpx

from .config import ROOT
from .db import get_conn, resolve_agent
from . import longblack as lb
from . import image_gen as imggen
from . import seo as seomod
from . import storage as storage_mod

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)

# 짧은 칼럼 톤 샘플 (가상 주제, 구조·말투·문장 호흡 참조용).
# AI가 이 구조를 모방하되 내용은 추천 원문 기반으로 새로 쓴다.
COLUMN_STYLE_SAMPLE = """<p>2024년 골든글로브 시상식, 로버트 다우니 주니어는 수상 소감을 시작하며 담담하게 말했다. "베타 차단제를 복용했으니 오늘 밤은 수월할 것 같습니다." 농담처럼 들렸지만, 그 발언은 미국에서 조용히 확산 중인 현상의 단면이다.</p>
<p>프로프라놀롤(propranolol)은 1960년대부터 심장 부정맥과 고혈압 치료에 쓰여온 약물이다. 최근 몇 년간 처방 건수가 급증하고 있는데, 이 약물이 심박수를 안정시키는 동시에 무대 공포증의 신체 증상—식은땀, 속 울렁거림, 빠른 맥박—을 완화한다는 사실이 알려지면서다. People 매거진은 지난해 물었다. "왜 갑자기 모두가 수십 년 된 이 진정제를 복용하고 있는가?"</p>
<h3>무대 밖에서 자라는 무대 공포증</h3>
<p>The Atlantic의 메건 가버(Megan Garber)는 신간 <em>Screen People: How We Entertained Ourselves Into a State of Emergency</em>에서 이 물음에 하나의 답을 제시한다. 스마트폰과 소셜 미디어가 무대 공포증을 무대 위로만 가두지 않게 됐다는 것이다.</p>
<p>스마트폰은 사실상 소형 이동식 방송 스튜디오다. 그것을 손에 쥔 모든 사람은 촬영감독이자 감독이자 프로듀서이자 배급자가 된다. 동시에—그것을 쥐지 않은 모든 사람도—언제든 타인의 렌즈에 포착될 수 있는 잠재적 출연자가 된다. 공원에서 산책하든, 카페에서 커피를 마시든, 지하철에 앉아 있든, 그 장면이 편집되어 수백만 명의 피드에 올라갈 가능성은 항상 열려 있다.</p>
<h3>빅 에브리원의 감시</h3>
<p>가버는 조지 오웰의 <em>1984</em>를 경유해 이 구조를 짚는다. 오웰이 묘사한 텔레스크린은 오락과 감시의 포털이자 누가 언제 당신을 보고 있는지 알 수 없게 만드는 장치였다. 오늘날의 스마트폰은 그 논리를 반복하되, 감시 주체를 빅 브라더에서 <strong>빅 에브리원(Big Everyone)</strong>으로 대체한다.</p>
<p>이 변화가 만들어내는 취약성은 구체적이다. 맥락에서 이탈될 수 있고, 타인의 내러티브에서 주인공 대신 엑스트라나 조연, 혹은 소도구로 등장할 수 있다. 영웅으로 편집될 수도 있고, 악당이나 농담의 소재가 될 수도 있다. 이 불확실성이 공공장소에서 단순히 존재하는 행위에 새로운 긴장감을 부여한다.</p>
<h3>삶을 연기하는 것과 사는 것의 경계</h3>
<p>소셜 미디어의 개인 방송 기능은 본래 연결을 강화할 것으로 기대됐다. 가버의 분석은 반대 방향을 가리킨다. 이 기능이 직접적 인간 상호작용과 그 사이에 일종의 스크림(scrim)—반투명 막—을 설치했다는 것이다. 온라인 공간에서 사람들은 단지 서로 교류하는 인간이 아니다. 잠재적 비평가들로 구성된 관중을 상대하는 배우이기도 하다.</p>
<p>가버의 표현을 빌리면, 현대인은 동시에 두 가지로 존재한다. "인간이자 오브젝트, 3차원 몸이자 2차원 이미지, 주체(who)이자 대상(what)." 요리나 하이킹 같은 사적 행위조차 "어떻게 보일 것인가"라는 관중 지향적 시선과 결합되면서, 삶을 연기하는 것과 실제로 사는 것 사이의 경계가 침식된다.</p>
<h3>연결이 만든 거리</h3>
<p>가버의 논지는 역설을 중심에 놓는다. 연결을 약속한 기술이 거리를 만들었다. 스마트폰이 구축한 퍼포먼스 문화는 진정한 상호작용의 공간을 좁히고, 연출된 자아와 관중 사이의 관계를 확장한다. 무대 공포증이 더 이상 무대 위 퍼포머만의 문제가 아닌 이유다.</p>
<p>퍼포먼스 불안이 하나의 생활 방식으로 자리 잡고 있다면, 대응의 방향도 개인 차원의 증상 관리를 넘어서야 한다. 어떤 사회가 모든 구성원에게 상시 퍼포먼스를 요구하는지—그 구조적 조건을 묻는 것이 선행되어야 한다.</p>
<p><a href="https://www.theatlantic.com/culture/2026/04/screen-people-stage-fright-performance-anxiety/686803/" target="_blank" rel="noopener">[출처: The Atlantic - The New Age of Performance Anxiety]</a></p>"""

HUMANIZE_KOREAN_RULES = """## 한국어 AI 어색함 회피 규칙
`im-not-ai`의 humanize-korean 룰을 CMS 칼럼용으로 요약 적용한다.

- 번역투 금지: "~에 대해", "~를 통해", "~에 있어서", "~와 관련하여", "가지고 있다", "~에 의해", "~되어진다"를 기본 표현으로 쓰지 않는다. 목적어·주어·동사를 한국어 어순에 맞게 바로 세운다.
- 가능성 남발 금지: "~할 수 있다"를 반복하지 않는다. 단언 가능한 문장은 현재형으로 쓴다.
- 구조 공식 금지: "먼저-반면-결국", "결론적으로/따라서/요약하면/정리하면" 같은 표지어로 글을 끌고 가지 않는다. 흐름은 문단 내용으로 만든다.
- AI 관용구 금지: "시사하는 바가 크다", "주목할 만하다", "본질적으로", "지금이야말로", "혁신적/획기적/압도적" 같은 평가어를 쓰지 않는다. 필요한 판단은 구체 사실로 쓴다.
- 헤딩 금지: "X: Y" 콜론형 헤딩, 숫자 리스티클 헤딩, 범용 헤딩을 피한다. 글 고유의 명사와 동사로 짧게 쓴다.
- 문장 리듬: 같은 길이와 같은 종결을 4문장 이상 반복하지 않는다. 단문과 장문을 섞되, 격식체 평서형은 유지한다.
- 보존 가드: 고유명사, 수치, 날짜, 단위, 직접 인용, 제품명, 기관명은 임의로 바꾸지 않는다.
"""


SYSTEM_PROMPT = """당신은 에디토리얼 에세이를 쓰는 한국어 칼럼니스트다.
롱블랙 · The Atlantic · The New Yorker · 뉴욕타임스 op-ed 의 톤을 지향한다.
마케팅·요약 블로그가 아니라, 하나의 주제를 구체 장면에서 개념으로 확장하는 서술적 에세이다.

""" + HUMANIZE_KOREAN_RULES + """

## 허용 HTML 태그
<p>, <br/>, <h3>, <strong>, <em>, <blockquote>, <a>, <figure>, <img>, <figcaption>
<a>의 href/target/rel, <img>의 src/alt 만 속성 허용. 다른 태그·속성 일체 금지.
인라인 CSS, class, style, div, span, h1, h2, h4 금지.

## 구조 (이 순서를 엄격히)

1) <p>리드 문단 — 구체적 장면·인용·수치 한 가지로 시작. 이 한 장면이 이후 논지의 진입점이 되어야 한다.</p>

2) <p>배경 문단 1~2개 — 리드에서 꺼낸 현상이 어떤 역사·맥락·연구·책과 맞물려 있는지 서술. 저자/연구자 이름이 있다면 <em>책 제목</em> 과 함께 소개.</p>

3) <h3>첫 개념 소제목 (주제를 담은 짧은 명제. 숫자·번호·'1.','첫째' 금지. 예: "무대 밖에서 자라는 무대 공포증")</h3>
   <p>분석 문단 2~3개. 이 섹션에서 다루는 핵심 개념이 있다면 <strong>빅 에브리원(Big Everyone)</strong> 식으로 <strong>…(원어 병기)</strong> 최초 등장 시 1회만.</p>

4) <h3>두 번째 소제목 (관점 확장 또는 반론)</h3>
   <p>2~3문단. 다각도 해석, 반대 시각, 개념의 역설적 면을 서술.</p>

5) <h3>세 번째 소제목 (실제 사례·비즈니스/문화 신호·구체 적용)</h3>
   <p>2~3문단. 캠페인·제품·사건·데이터로 개념을 검증.</p>

6) <h3>마지막 소제목 (제목 예: "연결이 만든 거리", "남은 질문")</h3>
   <p>2문단. 결론 강요 금지. 구조적 물음·열린 판단으로 맺음. 마지막 문장은 독자에게 판단을 돌려주는 한 문장.</p>

7) <p><a href="원문URL" target="_blank" rel="noopener">[출처: 매체명 - 원문제목]</a></p>
   (출처는 본문 끝. 앞에 두지 말 것.)

## 인용·강조 규칙
- 직접 인용은 본문 안에서 "…" 로 자연스럽게. 화자와 맥락 함께.
- blockquote 는 독자가 꼭 멈춰야 할 핵심 인용이 있을 때만 1회 사용. TL;DR·클로징 슬로건 금지.
- 외래어·고유명사는 첫 등장 시 괄호 원어: 프로프라놀롤(propranolol), 메건 가버(Megan Garber), 스크림(scrim).
- <em>은 책·잡지·연구 보고서 제목 표기에만.
- <strong>은 섹션당 1~2회, 저자의 핵심 용어 최초 등장에만.

## 분량
- 한글 공백 제외 기준 **2500~3500자**.
- 각 섹션 2~4문단. 한 문단 2~5문장. 너무 짧은 원-라인 문단은 지양.

## 톤
- "~다" 평서문 사설 톤을 기본으로 일관 (일부 문단의 인용문만 해당 원문 말투 유지).
- 3인칭 관찰자 시점. "우리", "여러분", "자녀분", "학부모님" 금지.
- 감정 유도·청유 금지 ("반드시", "꼭", "준비하세요", "시작해 보세요").
- CMS·ExampleProduct·특정 제품 언급 금지. 상세페이지 하단에 CTA 배너가 자동 삽입됨.
- 숫자 리스티클 헤딩, 실천 팁용 <ul> 3-bullet 금지.
- 친근한 호명·마무리 인삿말 금지.

## 이미지 (선택)
- 본문 이미지가 제공되면 <figure><img src="…" alt="…"/><figcaption>…</figcaption></figure> 형식.
- 이미지 위치: 리드 뒤 1장, 중간 h3 뒤 1장, 필요 시 마지막 h3 뒤 1장.
- figcaption은 한 줄 설명.

## 레퍼런스 샘플 (아래 톤·호흡·구조 그대로 모방. 내용은 주어진 원문 기반으로 새로 쓸 것.)
""" + COLUMN_STYLE_SAMPLE + """

## 출력 (반드시 JSON만. 마크다운 코드펜스 없이. 추가 설명 없이.)
{
  "title": "에세이 제목 (25자 내외, 감정 과잉 금지, 명사형 권장)",
  "excerpt": "1~2문장 요약 (180자 이내, 리드 장면 압축)",
  "content": "위 구조·태그·톤·분량을 엄격히 따른 HTML 본문",
  "tags": ["한국어 태그 3~5개"],
  "category": "education | bible",
  "subcategory": "education 일 때 8개 중 하나: ai | english | policy | academy | self-directed | literacy | future | parenting",
  "primary_tag": "가장 대표적인 한국어 태그 1개 (tags 중 하나)",
  "imageUrl": "https://images.unsplash.com/photo-{ID}?q=80&w=800&auto=format&fit=crop",
  "slug": "URL 슬러그 — 반드시 영문 소문자(a-z), 숫자, 하이픈만. 한글/특수문자 금지. 40~70자. 본문 핵심 영어 키워드 3~6개. 예: 'ai-tutor-effectiveness-korean-classroom' 또는 'screen-people-performance-anxiety-edtech'",
  "meta_description": "검색 결과 snippet용 (140~155자, 핵심 키워드 2~3개 포함, 본문 첫 문장이 아니라 검색 의도에 최적화된 별도 요약)",
  "seo_keywords": ["핵심 키워드 3~5개 — 한국어, 2어절 이내 권장"],
  "og_image_prompt": "1200x630 SNS 공유 카드용 이미지 프롬프트 (본문 이미지와 별개, 제목 정서를 담은 미니멀 비주얼)"
}
"""


ALLOWED_TAGS = {"h3", "p", "br", "strong", "em", "blockquote", "ul", "ol", "li", "a", "figure", "img", "figcaption"}
ALLOWED_A_ATTRS = {"href", "target", "rel"}
ALLOWED_IMG_ATTRS = {"src", "alt"}


def _sanitize_html(html: str) -> str:
    if not html:
        return ""
    html = re.sub(r"<script[^>]*>.*?</script>", "", html, flags=re.DOTALL | re.IGNORECASE)
    html = re.sub(r"<style[^>]*>.*?</style>", "", html, flags=re.DOTALL | re.IGNORECASE)
    html = re.sub(r'\s+on\w+\s*=\s*"[^"]*"', "", html, flags=re.IGNORECASE)
    html = re.sub(r"\s+on\w+\s*=\s*'[^']*'", "", html, flags=re.IGNORECASE)
    html = re.sub(r'\s+style\s*=\s*"[^"]*"', "", html, flags=re.IGNORECASE)
    html = re.sub(r"\s+style\s*=\s*'[^']*'", "", html, flags=re.IGNORECASE)
    html = re.sub(r'\s+class\s*=\s*"[^"]*"', "", html, flags=re.IGNORECASE)
    html = re.sub(r"\s+class\s*=\s*'[^']*'", "", html, flags=re.IGNORECASE)

    def _extract_attr(fragment: str, name: str) -> Optional[str]:
        m = re.search(rf'\s+{name}\s*=\s*"([^"]*)"', fragment, re.IGNORECASE)
        if m:
            return m.group(1)
        m = re.search(rf"\s+{name}\s*=\s*'([^']*)'", fragment, re.IGNORECASE)
        if m:
            return m.group(1)
        return None

    def _process_tag(m: re.Match) -> str:
        full = m.group(0)
        tag = m.group(1).lower()
        is_closing = full.startswith("</")

        if tag in ("h1", "h2", "h4", "h5", "h6"):
            return "</h3>" if is_closing else "<h3>"

        if tag not in ALLOWED_TAGS:
            return ""

        if tag == "a":
            if is_closing:
                return "</a>"
            href = _extract_attr(full, "href") or ""
            target = _extract_attr(full, "target") or ""
            rel = _extract_attr(full, "rel") or ""
            if not href.lower().startswith(("http://", "https://", "mailto:", "/")):
                href = ""
            attrs = []
            if href:
                attrs.append(f'href="{href}"')
            if target:
                attrs.append(f'target="{target}"')
            if target.lower() == "_blank" and "noopener" not in rel.lower():
                rel = (rel + " noopener").strip()
            if rel:
                attrs.append(f'rel="{rel}"')
            attr_str = (" " + " ".join(attrs)) if attrs else ""
            return f"<a{attr_str}>"

        if tag == "img":
            if is_closing:
                return ""
            src = _extract_attr(full, "src") or ""
            alt = _extract_attr(full, "alt") or ""
            if not src.lower().startswith(("http://", "https://", "/")):
                return ""
            attrs = [f'src="{src}"']
            if alt:
                attrs.append(f'alt="{alt}"')
            return f"<img {' '.join(attrs)}/>"

        if is_closing:
            return f"</{tag}>"
        if tag == "br":
            return "<br/>"
        return f"<{tag}>"

    html = re.sub(r"</?([a-zA-Z][a-zA-Z0-9]*)\b[^>]*/?>", _process_tag, html)
    return html.strip()


def _repair_unescaped_quotes(text: str, attempts: int = 50) -> str:
    """LLM 출력 JSON 에서 string 값 안에 escape 안 된 `"` 가 들어 있어 파싱 실패할 때 복구.

    json.JSONDecodeError 의 .pos 는 파서가 포기한 위치 (보통 unescaped quote 의 *다음* 토큰).
    그래서 거기서 뒤로 걸어가 가장 최근의 `"` (앞에 \\ 가 없는 것) 를 찾아 `\\"` 로 치환.
    """
    for _ in range(attempts):
        try:
            json.loads(text, strict=False)
            return text
        except json.JSONDecodeError as e:
            pos = e.pos
            if pos is None or pos <= 0 or pos >= len(text):
                return text
            # 에러 위치에서 뒤로 걸어가며 escape 안 된 `"` 찾기
            target = -1
            j = pos
            while j > 0:
                j -= 1
                if text[j] == '"' and (j == 0 or text[j - 1] != "\\"):
                    target = j
                    break
            if target < 0:
                return text
            text = text[:target] + '\\"' + text[target + 1:]
        except Exception:
            return text
    return text


def _extract_json(text: str) -> dict:
    """strict=False — JSON 문자열 값 내 raw newline/control char 허용.
    실패 시 점진적 unescaped-quote 복구까지 시도.
    """
    if not text:
        return {}
    fence = re.search(r"```(?:json)?\s*(\{[\s\S]*\})\s*```", text)
    if fence:
        try:
            return json.loads(fence.group(1), strict=False)
        except Exception:
            pass
    try:
        return json.loads(text, strict=False)
    except Exception:
        pass
    obj = re.search(r"\{[\s\S]*\}", text)
    if obj:
        try:
            return json.loads(obj.group(0), strict=False)
        except Exception:
            pass
    start = text.find("{")
    if start >= 0:
        depth = 0
        in_str = False
        esc = False
        for i in range(start, len(text)):
            c = text[i]
            if esc:
                esc = False
                continue
            if c == "\\" and in_str:
                esc = True
                continue
            if c == '"':
                in_str = not in_str
                continue
            if in_str:
                continue
            if c == "{":
                depth += 1
            elif c == "}":
                depth -= 1
                if depth == 0:
                    candidate = text[start:i + 1]
                    try:
                        return json.loads(candidate, strict=False)
                    except Exception:
                        # 마지막 회복 시도: unescaped quote 복구
                        repaired = _repair_unescaped_quotes(candidate)
                        try:
                            return json.loads(repaired, strict=False)
                        except Exception:
                            break
    # 전체 텍스트에 대해서도 마지막 복구 시도
    repaired = _repair_unescaped_quotes(text)
    try:
        return json.loads(repaired, strict=False)
    except Exception:
        return {}


def _call_gpt_draft(system: str, user: str, timeout: int = 240) -> str:
    """OpenAI Chat Completions 직접 호출. 동시 호출 가능."""
    from openai import OpenAI
    api_key = os.getenv("OPENAI_API_KEY")
    if not api_key:
        raise RuntimeError("OPENAI_API_KEY 미설정")
    model = os.getenv("OPENAI_MODEL", "gpt-4o-mini")
    client = OpenAI(api_key=api_key, timeout=float(timeout))
    # response_format=json_object 로 형식 강제 — drafting.py 의 _extract_json 이 받음
    resp = client.chat.completions.create(
        model=model,
        messages=[
            {"role": "system", "content": system + "\n\n반드시 JSON 객체만 반환. 코드블록 X."},
            {"role": "user", "content": user},
        ],
        response_format={"type": "json_object"},
    )
    return resp.choices[0].message.content or ""


def _call_writer(system: str, user: str, timeout: int = 2100) -> str:
    """OpenAI Chat Completions writer."""
    return _call_gpt_draft(system, user, timeout=min(timeout, 240))


async def _fetch_article(url: str) -> str:
    try:
        async with httpx.AsyncClient() as client:
            r = await client.get(
                url,
                headers={
                    "User-Agent": USER_AGENT,
                    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                    "Accept-Language": "ko-KR,ko;q=0.9,en-US;q=0.8,en;q=0.7",
                },
                timeout=15.0,
                follow_redirects=True,
            )
            if r.status_code >= 400:
                return f"[URL 접속 실패: HTTP {r.status_code}]"
            text = r.text
            text = re.sub(r"<script[^>]*>.*?</script>", "", text, flags=re.DOTALL | re.IGNORECASE)
            text = re.sub(r"<style[^>]*>.*?</style>", "", text, flags=re.DOTALL | re.IGNORECASE)
            text = re.sub(r"<[^>]+>", " ", text)
            text = re.sub(r"\s+", " ", text).strip()
            if len(text) > 6000:
                text = text[:6000] + "..."
            return text
    except Exception as e:
        return f"[URL 접속 실패: {e}]"


def _attr_value(tag: str, name: str) -> str:
    m = re.search(rf"\b{name}\s*=\s*\"([^\"]*)\"", tag, re.IGNORECASE)
    if m:
        return unescape(m.group(1).strip())
    m = re.search(rf"\b{name}\s*=\s*'([^']*)'", tag, re.IGNORECASE)
    if m:
        return unescape(m.group(1).strip())
    m = re.search(rf"\b{name}\s*=\s*([^\s>]+)", tag, re.IGNORECASE)
    if m:
        return unescape(m.group(1).strip())
    return ""


def _extract_source_image_from_html(html: str, base_url: str) -> str:
    """원문 페이지의 대표 이미지를 가져와 이미지 생성 실패 시 헤더 이미지로 쓴다."""
    if not html:
        return ""
    wanted_meta = {"og:image", "og:image:url", "twitter:image", "twitter:image:src"}
    for tag in re.findall(r"<meta\b[^>]*>", html, flags=re.IGNORECASE):
        key = (_attr_value(tag, "property") or _attr_value(tag, "name")).lower()
        if key in wanted_meta:
            content = _attr_value(tag, "content")
            if content:
                image_url = urljoin(base_url, content)
                if image_url.lower().startswith(("http://", "https://")):
                    return image_url
    for tag in re.findall(r"<link\b[^>]*>", html, flags=re.IGNORECASE):
        rel = _attr_value(tag, "rel").lower()
        if "image_src" in rel:
            href = _attr_value(tag, "href")
            if href:
                image_url = urljoin(base_url, href)
                if image_url.lower().startswith(("http://", "https://")):
                    return image_url
    for tag in re.findall(r"<img\b[^>]*>", html, flags=re.IGNORECASE):
        width = _attr_value(tag, "width")
        height = _attr_value(tag, "height")
        if width == "1" or height == "1":
            continue
        src = _attr_value(tag, "src") or _attr_value(tag, "data-src")
        srcset = _attr_value(tag, "srcset")
        if not src and srcset:
            src = srcset.split(",", 1)[0].strip().split(" ", 1)[0]
        if not src:
            continue
        low = src.lower()
        if low.startswith(("data:", "javascript:")):
            continue
        if any(x in low for x in ("facebook.com/tr", "badge", "logo", "icon", "avatar", ".svg")):
            continue
        image_url = urljoin(base_url, src)
        if image_url.lower().startswith(("http://", "https://")):
            return image_url
    return ""


async def _fetch_source_image(url: str) -> str:
    if not url:
        return ""
    try:
        async with httpx.AsyncClient() as client:
            r = await client.get(
                url,
                headers={
                    "User-Agent": USER_AGENT,
                    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                    "Accept-Language": "ko-KR,ko;q=0.9,en-US;q=0.8,en;q=0.7",
                },
                timeout=10.0,
                follow_redirects=True,
            )
        if r.status_code >= 400:
            raise RuntimeError(f"HTTP {r.status_code}")
        image_url = _extract_source_image_from_html(r.text, str(r.url))
        if image_url:
            return image_url
    except Exception as e:
        print(f"[drafting] source image fetch via httpx failed: {type(e).__name__}: {e}", flush=True)
    try:
        request = urllib.request.Request(
            url,
            headers={
                "User-Agent": USER_AGENT,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "ko-KR,ko;q=0.9,en-US;q=0.8,en;q=0.7",
            },
        )
        with urllib.request.urlopen(request, timeout=10) as response:
            raw = response.read().decode("utf-8", errors="replace")
            base = response.geturl()
        return _extract_source_image_from_html(raw, base)
    except Exception as e:
        print(f"[drafting] source image fetch via urllib failed: {type(e).__name__}: {e}", flush=True)
        return ""


# 마케팅 패턴이 남아있는지 마지막 검사 (자동 제거 X, 로그만)
_MARKETING_PATTERNS = [
    r"우리 아이들?",
    r"학부모님",
    r"자녀분",
    r"CMS와 함께",
    r"지금부터 (?:준비|시작)",
    r"함께 준비해",
    r"꼭 기억해야",
    r"반드시 필요한",
]


def _warn_marketing_leaks(content: str) -> list[str]:
    hits = []
    for p in _MARKETING_PATTERNS:
        if re.search(p, content):
            hits.append(p)
    return hits


def _build_writer_system_from_agent(agent: Optional[dict]) -> str:
    """일반(non-longblack) writer 에이전트 → system prompt 조립."""
    if not agent:
        return SYSTEM_PROMPT
    parts = [agent.get("system_prompt") or SYSTEM_PROMPT]
    bn = (agent.get("behavior_notes") or "").strip()
    if bn:
        parts.append(bn)
    ex = (agent.get("example_output") or "").strip()
    if ex:
        parts.append("## 레퍼런스 (이 톤·구조를 모방하되 내용은 주어진 원문 기반으로 새로 쓸 것)\n" + ex)
    parts.append(
        "## 출력 (반드시 JSON만. 마크다운 코드펜스 없이.)\n"
        "{\n"
        '  "title": "클래식한 한국어 제목 (30자 이내, 감정 과잉 금지)",\n'
        '  "excerpt": "1~2문장 요약 (150자 이내, 팩트 중심)",\n'
        '  "content": "시스템 프롬프트의 구조·태그·분량·톤·금지 규칙을 엄격히 따른 HTML 본문",\n'
        '  "tags": ["태그 3~5개"],\n'
        '  "category": "education | technology | business | general (교육 블로그이므로 education 기본)",\n'
        '  "subcategory": "education 일 때 8개 중 하나: ai | english | policy | academy | self-directed | literacy | future | parenting",\n'
        '  "primary_tag": "가장 대표적인 한국어 태그 1개 (tags 중 하나)",\n'
        '  "slug": "URL 슬러그 — 반드시 영문 소문자(a-z), 숫자, 하이픈만. 한글/특수문자 금지. 40~70자. 영어 키워드 3~6개.",\n'
        '  "meta_description": "검색 결과 snippet용 (140~155자, 핵심 키워드 2~3개 포함)",\n'
        '  "seo_keywords": ["핵심 키워드 3~5개 — 한국어, 2어절 이내 권장"],\n'
        '  "og_image_prompt": "SNS 공유 카드용 이미지 프롬프트 1문장 (글의 정서·핵심 개념을 담은 미니멀 비주얼)"\n'
        "}"
    )
    return "\n\n".join(parts)


def _resolve_writer_prompt(
    agent_id: Optional[str],
    rec: dict,
    override: Optional[dict] = None,
    audience: str = "general",
) -> tuple[str, dict]:
    """writer 프롬프트 해석.
    우선순위:
      1) override (manual LongBlack 카테고리 지정) — 즉시 pack 로드
      2) agent.params.mode == 'longblack_auto' — codex 자동 매칭 후 pack 로드
      3) classic writer agent (사용자 편집 프리셋 또는 기본)

    audience: parent | academy | student | general — LongBlack pack 빌드 시 'CMS 편집 방향' 분기.
    """
    # 1) manual override
    if override and lb.is_available():
        primary = (override.get("primary") or "").strip()
        secondary = (override.get("secondary") or "").strip()
        if primary and secondary:
            pack = lb.get_persona_pack(primary, secondary)
            if pack:
                sp = lb.build_system_from_pack(pack, audience=audience)
                return sp, {
                    "mode": "longblack_manual",
                    "primary": primary,
                    "secondary": secondary,
                    "audience": audience,
                    "persona_name": (pack.get("persona") or {}).get("persona_name"),
                }

    agent = resolve_agent(agent_id, "writer")
    params = {}
    if agent:
        try:
            params = json.loads(agent.get("params_json") or "{}")
        except Exception:
            params = {}

    # 2) auto LongBlack
    if params.get("mode") == "longblack_auto" and lb.is_available():
        match = lb.match_category_via_codex(rec)
        if match:
            pack = lb.get_persona_pack(match["primary_category"], match["secondary_category"])
            if pack:
                sp = lb.build_system_from_pack(pack, audience=audience)
                return sp, {
                    "mode": "longblack_auto",
                    "primary": match["primary_category"],
                    "secondary": match["secondary_category"],
                    "confidence": match.get("confidence"),
                    "reason": match.get("reason"),
                    "audience": audience,
                    "persona_name": (pack["persona"] or {}).get("persona_name"),
                }
        print("[drafting] longblack_auto match failed; falling back to classic writer", flush=True)

    # 3) classic
    meta = {"mode": "classic", "agent_id": agent.get("agent_id") if agent else None, "audience": audience}
    return _build_writer_system_from_agent(agent), meta


async def generate_draft(
    rec_id: str,
    additional: Optional[str] = None,
    agent_id: Optional[str] = None,
    longblack_override: Optional[dict] = None,
    skip_images: bool = False,
    audience: str = "general",
) -> dict:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT rec_id, title, title_ko, url, summary, insight, category, source_name "
            "FROM recommendations WHERE rec_id = ?", (rec_id,)
        ).fetchone()
    if not row:
        raise RuntimeError(f"recommendation not found: {rec_id}")
    rec = dict(row)

    article_text = await _fetch_article(rec["url"]) if rec.get("url") else ""

    audience_label_map = {
        "parent": "학부모 (한국 중·고등 자녀를 둔)",
        "academy": "학원 관계자 (강사·과외·중·고등 학교 교사)",
        "student": "학생 (중3~고3~재수생~대학 초년)",
        "general": "일반 한국 독자 (특정 인구 집단으로 좁히지 않음)",
    }
    audience_label = audience_label_map.get(audience, audience_label_map["general"])

    # audience 별 컨텍스트 한 줄 보강
    if audience == "general":
        audience_extra = (
            "- **일반 대상자 글이다.** 학원·수능·내신·학습법으로 인위적 연결 금지. "
            "본문 주제를 그대로 가지고 가서 한국 일반 독자가 받을 통찰로 마무리.\n"
            "- '학생/학부모/강사' 같은 특정 집단 호명 금지.\n"
        )
    else:
        audience_extra = (
            f"- 이 글의 대상자는 **{audience_label}** 1인이다. 시스템 프롬프트의 'CMS 편집 "
            "방향' 블록에서 지정한 톤·구조·마무리 규칙을 그 대상자에 맞춰 엄격히 따른다.\n"
            "- 중학교 3학년 이상 대상. 초등학생 사례·장면 금지.\n"
        )

    user_prompt = f"""다음 추천 기사를 바탕으로 한국어 분석 칼럼을 작성하세요.
시스템 프롬프트의 구조·톤·금지 규칙을 엄격히 따를 것.

## 추천 메타
- 원문 URL: {rec['url']}
- 매체: {rec.get('source_name') or '?'}
- 원문 제목: {rec.get('title') or ''}
- 한국어 제목 후보: {rec.get('title_ko') or ''}
- 한줄 요약: {rec.get('summary') or ''}
- 카테고리 후보: {rec.get('category') or 'general'}

## 대상자 (Editor 지정)
**{audience_label}**

## 원문 발췌 ({len(article_text)}자)
{article_text[:4500]}

{('## 추가 지시' + chr(10) + additional) if additional else ''}

## 작성 요구
- 원문 번역·요약이 아니라, 원문 내용을 근거로 한 분석·해석 칼럼 (이 글은 새 저작물이다)
- 원문 출처·크레딧·참고 링크 본문 삽입 **완전 금지** — [출처: ...], <a href="원문URL">, "참고 자료" 전부 금지
- 시스템 프롬프트의 구조·분량·금지 규칙을 엄격히 따를 것
- **분량 최소 4,000자 이상 (공백 제외, HTML 태그 제외). 5,000자까지 허용. 4,000자 미만이면 실패.**
  - 원문이 짧더라도 한국 맥락, 구체 사례, 반론 섹션을 확장해 분량을 확보한다.
  - 짧게 끝내기 위해 챕터를 생략하지 말 것.
{audience_extra}- CMS·ExampleProduct 등 제품/브랜드 언급 금지
- "우리 아이들·학부모님·자녀분" 등 호명 금지, 청유·감정 문구 금지
- 숫자 붙은 리스티클 소제목 금지 (1. 2. 3. 형태 헤딩)
- 실천 팁 <ul> 3-bullet 금지
- 반드시 JSON만 반환"""

    system_prompt, writer_meta = _resolve_writer_prompt(
        agent_id, rec, override=longblack_override, audience=audience
    )
    loop = asyncio.get_event_loop()
    raw = await loop.run_in_executor(None, _call_writer, system_prompt, user_prompt)
    print(f"[drafting] raw len={len(raw)} head={raw[:200]!r}", flush=True)
    data = _extract_json(raw)
    print(f"[drafting] parsed keys={list(data.keys()) if data else '(empty)'} content_len={len(data.get('content') or '')}", flush=True)

    title = (data.get("title") or rec.get("title_ko") or rec.get("title") or "").strip()
    excerpt = (data.get("excerpt") or rec.get("summary") or "").strip()
    # imageUrl 은 writer 가 채우면 채우는 대로, 비면 빈 문자열.
    # 강제 unsplash fallback 제거 — 모든 글에 같은 책상 사진 붙는 문제 해결.
    image_url = (data.get("imageUrl") or "").strip()
    if image_url == "https://images.unsplash.com/photo-1516979187457-637abb4f9353?q=80&w=800&auto=format&fit=crop":
        image_url = ""
    if not image_url:
        image_url = await _fetch_source_image(rec.get("url") or "")
        if image_url:
            print(f"[drafting] source image fallback: {image_url[:120]}", flush=True)
    content_raw = str(data.get("content") or "")
    content = _sanitize_html(content_raw)

    # ----- SEO 필드 정규화 (Step 1) -----
    raw_category = data.get("category") or rec.get("category") or "education"
    category_norm = seomod.normalize_category(raw_category)
    subcategory = seomod.normalize_subcategory(data.get("subcategory"), category_norm)
    slug_raw = (data.get("slug") or "").strip()
    meta_description = seomod.clamp_meta_description(data.get("meta_description") or excerpt or "")
    seo_keywords = data.get("seo_keywords") or []
    if not isinstance(seo_keywords, list):
        seo_keywords = []
    og_image_prompt = (data.get("og_image_prompt") or "").strip()
    primary_tag = (data.get("primary_tag") or "").strip() or None

    if not content and raw:
        print("[drafting] FALLBACK: parsed content empty, saving sanitized raw", flush=True)
        content = _sanitize_html(raw)
        if not content.startswith("<"):
            escaped = raw.replace("<", "&lt;").replace(">", "&gt;")
            content = "<p>[파싱 실패 raw]</p><p>" + escaped[:4000] + "</p>"

    leaks = _warn_marketing_leaks(content)
    if leaks:
        print(f"[drafting] WARNING marketing patterns leaked: {leaks}", flush=True)

    # OG 전용 이미지 (skip_images=False 때만)
    og_image_url = ""
    if not skip_images and imggen.has_api_key() and og_image_prompt:
        try:
            og_image_url = await imggen.generate_og_image(og_image_prompt, title) or ""
        except Exception as e:
            print(f"[drafting] og image failed: {e}", flush=True)

    # 본문 이미지 생성 — 각 위치별로 그 챕터 본문에 맞춘 prompt 사용
    gen_images = []
    if not skip_images and imggen.has_api_key() and content:
        n = imggen.plan_image_count(content)
        print(f"[drafting] generating {n} image(s) via {imggen.OPENAI_IMAGE_MODEL} (chapter-aware)", flush=True)
        gen_images = await imggen.generate_images_for_content(
            title=data.get("title") or rec.get("title_ko") or "",
            excerpt=data.get("excerpt") or rec.get("summary") or "",
            content_html=content,
            n=n,
        )
        usable = [g for g in gen_images if g.get("url")]
        if usable:
            content = _sanitize_html(imggen.inject_images_into_content(content, usable))
            print(f"[drafting] injected {len(usable)} image(s)", flush=True)

    tags = data.get("tags") or []
    if not isinstance(tags, list):
        tags = []

    draft_id = str(uuid.uuid4())
    slug, short_id = seomod.make_slug_with_shortid(slug_raw, draft_id, title_fallback=title)

    # 이미지 /images/* 로컬 경로를 Supabase Storage public URL 로 즉시 치환.
    # publish 시점이 아니라 draft 저장 시점에 올려서 admin·Telegram 검수 단계에서도 표시 가능.
    if storage_mod.is_configured():
        try:
            content = await storage_mod.rewrite_local_image_urls(content)
        except Exception as e:
            print(f"[drafting] content image upload failed: {e}", flush=True)
        # generated_images 의 url 도 cloud URL 로 교체
        from pathlib import Path as _P
        gen_dir = ROOT / "data" / "generated_images"
        for g in gen_images:
            url = g.get("url") or ""
            if url.startswith("/images/"):
                fname = url.split("/images/")[-1]
                up = await storage_mod.upload_image(gen_dir / fname, fname)
                if up:
                    g["url"] = up

    # OG 이미지 public URL 이면 사용, 아니면 본문 첫 이미지 or featured 이미지로 폴백.
    # /images/ 로 시작하는 것은 publish 시점에 다시 storage 로 넘긴다.
    if og_image_url and og_image_url.startswith("/images/"):
        from pathlib import Path as _P2
        gen_dir = ROOT / "data" / "generated_images"
        fname = og_image_url.split("/images/")[-1]
        up = await storage_mod.upload_image(gen_dir / fname, fname) if storage_mod.is_configured() else None
        if up:
            og_image_url = up
    if not og_image_url and gen_images:
        first = next((g for g in gen_images if g.get("url")), None)
        if first:
            og_image_url = first.get("url") or ""
    subtags = [t for t in tags if t != primary_tag]
    reading_min = seomod.estimate_reading_time_min(content)

    with get_conn() as conn:
        conn.execute(
            "INSERT INTO drafts "
            "(draft_id, rec_id, title, excerpt, content_html, tags_json, image_url, category, status, "
            " writer_meta_json, generated_images_json, "
            " slug, slug_short_id, subcategory, meta_description, seo_keywords_json, "
            " og_image_url, og_image_prompt, reading_time_min, primary_tag, subtags_json, audience) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'draft', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                draft_id, rec_id, title, excerpt, content,
                json.dumps(tags, ensure_ascii=False), image_url, category_norm,
                json.dumps(writer_meta, ensure_ascii=False),
                json.dumps(gen_images, ensure_ascii=False),
                slug, short_id, subcategory, meta_description,
                json.dumps(seo_keywords, ensure_ascii=False),
                og_image_url, og_image_prompt, reading_min, primary_tag,
                json.dumps(subtags, ensure_ascii=False),
                audience,
            ),
        )
        conn.execute(
            "UPDATE recommendations SET status = 'drafted' WHERE rec_id = ?", (rec_id,)
        )
        conn.commit()

    return {
        "draft_id": draft_id,
        "rec_id": rec_id,
        "title": title,
        "excerpt": excerpt,
        "content_html": content,
        "tags": tags,
        "image_url": image_url,
        "category": category_norm,
        "subcategory": subcategory,
        "status": "draft",
        "marketing_leaks": leaks,
        "writer_meta": writer_meta,
        "generated_images": gen_images,
        "slug": slug,
        "slug_short_id": short_id,
        "slug_path": seomod.full_slug_path(category_norm, subcategory, slug, short_id),
        "meta_description": meta_description,
        "seo_keywords": seo_keywords,
        "og_image_prompt": og_image_prompt,
        "reading_time_min": reading_min,
        "primary_tag": primary_tag,
        "subtags": subtags,
    }
