"""Application configuration loaded from environment variables and .env file."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

_BASE_DIR = Path(__file__).resolve().parent.parent
_ENV_PATH = _BASE_DIR / ".env"
_DOTENV_LOADED: dict[str, str] = {}


def _refresh_dotenv() -> None:
    """Load or refresh keys from .env without overriding explicit process/test env vars."""
    if not _ENV_PATH.exists():
        return
    for raw_line in _ENV_PATH.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if not key:
            continue
        # Only update os.environ if the key wasn't set externally (e.g. pytest monkeypatch or shell export).
        if key not in os.environ or os.environ.get(key) == _DOTENV_LOADED.get(key):
            os.environ[key] = value
            _DOTENV_LOADED[key] = value


_refresh_dotenv()


@dataclass(frozen=True)
class Settings:
    """Runtime settings for database, LLM/embedding providers, and RAG retrieval."""

    database_path: str
    llm_provider: str
    llm_api_key: str
    llm_model: str
    embedding_model: str
    llm_base_url: str
    rag_top_k: int
    rag_min_score: float

    @property
    def has_external_llm(self) -> bool:
        provider = self.llm_provider.lower()
        if provider in ("openai", "gemini"):
            return bool(self.llm_api_key)
        if provider == "ollama":
            return True
        return False


def get_settings() -> Settings:
    """Return current settings from environment (refreshing .env edits automatically)."""
    _refresh_dotenv()
    return Settings(
        database_path=os.getenv("DATABASE_PATH", str(_BASE_DIR / "hr_portal.db")),
        llm_provider=os.getenv("LLM_PROVIDER", "none").strip().lower(),
        llm_api_key=os.getenv("LLM_API_KEY", "").strip(),
        llm_model=os.getenv("LLM_MODEL", "").strip(),
        embedding_model=os.getenv("EMBEDDING_MODEL", "").strip(),
        llm_base_url=os.getenv("LLM_BASE_URL", "").strip(),
        rag_top_k=int(os.getenv("RAG_TOP_K", "4")),
        rag_min_score=float(os.getenv("RAG_MIN_SCORE", "0.18")),
    )
