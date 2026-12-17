"""All SQL lives here."""
from __future__ import annotations

import re
import sqlite3
import time
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any

from ..config import settings
from ..db import transaction
from ..models import CertificateExtraction
from .status import compute_status, days_left, status_condition

# --------------------------------------------------------------------------- normalisation


def normalize_number(value: str) -> str:
    """'BMA-BST-2025-04417' and 'bma bst 2025 04417' are the same certificate."""
    return re.sub(r"[^A-Z0-9]", "", value.upper())


def normalize_authority(value: str | None) -> str:
    """'Bluewater Maritime Academy (Fictional)' == 'BLUEWATER MARITIME ACADEMY'."""
    if not value:
        return ""
    value = re.sub(r"\([^)]*\)", " ", value)
    return re.sub(r"[^a-z0-9]", "", value.lower())


# --------------------------------------------------------------------------- uploads

UPLOAD_COLUMNS = (
    "id, sha256, original_filename, mime_type, size_bytes, stored_path, rendered_path, input_kind, "
    "state, message, certificate_id, model_used, escalated, ai_calls, prompt_tokens, "
    "completion_tokens, cost_usd, duplicate_hits, created_at, updated_at"
)


def get_upload_by_sha(conn: sqlite3.Connection, sha: str) -> sqlite3.Row | None:
    return conn.execute(f"SELECT {UPLOAD_COLUMNS} FROM uploads WHERE sha256 = ?", (sha,)).fetchone()


def get_upload(conn: sqlite3.Connection, upload_id: int, with_raw: bool = False) -> sqlite3.Row | None:
    cols = UPLOAD_COLUMNS + (", raw_response" if with_raw else "")
    return conn.execute(f"SELECT {cols} FROM uploads WHERE id = ?", (upload_id,)).fetchone()


def get_uploads(conn: sqlite3.Connection, ids: list[int]) -> list[sqlite3.Row]:
    if not ids:
        return []
    marks = ",".join("?" * len(ids))
    return conn.execute(f"SELECT {UPLOAD_COLUMNS} FROM uploads WHERE id IN ({marks}) ORDER BY id", ids).fetchall()


def insert_upload(conn: sqlite3.Connection, *, sha: str, filename: str, mime: str, size: int,
                  stored_path: str) -> int:
    cur = conn.execute(
        "INSERT INTO uploads (sha256, original_filename, mime_type, size_bytes, stored_path, state) "
        "VALUES (?, ?, ?, ?, ?, 'queued')",
        (sha, filename, mime, size, stored_path),
    )
    return int(cur.lastrowid)


def update_upload(conn: sqlite3.Connection, upload_id: int, **fields: Any) -> None:
    if not fields:
        return
    sets = ", ".join(f"{k} = ?" for k in fields)
    conn.execute(
        f"UPDATE uploads SET {sets}, updated_at = datetime('now') WHERE id = ?",
        (*fields.values(), upload_id),
    )


def add_duplicate_hit(conn: sqlite3.Connection, upload_id: int) -> None:
    conn.execute("UPDATE uploads SET duplicate_hits = duplicate_hits + 1 WHERE id = ?", (upload_id,))


def unfinished_upload_ids(conn: sqlite3.Connection) -> list[int]:
    rows = conn.execute("SELECT id FROM uploads WHERE state IN ('queued', 'processing') ORDER BY id")
    return [r["id"] for r in rows]


# --------------------------------------------------------------------------- certificates


class CertificateConflict(Exception):
    """Same (number, authority) as an existing record, but a different holder or ship."""


def _same_subject(row: sqlite3.Row, data: CertificateExtraction) -> bool:
    norm = lambda s: re.sub(r"[^a-z0-9]", "", (s or "").lower())  # noqa: E731
    return row["subject_type"] == data.subject_type and norm(row["subject_name"]) == norm(data.subject_name)


