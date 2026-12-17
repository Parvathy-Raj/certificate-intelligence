"""All settings come from environment variables (.env), with safe defaults."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")


def _env(name: str, default: str) -> str:
    return os.getenv(name, default).strip()


def _float(name: str, default: float) -> float:
    return float(_env(name, str(default)))


def _int(name: str, default: int) -> int:
    return int(_env(name, str(default)))


def _list(name: str, default: str) -> list[str]:
    return [x.strip() for x in _env(name, default).split(",") if x.strip()]


@dataclass(frozen=True)
class ModelConfig:
    """One OpenRouter model plus the prices used to estimate cost (USD per 1M tokens)."""

    name: str
    price_in_per_m: float
    price_out_per_m: float
    # Allowed provider quantizations. Empty list = no filter (needed for closed models
    # such as Claude, whose providers do not report a quantization).
    quantizations: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class Settings:
    # --- AI ---
    ai_mode: str  # "openrouter" (real calls) or "mock" (no API key; for local testing only)
    openrouter_api_key: str
    openrouter_base_url: str
    primary: ModelConfig
    fallback: ModelConfig | None
    low_confidence: float  # below this, the result is re-checked with the fallback model
    ai_timeout_s: float
    max_output_tokens: int
    max_concurrent_ai: int

    # --- Files ---
    max_upload_mb: int
    max_image_side: int  # longest edge sent to the AI, in pixels
    jpeg_quality: int
    min_pdf_text_chars: int  # a PDF with at least this much text is treated as "digital"

    # --- Business rules ---
    expiring_days: int

    # --- Paths ---
    db_path: Path
    storage_dir: Path

    @property
    def uploads_dir(self) -> Path:
        return self.storage_dir / "uploads"

    @property
    def rendered_dir(self) -> Path:
        return self.storage_dir / "rendered"


def load_settings() -> Settings:
    fallback_name = _env("FALLBACK_MODEL", "anthropic/claude-haiku-5.5")
    return Settings(
        ai_mode=_env("AI_MODE", "openrouter").lower(),
        openrouter_api_key=_env("OPENROUTER_API_KEY", ""),
        openrouter_base_url=_env("OPENROUTER_BASE_URL", "https://openrouter.ai/api/v1"),
        primary=ModelConfig(
            name=_env("PRIMARY_MODEL", "qwen/qwen4-35b-a3b"),
            price_in_per_m=_float("PRIMARY_PRICE_IN", 0.06),
            price_out_per_m=_float("PRIMARY_PRICE_OUT", 0.36),
            quantizations=_list("PRIMARY_QUANTIZATIONS", "fp8,bf16,fp16"),
        ),
        fallback=(
            ModelConfig(
                name=fallback_name,
                price_in_per_m=_float("FALLBACK_PRICE_IN", 0.10),
                price_out_per_m=_float("FALLBACK_PRICE_OUT", 0.50),
                quantizations=_list("FALLBACK_QUANTIZATIONS", ""),
            )
            if fallback_name
            else None
        ),
        low_confidence=_float("LOW_CONFIDENCE", 0.6),
        ai_timeout_s=_float("AI_TIMEOUT_S", 60),
        max_output_tokens=_int("MAX_OUTPUT_TOKENS", 400),
        max_concurrent_ai=_int("MAX_CONCURRENT_AI", 3),
        max_upload_mb=_int("MAX_UPLOAD_MB", 15),
        max_image_side=_int("MAX_IMAGE_SIDE", 1500),
        jpeg_quality=_int("JPEG_QUALITY", 80),
        min_pdf_text_chars=_int("MIN_PDF_TEXT_CHARS", 50),
        expiring_days=_int("EXPIRING_DAYS", 90),
        db_path=Path(_env("DB_PATH", str(BASE_DIR / "data" / "app.db"))),
        storage_dir=Path(_env("STORAGE_DIR", str(BASE_DIR / "storage"))),
    )


settings = load_settings()
