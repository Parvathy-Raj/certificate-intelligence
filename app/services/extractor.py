"""AI extraction through OpenRouter.

Cost strategy (one call per certificate in the normal case):
  1. Cheap primary model (default qwen/qwen4-35b-a3b), reasoning off, strict JSON schema.
  2. Reply fails validation -> one retry on the primary, telling it what was wrong.
  3. Still invalid, API error, or low confidence -> one call to the stronger fallback
     model (default anthropic/claude-haiku-5.5).
  4. Still nothing valid -> the upload is marked failed. Nothing here ever raises past
     ExtractionFailed, so a bad AI reply can't crash the app.
"""
from __future__ import annotations

import base64
import hashlib
import io
import json
import logging
import random
import re
from dataclasses import asdict, dataclass, field
from datetime import date, timedelta

import openai
from pydantic import ValidationError

from ..config import ModelConfig, settings
from ..models import EXTRACTION_JSON_SCHEMA, CertificateExtraction
from .file_prep import PreparedInput

log = logging.getLogger("extractor")

# Preferred names keep the "type" filter tidy. The model may use another short name if none fits.
PREFERRED_TYPES = [
    "Basic Safety Training", "Advanced Fire Fighting", "Certificate of Competency",
    "Medical Fitness", "GMDSS Operator", "Crowd Management", "Security Awareness",
    "Elementary First Aid", "Medical First Aid", "Proficiency in Survival Craft",
    "Ship Security Officer", "Tanker Familiarization", "Safety Equipment",
    "Safety Construction", "Safety Radio", "Oil Pollution Prevention (IOPP)",
    "Load Line", "Safety Management (SMC)", "Ship Security (ISSC)", "Tonnage", "Registry",
]

SYSTEM_PROMPT = "You read maritime crew and ship certificates and reply with JSON only."

INSTRUCTIONS = f"""Extract the certificate data.
- is_certificate: false if this is not a certificate, licence or training card (then all other fields null).
- certificate_type: short common name; use one of these if it fits: {", ".join(PREFERRED_TYPES)}.
- subject_type: "Person" (crew/seafarer) or "Ship" (vessel).
- holder_name if Person, ship_name if Ship; the other null.
- certificate_number: exactly as printed.
- issuing_authority: organisation that issued it.
- issue_date, expiry_date: YYYY-MM-DD. expiry_date = the certificate's own expiry/valid-until date, null if none. Ignore birth, course, survey and due dates.
- confidence: 0-1 for the whole result.
- notes: anything unclear, else null."""


@dataclass
class Attempt:
    model: str
    ok: bool
    error: str | None = None
    error_kind: str | None = None        # api | validation
    raw: str | None = None               # model's reply, unchanged
    prompt_tokens: int = 0
    completion_tokens: int = 0
    reasoning_tokens: int = 0
    cost_usd: float = 0.0
    cost_source: str = "estimate"        # openrouter (actual) | estimate | mock


@dataclass
class ExtractionOutcome:
    data: CertificateExtraction
    model_used: str
    escalated: bool
    attempts: list[Attempt] = field(default_factory=list)


class ExtractionFailed(Exception):
    def __init__(self, message: str, attempts: list[Attempt]):
        super().__init__(message)
        self.attempts = attempts


def totals(attempts: list[Attempt]) -> dict:
    return {
        "ai_calls": sum(1 for a in attempts if a.cost_source != "none"),
        "prompt_tokens": sum(a.prompt_tokens for a in attempts),
        "completion_tokens": sum(a.completion_tokens for a in attempts),
        "cost_usd": round(sum(a.cost_usd for a in attempts), 8),
    }


def attempts_json(attempts: list[Attempt]) -> str:
    return json.dumps([asdict(a) for a in attempts], ensure_ascii=False)


# --------------------------------------------------------------------------- helpers

