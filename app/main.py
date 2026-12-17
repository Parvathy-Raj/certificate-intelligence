"""FastAPI app: upload API, background processing, search API, static web page."""
from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from datetime import date
from pathlib import Path

from fastapi import FastAPI, File, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from . import db
from .config import BASE_DIR, settings
from .services import extractor, file_prep
from .services import repository as repo
from .services.status import STATUSES

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("app")

_ai_slots: asyncio.Semaphore | None = None
_tasks: set[asyncio.Task] = set()


def _schedule(upload_id: int) -> None:
    task = asyncio.create_task(process_upload(upload_id))
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _ai_slots
    _ai_slots = asyncio.Semaphore(settings.max_concurrent_ai)
    db.init_db()
    settings.uploads_dir.mkdir(parents=True, exist_ok=True)
    settings.rendered_dir.mkdir(parents=True, exist_ok=True)
    with db.get_conn() as conn:  # resume anything interrupted by a restart
        for upload_id in repo.unfinished_upload_ids(conn):
            _schedule(upload_id)
    log.info("AI mode=%s primary=%s fallback=%s", settings.ai_mode, settings.primary.name,
             settings.fallback.name if settings.fallback else None)
    yield


app = FastAPI(title="Certificate Intelligence", lifespan=lifespan)


# --------------------------------------------------------------------------- processing

async def process_upload(upload_id: int) -> None:
    """Prepare file -> AI -> validate -> store. Every failure ends as state='failed'."""
    assert _ai_slots is not None
    async with _ai_slots:
        with db.get_conn() as conn:
            row = repo.get_upload(conn, upload_id)
            if row is None:
                return
            repo.update_upload(conn, upload_id, state="processing", message=None)
        try:
            data = (settings.storage_dir / row["stored_path"]).read_bytes()
            prepared = await asyncio.to_thread(file_prep.prepare, data, file_prep.detect_kind(data))
            rendered = f"rendered/{row['sha256'][:16]}.jpg"
            (settings.storage_dir / rendered).write_bytes(prepared.preview_jpeg)
            with db.get_conn() as conn:
                repo.update_upload(conn, upload_id, input_kind=prepared.input_kind, rendered_path=rendered)

            outcome = await extractor.extract(prepared)
            t = _with_earlier_cost(row, extractor.totals(outcome.attempts))
            common = dict(model_used=outcome.model_used, escalated=int(outcome.escalated),
                          raw_response=extractor.attempts_json(outcome.attempts), **t)
            with db.get_conn() as conn:
                if not outcome.data.is_certificate:
                    repo.update_upload(conn, upload_id, state="not_certificate",
                                       message="This does not look like a certificate. Nothing was stored.", **common)
                    return
                try:
                    cert_id, created = repo.upsert_certificate(conn, outcome.data, upload_id)
                except repo.CertificateConflict as exc:
                    repo.update_upload(conn, upload_id, state="failed", message=str(exc), **common)
                    return
                notes = [prepared.note] if prepared.note else []
                if not created:
                    notes.append("Same certificate already on file: existing record updated, no duplicate created.")
                if outcome.escalated:
                    notes.append("Checked by fallback model.")
                repo.update_upload(conn, upload_id, state="done", certificate_id=cert_id,
                                   message=" ".join(notes) or None, **common)
        except file_prep.FileRejected as exc:
            _fail(upload_id, str(exc))
        except extractor.ExtractionFailed as exc:
            t = _with_earlier_cost(row, extractor.totals(exc.attempts))
            _fail(upload_id, str(exc), raw_response=extractor.attempts_json(exc.attempts), **t)
        except Exception:  # never let one bad file take the app down
            log.exception("Unexpected error processing upload %s", upload_id)
            _fail(upload_id, "Unexpected error while processing this file.")


def _with_earlier_cost(row, t: dict) -> dict:
    """A retried upload keeps the calls, tokens and cost of its earlier failed runs."""
    out = {k: t[k] + row[k] for k in ("ai_calls", "prompt_tokens", "completion_tokens")}
    out["cost_usd"] = round(t["cost_usd"] + row["cost_usd"], 8)
    return out


def _fail(upload_id: int, message: str, **fields) -> None:
    with db.get_conn() as conn:
        repo.update_upload(conn, upload_id, state="failed", message=message, **fields)


