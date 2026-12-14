from pathlib import Path
from typing import List, Union
import json
from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

_BACKEND_DIR = Path(__file__).resolve().parent.parent
_ENV_FILE_PATH = _BACKEND_DIR / ".env"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=str(_ENV_FILE_PATH),
        env_file_encoding="utf-8",
        extra="ignore"
    )

    PROJECT_NAME: str = "VeriFA AI"
    VERSION: str = "1.0.0"
    API_V1_STR: str = "/api/v1"

    SECRET_KEY: str = "verifa_default_secret_key_change_in_production"
    ENCRYPTION_KEY: str = "k3s-P_x5R7z0v9-WvY9Qd_4K1A1B_XYZabcdef01234="
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 60 * 24  # 24 hours

    DATABASE_URL: str = "sqlite+aiosqlite:///./verifa.db"

    # Hugging Face evaluation models
    HHEM_MODEL_NAME: str = "vectara/hallucination_evaluation_model"
    DEVICE: str = "auto"  # "auto", "cuda", or "cpu"

    # Gemini API Configuration (for live Batch Evaluation)
    GEMINI_API_KEY: str = ""
    GEMINI_MODEL: str = "gemini-2.5-flash"

    # CORS & Network
    CORS_ORIGINS: Union[List[str], str] = [
        "http://localhost:5173",
        "http://127.0.0.1:5173",
        "http://localhost:5174",
        "http://127.0.0.1:5174",
        "http://localhost:3000",
        "http://127.0.0.1:3000",
        "http://localhost:4173",
        "http://127.0.0.1:4173",
    ]
    REQUEST_TIMEOUT_SECONDS: int = 30
    MAX_RESPONSE_SIZE_BYTES: int = 5 * 1024 * 1024  # 5MB
    ALLOW_LOCAL_URLS: bool = False

    @field_validator("DATABASE_URL", mode="before")
    @classmethod
    def assemble_db_url(cls, v: str) -> str:
        if v and "sqlite+aiosqlite:///." in v:
            from pathlib import Path
            base_dir = Path(__file__).resolve().parent.parent
            db_name = v.split("///.")[-1].lstrip("/\\")
            abs_db_path = (base_dir / db_name).resolve().as_posix()
            return f"sqlite+aiosqlite:///{abs_db_path}"
        return v

    @field_validator("CORS_ORIGINS", mode="before")
    @classmethod
    def assemble_cors_origins(cls, v: Union[str, List[str]]) -> List[str]:
        default_dev_origins = [
            "http://localhost:5173",
            "http://127.0.0.1:5173",
            "http://localhost:5174",
            "http://127.0.0.1:5174",
            "http://localhost:3000",
            "http://127.0.0.1:3000",
            "http://localhost:4173",
            "http://127.0.0.1:4173",
        ]
        parsed: List[str] = []
        if isinstance(v, str):
            raw = v.strip()
            if raw.startswith("["):
                try:
                    parsed = json.loads(raw)
                except Exception:
                    parsed = [i.strip().strip("'\"") for i in raw.strip("[]").split(",") if i.strip()]
            elif raw:
                parsed = [i.strip().strip("'\"") for i in raw.split(",") if i.strip()]
        elif isinstance(v, list):
            parsed = [str(i).strip() for i in v if str(i).strip()]

        # Never allow unrestricted '*' wildcard when allow_credentials=True; strip trailing slashes
        normalized = [
            origin.rstrip("/")
            for origin in parsed
            if origin and origin.strip() != "*"
        ]
        return list(dict.fromkeys(default_dev_origins + normalized))


settings = Settings()
_INITIAL_GEMINI_API_KEY: str = (settings.GEMINI_API_KEY or "").strip()
_INITIAL_GEMINI_MODEL: str = (settings.GEMINI_MODEL or "gemini-2.5-flash").strip()


def get_fresh_gemini_api_key() -> str:
    """Reads GEMINI_API_KEY dynamically from process env or .env file without stale caching."""
    if (settings.GEMINI_API_KEY or "").strip() != _INITIAL_GEMINI_API_KEY:
        return (settings.GEMINI_API_KEY or "").strip()
    return (Settings().GEMINI_API_KEY or "").strip()


def get_fresh_gemini_model() -> str:
    """Reads GEMINI_MODEL dynamically from process env or .env file."""
    if (settings.GEMINI_MODEL or "").strip() != _INITIAL_GEMINI_MODEL:
        return (settings.GEMINI_MODEL or "").strip() or "gemini-2.5-flash"
    return (Settings().GEMINI_MODEL or "").strip() or "gemini-2.5-flash"