def build_messages(prepared: PreparedInput) -> list[dict]:
    if prepared.text is not None:
        user_content: object = f"{INSTRUCTIONS}\n\nDocument text:\n{prepared.text}"
    else:
        b64 = base64.b64encode(prepared.jpeg or b"").decode()
        user_content = [
            {"type": "text", "text": INSTRUCTIONS},
            {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
        ]
    return [{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": user_content}]


def parse_reply(raw: str | None) -> CertificateExtraction:
    """Raises ValueError / ValidationError with a message we can feed back to the model."""
    if not raw or not raw.strip():
        raise ValueError("empty reply")
    text = raw.strip()
    fenced = re.search(r"```(?:json)?\s*(.*?)```", text, re.S)
    if fenced:
        text = fenced.group(1).strip()
    if not text.startswith("{"):
        start, end = text.find("{"), text.rfind("}")
        if start == -1 or end <= start:
            raise ValueError("reply is not JSON")
        text = text[start : end + 1]
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"invalid JSON: {exc.msg}") from exc
    if not isinstance(payload, dict):
        raise ValueError("reply is not a JSON object")
    return CertificateExtraction.model_validate(payload)


def _short_validation_error(exc: Exception) -> str:
    if isinstance(exc, ValidationError):
        parts = []
        for err in exc.errors()[:5]:
            loc = ".".join(str(x) for x in err["loc"]) or "result"
            parts.append(f"{loc}: {err['msg']}")
        return "; ".join(parts)
    return str(exc)


def _estimate_cost(model: ModelConfig, prompt_tokens: int, completion_tokens: int) -> float:
    return (prompt_tokens * model.price_in_per_m + completion_tokens * model.price_out_per_m) / 1_000_000


def _api_error_message(exc: Exception) -> str:
    status = getattr(exc, "status_code", None)
    if status == 401:
        return "OpenRouter rejected the API key (401). Check OPENROUTER_API_KEY."
    if status == 402:
        return "OpenRouter account has insufficient credits (402)."
    if status == 404:
        return "Model not available on OpenRouter (404). Check the model name."
    if status == 429:
        return "Rate limited by OpenRouter (429)."
    if isinstance(exc, openai.APITimeoutError):
        return "The AI request timed out."
    if isinstance(exc, openai.APIConnectionError):
        return "Could not reach OpenRouter."
    return f"AI provider error{f' ({status})' if status else ''}: {str(exc)[:200]}"


# --------------------------------------------------------------------------- real calls

_client: openai.AsyncOpenAI | None = None


def _get_client() -> openai.AsyncOpenAI:
    global _client
    if _client is None:
        _client = openai.AsyncOpenAI(
            api_key=settings.openrouter_api_key,
            base_url=settings.openrouter_base_url,
            timeout=settings.ai_timeout_s,
            max_retries=2,  # SDK retries connection errors, 429 and 5xx with backoff
            default_headers={"X-Title": "Certificate Intelligence"},
        )
    return _client


def _extra_body(model: ModelConfig) -> dict:
    provider: dict = {
        "sort": "price",               # cheapest provider that meets the rules below
        "require_parameters": True,    # only providers that support strict JSON schema
        "data_collection": "deny",     # certificates hold personal data
    }
    if model.quantizations:
        provider["quantizations"] = model.quantizations  # skip int4/fp4 builds: they misread characters
    return {
        "reasoning": {"enabled": False},  # thinking tokens are billed as output; not needed to read fields
        "provider": provider,
        "usage": {"include": True},       # ask OpenRouter for the actual cost
    }


async def _call_openrouter(model: ModelConfig, messages: list[dict]) -> Attempt:
    attempt = Attempt(model=model.name, ok=False)
    try:
        resp = await _get_client().chat.completions.create(
            model=model.name,
            messages=messages,
            temperature=0,
            max_tokens=settings.max_output_tokens,
            response_format={
                "type": "json_schema",
                "json_schema": {"name": "certificate", "strict": True, "schema": EXTRACTION_JSON_SCHEMA},
            },
            extra_body=_extra_body(model),
        )
    except openai.OpenAIError as exc:
        attempt.error, attempt.error_kind = _api_error_message(exc), "api"
        attempt.cost_source = "none"
        log.warning("AI call to %s failed: %s", model.name, attempt.error)
        return attempt

    usage = resp.usage
    if usage is not None:
        attempt.prompt_tokens = usage.prompt_tokens or 0
        attempt.completion_tokens = usage.completion_tokens or 0
        details = getattr(usage, "completion_tokens_details", None)
        attempt.reasoning_tokens = (getattr(details, "reasoning_tokens", 0) or 0) if details else 0
        actual = (usage.model_extra or {}).get("cost")
        if isinstance(actual, (int, float)):
            attempt.cost_usd, attempt.cost_source = float(actual), "openrouter"
    if attempt.cost_source != "openrouter":
        attempt.cost_usd = _estimate_cost(model, attempt.prompt_tokens, attempt.completion_tokens)
    if getattr(resp, "model", None):
        attempt.model = resp.model
    attempt.raw = resp.choices[0].message.content if resp.choices else None
    return attempt


# --------------------------------------------------------------------------- mock mode

_MOCK_PEOPLE = ["Arjun Mehta", "Lina Okafor", "Daniel Costa", "Priya Nair", "Tomas Herrera", "Mohammed Al Suwaidi"]
_MOCK_SHIPS = ["MV Northern Star", "MT Silver Horizon", "MV Coral Bay"]


async def _call_mock(model: ModelConfig, messages: list[dict], prepared: PreparedInput) -> Attempt:
    """No network. Deterministic fake data from the input bytes, so the whole pipeline
    (validation, dedup, storage, search, cost logging) can be exercised without an API key."""
    payload = prepared.jpeg or (prepared.text or "").encode()
    rnd = random.Random(hashlib.sha256(payload).hexdigest())
    is_ship = rnd.random() < 0.25
    issue = date(2021, 1, 1) + timedelta(days=rnd.randint(0, 2000))
    expiry = None if rnd.random() < 0.1 else issue + timedelta(days=365 * rnd.randint(1, 5))
    reply = {
        "is_certificate": True,
        "certificate_type": rnd.choice(PREFERRED_TYPES[14:] if is_ship else PREFERRED_TYPES[:10]),
        "subject_type": "Ship" if is_ship else "Person",
        "holder_name": None if is_ship else rnd.choice(_MOCK_PEOPLE),
        "ship_name": rnd.choice(_MOCK_SHIPS) if is_ship else None,
        "certificate_number": f"MOCK-{hashlib.sha256(payload).hexdigest()[:8].upper()}",
        "issuing_authority": "Mock Maritime Authority",
        "issue_date": issue.isoformat(),
        "expiry_date": expiry.isoformat() if expiry else None,
        "confidence": 0.9,
        "notes": "MOCK MODE: not read from the document.",
    }
    # Rough token estimate: Qwen-style vision ~ one token per 32x32 px patch.
    prompt_tokens = 400 + (len(prepared.text or "") // 4 if prepared.text else 0)
    if prepared.jpeg:
        from PIL import Image

        with Image.open(io.BytesIO(prepared.jpeg)) as img:
            prompt_tokens += (img.width // 32 + 1) * (img.height // 32 + 1)
    attempt = Attempt(model=f"mock:{model.name}", ok=False, raw=json.dumps(reply),
                      prompt_tokens=prompt_tokens, completion_tokens=180, cost_source="mock")
    attempt.cost_usd = _estimate_cost(model, attempt.prompt_tokens, attempt.completion_tokens)
    return attempt


# --------------------------------------------------------------------------- pipeline

async def _attempt(model: ModelConfig, messages: list[dict], prepared: PreparedInput,
                   attempts: list[Attempt]) -> CertificateExtraction | None:
    if settings.ai_mode == "mock":
        attempt = await _call_mock(model, messages, prepared)
    else:
        attempt = await _call_openrouter(model, messages)
    attempts.append(attempt)
    if attempt.error_kind == "api":
        return None
    try:
        data = parse_reply(attempt.raw)
    except (ValueError, ValidationError) as exc:
        attempt.error, attempt.error_kind = _short_validation_error(exc), "validation"
        log.info("Invalid reply from %s: %s", attempt.model, attempt.error)
        return None
    attempt.ok = True
    return data


async def extract(prepared: PreparedInput) -> ExtractionOutcome:
    if settings.ai_mode != "mock" and not settings.openrouter_api_key:
        raise ExtractionFailed("OPENROUTER_API_KEY is not set (or set AI_MODE=mock).", [])

    attempts: list[Attempt] = []
    messages = build_messages(prepared)
    primary, fallback = settings.primary, settings.fallback

    data = await _attempt(primary, messages, prepared, attempts)
    model_used = primary.name

    # One corrective retry on the cheap model if its reply was invalid.
    if data is None and attempts[-1].error_kind == "validation":
        retry = messages + [
            {"role": "assistant", "content": attempts[-1].raw or ""},
            {"role": "user", "content": f"Invalid: {attempts[-1].error}. Reply with corrected JSON only."},
        ]
        data = await _attempt(primary, retry, prepared, attempts)

    low_confidence = bool(
        data and data.is_certificate and data.confidence is not None and data.confidence < settings.low_confidence
    )
    escalated = False
    if (data is None or low_confidence) and fallback and fallback.name != primary.name:
        fallback_data = await _attempt(fallback, messages, prepared, attempts)
        if fallback_data is not None:  # escalated only if the fallback actually produced the result
            data, model_used, escalated = fallback_data, fallback.name, True

    if data is None:
        last = attempts[-1].error if attempts else "no attempt made"
        raise ExtractionFailed(f"AI could not produce a valid result: {last}", attempts)
    return ExtractionOutcome(data=data, model_used=model_used, escalated=escalated, attempts=attempts)