# --------------------------------------------------------------------------- uploads API

def _upload_out(row) -> dict:
    return dict(row) if row else {}


@app.post("/api/uploads")
async def upload_files(files: list[UploadFile] = File(...)) -> list[dict]:
    results = []
    for f in files:
        name = Path(f.filename or "file").name
        data = await f.read(settings.max_upload_mb * 1024 * 1024 + 1)  # never more than the limit + 1 byte
        try:
            kind = file_prep.validate_upload(data)
        except file_prep.FileRejected as exc:
            results.append({"original_filename": name, "state": "rejected", "message": str(exc)})
            continue
        sha = file_prep.sha256(data)
        with db.get_conn() as conn:
            existing = repo.get_upload_by_sha(conn, sha)
            if existing and existing["state"] != "failed":
                # Same bytes already seen: no new AI call.
                repo.add_duplicate_hit(conn, existing["id"])
                out = _upload_out(repo.get_upload(conn, existing["id"]))
                out["duplicate_file"] = True
                results.append(out)
                continue
            stored = f"uploads/{sha[:16]}.{file_prep.EXT[kind]}"
            (settings.storage_dir / stored).write_bytes(data)
            if existing:  # previously failed: try again
                upload_id = existing["id"]
                repo.update_upload(conn, upload_id, state="queued", message=None, original_filename=name)
            else:
                upload_id = repo.insert_upload(conn, sha=sha, filename=name, mime=file_prep.MIME[kind],
                                               size=len(data), stored_path=stored)
            results.append(_upload_out(repo.get_upload(conn, upload_id)))
        _schedule(upload_id)
    return results


@app.get("/api/uploads")
def list_uploads(ids: str = Query("", description="comma-separated upload ids")) -> list[dict]:
    id_list = [int(x) for x in ids.split(",") if x.strip().isdigit()][:200]
    with db.get_conn() as conn:
        return [dict(r) for r in repo.get_uploads(conn, id_list)]


# --------------------------------------------------------------------------- certificates API

@app.get("/api/certificates")
def search(
    q: str | None = Query(None, max_length=100),
    status: str | None = None,
    certificate_type: str | None = None,
    subject_type: str | None = None,
    expiry_from: date | None = None,
    expiry_to: date | None = None,
    sort: str = "expiry_date",
    order: str = "asc",
    page: int = Query(1, ge=1),
    page_size: int = Query(25, ge=1, le=100),
) -> dict:
    if status and status not in STATUSES:
        raise HTTPException(400, f"status must be one of {', '.join(STATUSES)}")
    if sort not in repo.SORT_COLUMNS:
        raise HTTPException(400, f"sort must be one of {', '.join(repo.SORT_COLUMNS)}")
    params = repo.SearchParams(q=q, status=status, certificate_type=certificate_type or None,
                               subject_type=subject_type or None, expiry_from=expiry_from,
                               expiry_to=expiry_to, sort=sort, order=order, page=page, page_size=page_size)
    with db.get_conn() as conn:
        return repo.search_certificates(conn, params)


@app.get("/api/certificates/{cert_id}")
def certificate_detail(cert_id: int) -> dict:
    with db.get_conn() as conn:
        item = repo.get_certificate(conn, cert_id)
    if not item:
        raise HTTPException(404, "Certificate not found")
    return item


@app.delete("/api/certificates/{cert_id}")
def delete_certificate(cert_id: int) -> dict:
    with db.get_conn() as conn:
        paths = repo.delete_certificate(conn, cert_id)
    if paths is None:
        raise HTTPException(404, "Certificate not found")
    for rel in paths:
        (settings.storage_dir / rel).unlink(missing_ok=True)
    return {"deleted": cert_id, "files_removed": len(paths)}


@app.get("/api/certificate-types")
def types() -> list[dict]:
    with db.get_conn() as conn:
        return repo.certificate_types(conn)


@app.get("/api/stats")
def stats() -> dict:
    with db.get_conn() as conn:
        return repo.stats(conn)


# --------------------------------------------------------------------------- static

settings.storage_dir.mkdir(parents=True, exist_ok=True)
app.mount("/files", StaticFiles(directory=settings.storage_dir), name="files")
app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")


@app.get("/")
def index() -> FileResponse:
    return FileResponse(BASE_DIR / "static" / "index.html")
