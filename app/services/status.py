"""Certificate status is calculated by code from expiry_date, never by the AI."""
from __future__ import annotations

from datetime import date, timedelta

from ..config import settings

VALID = "Valid"
EXPIRING = "Expiring"
EXPIRED = "Expired"
NO_EXPIRY = "No expiry"
STATUSES = (VALID, EXPIRING, EXPIRED, NO_EXPIRY)


def compute_status(expiry: date | str | None, today: date | None = None) -> str:
    if expiry is None:
        return NO_EXPIRY
    if isinstance(expiry, str):
        expiry = date.fromisoformat(expiry)
    today = today or date.today()
    if expiry < today:
        return EXPIRED
    if expiry <= today + timedelta(days=settings.expiring_days):
        return EXPIRING
    return VALID


def status_condition(status: str, today: date | None = None) -> tuple[str, list[str]]:
    """Turn a status into a WHERE fragment on expiry_date, so the status filter uses the
    expiry_date index instead of scanning every row."""
    today = today or date.today()
    cutoff = today + timedelta(days=settings.expiring_days)
    if status == EXPIRED:
        return "c.expiry_date < ?", [today.isoformat()]
    if status == EXPIRING:
        return "c.expiry_date BETWEEN ? AND ?", [today.isoformat(), cutoff.isoformat()]
    if status == VALID:
        return "c.expiry_date > ?", [cutoff.isoformat()]
    if status == NO_EXPIRY:
        return "c.expiry_date IS NULL", []
    raise ValueError(f"unknown status {status!r}")


def days_left(expiry: str | None, today: date | None = None) -> int | None:
    if not expiry:
        return None
    return (date.fromisoformat(expiry) - (today or date.today())).days
