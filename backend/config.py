"""환경 변수 로딩 및 전역 설정."""
from __future__ import annotations
import os
from pathlib import Path
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env", override=True)

def _clean(v: str) -> str:
    return (v or "").strip().strip('"').strip("'")


OPENAI_API_KEY = _clean(os.getenv("OPENAI_API_KEY", ""))
OPENAI_MODEL = _clean(os.getenv("OPENAI_MODEL", "")) or "gpt-4o-mini"


def _resolve(env_key: str, default: str) -> Path:
    val = os.getenv(env_key, default)
    p = Path(val)
    return p if p.is_absolute() else ROOT / val.lstrip("./")


DB_PATH = _resolve("DB_PATH", "data/blogcuration.db")

HOST = os.getenv("HOST", "0.0.0.0")
PORT = int(os.getenv("PORT", "8001"))

# 발행 대상 CMS — Edge Function + KV + Storage
CMS_SUPABASE_URL = _clean(os.getenv("CMS_SUPABASE_URL") or os.getenv("CMS_SUPABASE_URL", "")).rstrip("/")
CMS_SUPABASE_ANON_KEY = _clean(os.getenv("CMS_SUPABASE_ANON_KEY") or os.getenv("CMS_SUPABASE_ANON_KEY", ""))
CMS_DEFAULT_AUTHOR = _clean(os.getenv("CMS_DEFAULT_AUTHOR") or os.getenv("CMS_DEFAULT_AUTHOR", "")) or "CMS Editorial Team"

# Admin 임포트 소스 — Postgres blog_recommendations
CMS_DB_URL = _clean(os.getenv("CMS_DB_URL") or os.getenv("CMS_DB_URL", "")).rstrip("/")
CMS_DB_KEY = _clean(os.getenv("CMS_DB_KEY") or os.getenv("CMS_DB_KEY", ""))

FRONTEND_DIR = ROOT / "frontend"
