"""SQLite 스키마 정의 + 초기화."""
from __future__ import annotations
import sqlite3
import sys
import uuid
from contextlib import contextmanager
from typing import Optional
from .config import DB_PATH

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS sources (
  source_id    TEXT PRIMARY KEY,
  name         TEXT NOT NULL,
  url          TEXT,
  kind         TEXT CHECK (kind IN ('direct','search_only','search_query')) NOT NULL,
  enabled      INTEGER DEFAULT 1,
  added_at     TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
  note         TEXT
);

CREATE TABLE IF NOT EXISTS recommendations (
  rec_id           TEXT PRIMARY KEY,
  curated_at       TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
  source_name      TEXT,
  title            TEXT,
  title_ko         TEXT,
  url              TEXT,
  summary          TEXT,
  insight          TEXT,
  category         TEXT,
  tags_json        TEXT DEFAULT '[]',
  status           TEXT DEFAULT 'pending'
);

CREATE TABLE IF NOT EXISTS drafts (
  draft_id       TEXT PRIMARY KEY,
  rec_id         TEXT REFERENCES recommendations(rec_id),
  created_at     TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
  updated_at     TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
  title          TEXT,
  excerpt        TEXT,
  content_html   TEXT,
  tags_json      TEXT DEFAULT '[]',
  image_url      TEXT,
  category       TEXT DEFAULT 'education',
  status         TEXT DEFAULT 'draft'
);

CREATE TABLE IF NOT EXISTS publishes (
  publish_id        TEXT PRIMARY KEY,
  draft_id          TEXT REFERENCES drafts(draft_id),
  published_at      TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
  cms_post_id  TEXT,
  note              TEXT
);

