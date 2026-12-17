"""The extraction schema.

EXTRACTION_JSON_SCHEMA is sent to the model (OpenAI-style strict structured output).
CertificateExtraction validates whatever comes back. Nothing is stored unless it passes.
"""
from __future__ import annotations

import re
from datetime import date, datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

_NULLABLE_STR = {"type": ["string", "null"]}

# Kept deliberately small: every property is required (strict mode) but may be null.
EXTRACTION_JSON_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": [
        "is_certificate", "certificate_type", "subject_type", "holder_name", "ship_name",
        "certificate_number", "issuing_authority", "issue_date", "expiry_date",
        "confidence", "notes",
    ],
    "properties": {
        "is_certificate": {"type": "boolean"},
        "certificate_type": _NULLABLE_STR,
        "subject_type": {"type": ["string", "null"], "enum": ["Person", "Ship", None]},
        "holder_name": _NULLABLE_STR,
        "ship_name": _NULLABLE_STR,
        "certificate_number": _NULLABLE_STR,
        "issuing_authority": _NULLABLE_STR,
        "issue_date": {"type": ["string", "null"], "description": "YYYY-MM-DD"},
        "expiry_date": {"type": ["string", "null"], "description": "YYYY-MM-DD, null if no expiry"},
        "confidence": {"type": ["number", "null"], "minimum": 0, "maximum": 1},
        "notes": _NULLABLE_STR,
    },
}

# Unambiguous formats we accept besides ISO, so a model writing "11 Mar 2030" costs no retry.
# Numeric dd/mm/yyyy vs mm/dd/yyyy is ambiguous, so those are rejected and retried instead.
_DATE_FORMATS = ("%Y-%m-%d", "%d %b %Y", "%d %B %Y", "%b %d %Y", "%B %d %Y", "%Y/%m/%d", "%d-%b-%Y", "%d.%m.%Y")


def parse_date(value: Any) -> date | None:
    if value is None or isinstance(value, date):
        return value
    text = re.sub(r"\s+", " ", str(value).replace(",", " ")).strip()
    if not text or text.lower() in {"null", "none", "n/a", "na", "-", "no expiry", "unlimited"}:
        return None
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    raise ValueError(f"date {value!r} is not in YYYY-MM-DD format")


class CertificateExtraction(BaseModel):
    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)

    is_certificate: bool
    certificate_type: str | None = Field(default=None, max_length=120)
    subject_type: Literal["Person", "Ship"] | None = None
    holder_name: str | None = Field(default=None, max_length=200)
    ship_name: str | None = Field(default=None, max_length=200)
    certificate_number: str | None = Field(default=None, max_length=80)
    issuing_authority: str | None = Field(default=None, max_length=200)
    issue_date: date | None = None
    expiry_date: date | None = None
    confidence: float | None = Field(default=None, ge=0, le=1)
    notes: str | None = Field(default=None, max_length=1000)

    @field_validator("*", mode="before")
    @classmethod
    def _blank_to_none(cls, v: Any) -> Any:
        if isinstance(v, str) and v.strip().lower() in {"", "null", "none", "n/a"}:
            return None
        return v

    @field_validator("subject_type", mode="before")
    @classmethod
    def _subject_case(cls, v: Any) -> Any:
        if isinstance(v, str):
            low = v.strip().lower()
            if low in {"person", "crew", "seafarer", "individual"}:
                return "Person"
            if low in {"ship", "vessel"}:
                return "Ship"
        return v

    @field_validator("issue_date", "expiry_date", mode="before")
    @classmethod
    def _dates(cls, v: Any) -> Any:
        return parse_date(v)

    @model_validator(mode="after")
    def _business_rules(self) -> "CertificateExtraction":
        if not self.is_certificate:
            return self
        missing = [
            name
            for name in ("certificate_type", "subject_type", "certificate_number")
            if not getattr(self, name)
        ]
        if self.subject_type == "Person" and not self.holder_name:
            missing.append("holder_name")
        if self.subject_type == "Ship" and not self.ship_name:
            missing.append("ship_name")
        if missing:
            raise ValueError(f"required for a certificate but missing: {', '.join(missing)}")
        # Keep only the name that matches the subject.
        if self.subject_type == "Person":
            self.ship_name = None
        else:
            self.holder_name = None
        if self.issue_date and self.expiry_date and self.expiry_date < self.issue_date:
            raise ValueError("expiry_date is before issue_date")
        return self

    @property
    def subject_name(self) -> str | None:
        return self.holder_name if self.subject_type == "Person" else self.ship_name