def upsert_certificate(conn: sqlite3.Connection, data: CertificateExtraction, upload_id: int | None) -> tuple[int, bool]:
    """Insert, or update the existing record with the same (number, authority) and the same
    holder or ship. Returns (certificate_id, created). Raises CertificateConflict if the
    number and authority match a record for a different holder or ship."""
    number_norm = normalize_number(data.certificate_number or "")
    authority_norm = normalize_authority(data.issuing_authority)
    values = (
        data.certificate_type, data.subject_type, data.holder_name, data.ship_name, data.subject_name,
        data.certificate_number, number_norm, data.issuing_authority, authority_norm,
        data.issue_date.isoformat() if data.issue_date else None,
        data.expiry_date.isoformat() if data.expiry_date else None,
        data.confidence, data.notes, upload_id,
    )
    with transaction(conn):
        row = conn.execute(
            "SELECT id, subject_type, subject_name FROM certificates "
            "WHERE certificate_number_norm = ? AND issuing_authority_norm = ?",
            (number_norm, authority_norm),
        ).fetchone()
        if row and not _same_subject(row, data):
            raise CertificateConflict(
                f"Certificate number {data.certificate_number} is already on file for {row['subject_name']}, "
                f"not {data.subject_name}. Nothing was changed: please check the document."
            )
        if row:
            conn.execute(
                """UPDATE certificates SET certificate_type=?, subject_type=?, holder_name=?, ship_name=?,
                       subject_name=?, certificate_number=?, certificate_number_norm=?, issuing_authority=?,
                       issuing_authority_norm=?, issue_date=?, expiry_date=?, confidence=?, notes=?,
                       source_upload_id=?, updated_at=datetime('now')
                   WHERE id=?""",
                (*values, row["id"]),
            )
            return int(row["id"]), False
        cur = conn.execute(
            """INSERT INTO certificates (certificate_type, subject_type, holder_name, ship_name, subject_name,
                   certificate_number, certificate_number_norm, issuing_authority, issuing_authority_norm,
                   issue_date, expiry_date, confidence, notes, source_upload_id)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            values,
        )
        return int(cur.lastrowid), True


CERT_COLUMNS = (
    "c.id, c.certificate_type, c.subject_type, c.holder_name, c.ship_name, c.subject_name, "
    "c.certificate_number, c.issuing_authority, c.issue_date, c.expiry_date, c.confidence, c.notes, "
    "c.source_upload_id, c.created_at, c.updated_at"
)

# Whitelist: user input never goes into ORDER BY directly.
SORT_COLUMNS = {
    "expiry_date": "c.expiry_date",
    "issue_date": "c.issue_date",
    "subject_name": "c.subject_name COLLATE NOCASE",
    "certificate_type": "c.certificate_type",
    "certificate_number": "c.certificate_number_norm",
    "created_at": "c.id",
}


@dataclass
class SearchParams:
    q: str | None = None
    status: str | None = None
    certificate_type: str | None = None
    subject_type: str | None = None
    expiry_from: date | None = None
    expiry_to: date | None = None
    sort: str = "expiry_date"
    order: str = "asc"
    page: int = 1
    page_size: int = 25


def certificate_to_dict(row: sqlite3.Row, today: date | None = None) -> dict[str, Any]:
    item = dict(row)
    item["status"] = compute_status(item["expiry_date"], today)
    item["days_left"] = days_left(item["expiry_date"], today)
    return item


def fts_phrase(q: str) -> str:
    """Quote the whole input as one FTS5 phrase: trigram matching then behaves like a
    case-insensitive substring search, and user input can't inject FTS syntax."""
    return '"' + q.replace('"', '""') + '"'


def build_where(p: SearchParams, today: date) -> tuple[str, list[Any]]:
    clauses: list[str] = []
    args: list[Any] = []
    q = (p.q or "").strip()
    if len(q) >= 3:
        # Trigram index: fast partial match on name and certificate number.
        clauses.append("c.id IN (SELECT rowid FROM certificates_fts WHERE certificates_fts MATCH ?)")
        args.append(fts_phrase(q))
    elif q:
        # 1-2 characters: too short for trigrams, fall back to a prefix match.
        like = q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        clauses.append("(c.subject_name LIKE ? ESCAPE '\\' OR c.certificate_number LIKE ? ESCAPE '\\')")
        args += [like, like]
    if p.status:
        sql, extra = status_condition(p.status, today)
        clauses.append(sql)
        args += extra
    if p.certificate_type:
        clauses.append("c.certificate_type = ?")
        args.append(p.certificate_type)
    if p.subject_type:
        clauses.append("c.subject_type = ?")
        args.append(p.subject_type)
    if p.expiry_from:
        clauses.append("c.expiry_date >= ?")
        args.append(p.expiry_from.isoformat())
    if p.expiry_to:
        clauses.append("c.expiry_date <= ?")
        args.append(p.expiry_to.isoformat())
    return (" WHERE " + " AND ".join(clauses)) if clauses else "", args


def search_certificates(conn: sqlite3.Connection, p: SearchParams, today: date | None = None) -> dict[str, Any]:
    today = today or date.today()
    started = time.perf_counter()
    where, args = build_where(p, today)
    sort_sql = SORT_COLUMNS.get(p.sort, SORT_COLUMNS["expiry_date"])
    direction = "DESC" if p.order.lower() == "desc" else "ASC"
    # Certificates without expiry go last in either direction; id breaks ties so paging is stable.
    nulls = " NULLS LAST" if p.sort in ("expiry_date", "issue_date") else ""
    offset = (p.page - 1) * p.page_size
    rows = conn.execute(
        f"SELECT {CERT_COLUMNS} FROM certificates c{where} "
        f"ORDER BY {sort_sql} {direction}{nulls}, c.id {direction} LIMIT ? OFFSET ?",
        (*args, p.page_size, offset),
    ).fetchall()
    total = conn.execute(f"SELECT COUNT(*) FROM certificates c{where}", args).fetchone()[0]
    elapsed_ms = (time.perf_counter() - started) * 1000
    return {
        "items": [certificate_to_dict(r, today) for r in rows],
        "page": p.page,
        "page_size": p.page_size,
        "total": total,
        "total_pages": max(1, -(-total // p.page_size)),
        "query_ms": round(elapsed_ms, 1),
    }


def get_certificate(conn: sqlite3.Connection, cert_id: int) -> dict[str, Any] | None:
    row = conn.execute(f"SELECT {CERT_COLUMNS} FROM certificates c WHERE c.id = ?", (cert_id,)).fetchone()
    if not row:
        return None
    item = certificate_to_dict(row)
    uploads = conn.execute(
        f"SELECT {UPLOAD_COLUMNS}, raw_response FROM uploads WHERE certificate_id = ? ORDER BY id DESC", (cert_id,)
    ).fetchall()
    item["uploads"] = [dict(u) for u in uploads]
    return item


def delete_certificate(conn: sqlite3.Connection, cert_id: int) -> list[str] | None:
    """Delete a certificate and the uploads linked to it (so the same file can be
    re-uploaded and processed again). Returns the stored file paths to remove,
    or None if the certificate does not exist."""
    with transaction(conn):
        if not conn.execute("SELECT 1 FROM certificates WHERE id = ?", (cert_id,)).fetchone():
            return None
        uploads = conn.execute(
            "SELECT stored_path, rendered_path FROM uploads WHERE certificate_id = ?", (cert_id,)
        ).fetchall()
        conn.execute("DELETE FROM uploads WHERE certificate_id = ?", (cert_id,))
        conn.execute("DELETE FROM certificates WHERE id = ?", (cert_id,))  # FTS trigger cleans the index
    return [p for u in uploads for p in (u["stored_path"], u["rendered_path"]) if p]


def certificate_types(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT certificate_type, COUNT(*) AS n FROM certificates GROUP BY certificate_type ORDER BY certificate_type"
    )
    return [{"certificate_type": r[0], "count": r[1]} for r in rows]


def stats(conn: sqlite3.Connection, today: date | None = None) -> dict[str, Any]:
    today = today or date.today()
    cutoff = today + timedelta(days=settings.expiring_days)
    c = conn.execute(
        """SELECT COUNT(*) AS total,
                  COALESCE(SUM(expiry_date IS NULL), 0) AS no_expiry,
                  COALESCE(SUM(expiry_date < :today), 0) AS expired,
                  COALESCE(SUM(expiry_date BETWEEN :today AND :cutoff), 0) AS expiring,
                  COALESCE(SUM(expiry_date > :cutoff), 0) AS valid
           FROM certificates""",
        {"today": today.isoformat(), "cutoff": cutoff.isoformat()},
    ).fetchone()
    u = conn.execute(
        """SELECT COUNT(*) AS uploads,
                  COALESCE(SUM(ai_calls), 0) AS ai_calls,
                  COALESCE(SUM(escalated), 0) AS escalated,
                  COALESCE(SUM(prompt_tokens), 0) AS prompt_tokens,
                  COALESCE(SUM(completion_tokens), 0) AS completion_tokens,
                  COALESCE(SUM(cost_usd), 0) AS cost_usd,
                  COALESCE(SUM(duplicate_hits), 0) AS duplicate_hits,
                  COALESCE(SUM(state = 'done'), 0) AS done,
                  COALESCE(SUM(state = 'failed'), 0) AS failed,
                  COALESCE(SUM(state = 'not_certificate'), 0) AS not_certificate
           FROM uploads"""
    ).fetchone()
    processed = conn.execute("SELECT COUNT(*), AVG(cost_usd) FROM uploads WHERE ai_calls > 0").fetchone()
    avg_cost = processed[1] or 0.0
    return {
        "certificates": dict(c),
        "uploads": dict(u),
        "ai_calls_saved_by_dedup": u["duplicate_hits"],
        "avg_cost_per_certificate_usd": round(avg_cost, 8),
        "estimated_cost_100k_usd": round(avg_cost * 100_000, 2),
        "primary_model": settings.primary.name,
        "fallback_model": settings.fallback.name if settings.fallback else None,
        "ai_mode": settings.ai_mode,
    }