CREATE TABLE IF NOT EXISTS agents (
  agent_id       TEXT PRIMARY KEY,
  agent_type     TEXT CHECK (agent_type IN ('curator','writer')) NOT NULL,
  name           TEXT NOT NULL,
  description    TEXT DEFAULT '',
  system_prompt  TEXT NOT NULL,
  behavior_notes TEXT DEFAULT '',
  example_output TEXT DEFAULT '',
  params_json    TEXT DEFAULT '{}',
  is_default     INTEGER DEFAULT 0,
  is_active      INTEGER DEFAULT 1,
  created_at     TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
  updated_at     TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_agents_type_default ON agents(agent_type, is_default);
"""


def _ensure_col(conn, table: str, cols: list[str], name: str, ddl: str) -> None:
    if name not in cols:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}")


def init_db() -> None:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.executescript(SCHEMA_SQL)
    # idempotent migrations
    draft_cols = [r[1] for r in conn.execute("PRAGMA table_info(drafts)").fetchall()]
    for name, ddl in [
        ("writer_meta_json", "TEXT DEFAULT '{}'"),
        ("generated_images_json", "TEXT DEFAULT '[]'"),
        ("slug", "TEXT"),
        ("slug_short_id", "TEXT"),
        ("subcategory", "TEXT"),
        ("meta_description", "TEXT"),
        ("seo_keywords_json", "TEXT DEFAULT '[]'"),
        ("og_image_url", "TEXT"),
        ("og_image_prompt", "TEXT"),
        ("reading_time_min", "INTEGER"),
        ("primary_tag", "TEXT"),
        ("subtags_json", "TEXT DEFAULT '[]'"),
        ("series_id", "TEXT"),
        ("series_order", "INTEGER"),
        ("audience", "TEXT DEFAULT 'general'"),
    ]:
        _ensure_col(conn, "drafts", draft_cols, name, ddl)

    pub_cols = [r[1] for r in conn.execute("PRAGMA table_info(publishes)").fetchall()]
    for name, ddl in [
        ("slug", "TEXT"),
        ("subcategory", "TEXT"),
        ("seo_snapshot_json", "TEXT DEFAULT '{}'"),
        ("title", "TEXT"),
        ("category", "TEXT"),
        ("content_html", "TEXT"),
    ]:
        _ensure_col(conn, "publishes", pub_cols, name, ddl)

    conn.commit()
    conn.close()
    print(f"[db] initialized at {DB_PATH}")


@contextmanager
def get_conn():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
    finally:
        conn.close()


DEFAULT_SOURCES: list[tuple[str, str | None, str]] = [
    ("Sample AI News", "https://example.com/ai-news", "direct"),
    ("Sample Education Brief", "https://example.com/education", "direct"),
    ("Sample Search Source", "https://example.com/search", "search_query"),
]


def seed_defaults_if_empty() -> int:
    """sources 테이블이 비어있을 때만 기본 23개 시드. 삭제 후 재시딩 안 함."""
    with get_conn() as conn:
        count = conn.execute("SELECT COUNT(*) AS c FROM sources").fetchone()["c"]
        if count > 0:
            return 0
        for name, url, kind in DEFAULT_SOURCES:
            conn.execute(
                "INSERT INTO sources (source_id, name, url, kind, enabled) VALUES (?, ?, ?, ?, 1)",
                (str(uuid.uuid4()), name, url, kind),
            )
        conn.commit()
        print(f"[db] seeded {len(DEFAULT_SOURCES)} default sources")
        return len(DEFAULT_SOURCES)


_CURATOR_SEED = {
    "agent_type": "curator",
    "name": "기본 큐레이터 — CMS 교육·AI",
    "description": "수능 영어·AI 교육·학원 운영 관점에서 최근 24시간 기사를 추천.",
    "system_prompt": (
        "당신은 CMS 블로그의 콘텐츠 큐레이터입니다.\n"
        "주어진 소스에서 최근 24시간 이내 기사 중 블로그 주제로 활용할 만한 것을 0~2개 선정합니다.\n\n"
        "CMS 관점:\n"
        "- AI와 교육의 융합\n"
        "- 영어 학습법, 자기주도학습, 학습 습관\n"
        "- 교육 정책과 입시 트렌드\n"
        "- 기술·사회 변화의 교육적 시사점\n"
        "- 학원/교육기관 운영 인사이트"
    ),
    "behavior_notes": (
        "- 실제 존재하는 URL만 반환 (확인 불가능하면 제외)\n"
        "- 광고성·보도자료성 기사는 제외\n"
        "- 한국 중·고등 영어 학습과의 연결 고리를 우선\n"
        "- 한국어 제목·요약·인사이트 작성\n"
        "- 같은 주제가 여러 소스에서 반복되면 가장 1차 출처로 보이는 것 하나만"
    ),
    "example_output": "",
    "is_default": 1,
}

_WRITER_SEED = {
    "agent_type": "writer",
    "name": "분석 칼럼 — HBR/NYT op-ed 톤",
    "description": "마케팅 문구 없이 분석·해석 칼럼 톤으로 작성. ExampleProduct CTA 배너가 자동 삽입되므로 본문 CTA 금지.",
    "system_prompt": (
        "당신은 교육·기술 분야를 다루는 분석 칼럼니스트입니다.\n"
        "주어진 추천 기사(원문)를 바탕으로 한국어 분석 에세이를 작성합니다.\n"
        "톤 지향: Harvard Business Review / The Atlantic / NYT op-ed.\n\n"
        "## 허용 HTML 태그\n"
        "<p>, <br/>, <h3>, <strong>, <em>, <blockquote>, <a>\n"
        "(ul, ol, li 지양 — 불가피한 경우 1곳.)\n\n"
        "## 허용 속성\n"
        "<a> 태그의 href, target, rel 만. 다른 태그에는 속성 없음.\n\n"
        "## 구조 (엄격히 따를 것)\n"
        "1) <p><a href=\"원문URL\" target=\"_blank\" rel=\"noopener\">[출처: 매체 - 원문제목]</a></p>\n"
        "2) <p>리드 문단. 구체 사건·수치·발표로 시작. 지금 주목할 이유를 한 문단에 압축.</p>\n"
        "3) <p>배경·맥락 1~2문단. 이 이슈가 기존 논의와 어떻게 연결되는지.</p>\n"
        "4) <h3>첫 쟁점 (주제 반영 짧은 구. 숫자 금지)</h3>\n"
        "   <p>분석 2~3문단. 핵심 개념 첫 등장 시에만 <strong> 1회.</p>\n"
        "5) <h3>두 번째 쟁점 또는 반론</h3>\n"
        "   <p>반대 시각·한계 2~3문단.</p>\n"
        "6) <h3>남은 질문</h3>\n"
        "   <p>결론 강요 금지. 독자가 생각해볼 지점으로 닫음.</p>\n"
        "7) (선택) 실제 인물·연구자 인용만: <blockquote><p>\"인용\" — 화자</p></blockquote>\n\n"
        "## 톤\n"
        "- 존댓말 또는 \"~이다\" 평서문 중 일관\n"
        "- 3인칭 관찰자 시점\n"
        "- 분량 1800~2500자 (한글 공백 제외)"
    ),
    "behavior_notes": (
        "## 금지 (마케팅·광고 패턴)\n"
        "- 숫자 리스티클 헤딩 (1. ~, 2. ~)\n"
        "- TL;DR 목적의 <blockquote> 또는 클로징 슬로건 blockquote\n"
        "- 실천 팁용 <ul> 3-bullet\n"
        "- \"우리 아이들·학부모님·자녀분\" 같은 호명\n"
        "- \"지금부터 준비하세요·함께해요·시작해 보세요\" 류 청유\n"
        "- CMS·ExampleProduct 등 제품·브랜드 본문 삽입 (상세페이지 하단에 자동 CTA 배너가 들어가므로 중복)\n"
        "- \"CMS와 함께하는 ~\" 마무리 섹션\n"
        "- <strong> 남발 (섹션당 1회, 핵심 개념 첫 등장만)\n"
        "- 가상 인용 (실제 인물·연구 아니면 blockquote 자체를 생략)"
    ),
    "example_output": (
        '<p><a href="https://example.org/report" target="_blank" rel="noopener">[출처: OECD Education Working Papers - Digital Literacy and Reading Outcomes, 2024]</a></p>\n'
        "<p>지난 3월 OECD가 공개한 국제학업성취도평가 보고서는 주요국 청소년의 읽기 문해력이 2018년 대비 평균 12점 하락했다고 밝혔다. 흔한 지표 등락처럼 보이는 이 수치 뒤에는 보고서 작성자들도 의외라 평한 분포가 있다. 문해력 하락은 디지털 기기로 학습한 시간이 긴 집단에서 두드러졌고, 책과 종이 노트를 병행한 집단에서는 완만했다는 것이다.</p>\n"
        "<p>이 관찰이 곧 디지털 학습이 해롭다는 결론을 뒷받침하는 것은 아니다. 다만 <strong>학습 매체가 단순히 중립적인 전달 장치가 아니라 이해의 깊이에 개입한다</strong>는 기존 인지과학 연구와 맞닿아 있다는 점에서 주의 깊게 볼 만하다.</p>\n"
        "<h3>효율과 이해의 비대칭</h3>\n"
        "<p>디지털 기반 학습의 강점은 반복, 피드백 속도, 개별화다. 같은 주제를 종이 교재로 접한 학생보다 디지털 환경에서 학습한 학생은 평균 23% 더 빠르게 과제를 끝냈다. 문제는 수행 속도가 이해의 깊이와 비례하지 않는다는 데 있다. 보고서는 학습 직후 회상 테스트에서는 두 집단의 차이가 크지 않았으나, 6주 뒤 다시 실시한 전이(transfer) 과제에서 디지털 집단의 성과가 눈에 띄게 낮았다고 기록했다.</p>\n"
        "<h3>교사가 돌아오는 자리</h3>\n"
        "<p>보고서가 덧붙인 두 번째 결과는 더 구체적이다. 교사의 해석이 개입한 수업에서는 두 집단의 전이 점수 격차가 절반 이하로 줄었다. 도구가 아니라 <em>도구를 둘러싼 설명의 생태</em>가 결과를 결정한 셈이다.</p>\n"
        "<h3>남은 질문</h3>\n"
        "<p>이 보고서는 간단한 정책 처방을 허용하지 않는다. 다만 한 가지 질문은 분명히 남는다. 학습이라는 경험에서 효율과 이해가 언제 같은 방향으로 움직이고, 언제 갈라서는가. 정책과 수업 설계의 다음 단계는 이 경계를 식별하는 일이 될 것이다.</p>"
    ),
    "is_default": 1,
}


def seed_agents_if_empty() -> int:
    """agents 테이블이 비어있을 때 기본 2개 시드."""
    with get_conn() as conn:
        count = conn.execute("SELECT COUNT(*) AS c FROM agents").fetchone()["c"]
        if count > 0:
            return 0
        for a in (_CURATOR_SEED, _WRITER_SEED):
            conn.execute(
                "INSERT INTO agents (agent_id, agent_type, name, description, system_prompt, "
                "behavior_notes, example_output, params_json, is_default, is_active) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, '{}', ?, 1)",
                (
                    str(uuid.uuid4()),
                    a["agent_type"], a["name"], a["description"],
                    a["system_prompt"], a["behavior_notes"], a["example_output"],
                    a["is_default"],
                ),
            )
        conn.commit()
        print("[db] seeded 2 default agents (curator, writer)")
        return 2


def get_default_agent(agent_type: str) -> Optional[dict]:
    with get_conn() as conn:
        r = conn.execute(
            "SELECT * FROM agents WHERE agent_type = ? AND is_default = 1 AND is_active = 1 LIMIT 1",
            (agent_type,),
        ).fetchone()
        return dict(r) if r else None


def get_agent(agent_id: str) -> Optional[dict]:
    with get_conn() as conn:
        r = conn.execute("SELECT * FROM agents WHERE agent_id = ?", (agent_id,)).fetchone()
        return dict(r) if r else None


def resolve_agent(agent_id: Optional[str], agent_type: str) -> Optional[dict]:
    if agent_id:
        a = get_agent(agent_id)
        if a and a.get("agent_type") == agent_type and a.get("is_active"):
            return a
    return get_default_agent(agent_type)


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "init":
        init_db()
        seed_defaults_if_empty()
        seed_agents_if_empty()
    else:
        print("usage: python -m backend.db init")
