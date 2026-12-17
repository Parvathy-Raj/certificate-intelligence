# Certificate Intelligence

Upload crew and ship certificates (JPG / PNG / WEBP / PDF / TIFF). A vision LLM extracts the key
fields as schema-validated JSON, the results go into SQLite, and the certificates can be listed and
searched quickly even with 100,000+ records.

## How to run

```bash
python -m venv .venv
.venv\Scripts\activate            # macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt
copy .env.example .env            # then put your OpenRouter key in OPENROUTER_API_KEY
uvicorn app.main:app --reload
```

Open http://127.0.0.1:8000. API docs: http://127.0.0.1:8000/docs.

Bonus: generate 100,000 dummy records and time the searches:

```bash
python -m scripts.seed_and_benchmark          # --clear removes the generated rows
```

There is also `AI_MODE=mock`, which needs no API key and returns fake data. It is only for testing
the pipeline. Real extraction uses OpenRouter (`AI_MODE=openrouter`, the default).

## Technology choices

| Part | Choice | Why |
|---|---|---|
| Backend | Python + FastAPI | Async AI calls, file uploads, free API docs; best image/PDF libraries |
| Database | SQLite (WAL) | Zero setup. With the right indexes and FTS5, 100k rows search in milliseconds |
| Validation | Pydantic | One model validates the AI reply: types, dates, required fields, business rules |
| AI | OpenRouter, via the `openai` SDK | One key, any model; swapping a model is a config change |
| Images / PDF | Pillow, PyMuPDF | Resize/compress; PDF text extraction and page rendering |
| Frontend | One HTML page, plain JS | No build step. Drag-and-drop, status for each file, server-side table |

## How it works

1. **Upload**: dropped or chosen files first wait in a "ready" list (each can be removed).
   Nothing is sent until **Process files** is clicked. The file type is detected from the file's
   bytes, not its name. Other types are rejected with a message. Files over `MAX_UPLOAD_MB`
   (15 MB) are rejected, and the server stops reading as soon as a file passes the limit. The SHA-256 of the file is checked first: **a file seen before is
   never sent to the AI again**. The exception is a file that previously **failed**: uploading it
   again re-processes it, and its earlier AI calls, tokens and cost are kept in the totals.
2. **Prepare** (`app/services/file_prep.py`):
   - images and TIFFs: fix the EXIF rotation, resize to at most 1500 px, save as JPEG q80
   - digital PDFs (with a text layer): send **only the text**, with no image tokens
   - scanned PDFs: render page 1 straight at the target size
   - images over 80 million pixels are refused (decompression-bomb protection)
3. **Extract** (`app/services/extractor.py`): one call with a short prompt and a strict JSON
   schema. Pydantic then validates the reply. Dates are converted to YYYY-MM-DD. Certificate type,
   subject and number are required. The holder or ship name must match the subject. Expiry cannot
   be before issue.
   - Invalid reply: one retry on the same model, telling it what was wrong.
   - Still invalid, an API error, or confidence below 0.6: one call to the fallback model. The
     upload is marked as escalated ("Checked by fallback model") only if the fallback actually
     produced the result; if the fallback fails, the primary's result is kept and not marked.
   - Still nothing valid: the upload is marked **failed**. The app never crashes on a bad reply.
   - A document that is not a certificate is marked "not a certificate" and nothing is stored.
4. **Store** (`app/services/repository.py`): one record per certificate, keyed on the normalised
   certificate number plus issuing authority. A different scan of the same certificate updates
   the record instead of duplicating it, but only when the holder or ship is also the same. If the
   number and authority match a record for a **different** holder or ship (for example, two
   certificates whose authority could not be read), nothing is overwritten: the upload is marked
   failed with a message naming the existing holder. The upload row keeps the original file, the image that
   was sent, the raw AI reply for every attempt, tokens and cost.
5. **Status** is calculated in code, never by the AI: Expired / Expiring (≤ 90 days) / Valid /
   No expiry. It is not stored, because a stored status would be out of date the next day.
6. **Delete**: a **Delete** button on each table row and in the details window, with a
   confirmation prompt. It removes the certificate record, its upload rows (tokens, cost, raw AI
   reply) and its stored files. The search index is updated by a trigger. Because the upload
   rows are removed too, the same file can be uploaded again and is processed fresh, instead of
   being skipped as a duplicate. If the delete empties the current page, the table moves back to
   the last page that has rows. "View record" links for that certificate in the upload list change
   to "record deleted", and a link to a record deleted elsewhere shows "This record was deleted."
7. **Search and details**: partial name or number search; terms of 1–2 characters use a prefix
   match in which `%` and `_` are treated as plain characters. **Expiring in 30 days** uses the
   browser's local date, not UTC. The details window shows the image, raw AI reply and cost of the
   upload that produced the displayed fields.

### API

| Method | Path | Purpose |
|---|---|---|
| POST | `/api/uploads` | Upload one or more files; returns an upload id for each |
| GET | `/api/uploads?ids=1,2` | Processing status, tokens and cost for each upload |
| GET | `/api/certificates` | Search, filter, sort, paginate (`q`, `status`, `certificate_type`, `subject_type`, `expiry_from`, `expiry_to`, `sort`, `order`, `page`, `page_size`) |
| GET | `/api/certificates/{id}` | One certificate with its files and raw AI reply |
| DELETE | `/api/certificates/{id}` | Delete a certificate, its uploads and stored files (404 if not found) |
| GET | `/api/certificate-types` | Values for the type filter |
| GET | `/api/stats` | Counts by status, AI calls, calls saved by dedup, total and average cost |

## Database schema and indexes

See `app/schema.sql`. In summary:

**certificates**: `certificate_type`, `subject_type` (CHECK Person/Ship), `holder_name`,
`ship_name`, `subject_name` (whichever applies), `certificate_number`, `certificate_number_norm`,
`issuing_authority`, `issuing_authority_norm`, `issue_date`, `expiry_date` (ISO dates, enforced
by CHECK constraints), `confidence`, `notes`, timestamps. The tables are `STRICT`, so types are
enforced.

**uploads**: `sha256` (UNIQUE), file name/type/size, `stored_path`, `rendered_path`,
`input_kind`, `state` (queued / processing / done / failed / not_certificate), `message`,
`certificate_id`, `model_used`, `escalated`, `ai_calls`, `prompt_tokens`, `completion_tokens`,
`cost_usd`, `raw_response`, `duplicate_hits`.

| Index | Used for |
|---|---|
| UNIQUE (certificate_number_norm, issuing_authority_norm) | Preventing duplicate certificates; exact number look-up |
| (expiry_date) | Sorting by expiry, expiry date ranges, **status filter** (a status is turned into an expiry range) |
| (certificate_type, expiry_date) | Type filter with expiry sort; the type dropdown |
| (subject_name COLLATE NOCASE), (issue_date) | Other sort columns |
| FTS5 `trigram` on (subject_name, certificate_number) | **Partial-match search**. `LIKE '%x%'` cannot use an index, but a trigram index can |
| uploads.sha256 UNIQUE | File-level duplicate check before any AI call |

Pagination happens on the server (`LIMIT/OFFSET`, page size at most 100). Sort columns are
whitelisted.

### Benchmark: 100,010 rows, page of 25 plus total count, median of 5 runs

| Query | Time | Matches |
|---|---|---|
| Default list, sorted by expiry | 2.7 ms | 100,010 |
| Name partial match "smit" | 18.1 ms | 2,192 |
| Certificate no. partial "00417" | 0.4 ms | 11 |
| Status = Expiring | 0.3 ms | 2,421 |
| Expiring in next 30 days | 0.2 ms | 836 |
| Type + status + name | 25.7 ms | 55 |
| Sort by name, page 2,000 | 6.3 ms | 100,010 |

`EXPLAIN QUERY PLAN` (printed by the script) shows `COVERING INDEX idx_cert_expiry` for the
expiry sort and the status filter, and the FTS5 index for text search.

## Cost

**Model choice** (OpenRouter prices, December 2026, per 1M tokens):
- **Primary: `qwen/qwen4-35b-a3b`** at $0.02–0.06 in / $0.15–0.36 out. It is a current multimodal
  model in the lowest price band and supports strict JSON schema output.
- **Fallback: `anthropic/claude-haiku-5.5`** at $0.10 / $0.50. It is only called on invalid or
  low-confidence results.

A large model would cost 20–40 times more for almost no gain on printed documents.

**Cost controls**
- SHA-256 duplicate check: a file seen before costs $0.
- One call per certificate with a short prompt. `max_tokens` is 400, and **reasoning is off**
  (hidden thinking tokens are billed at the output price).
- Images are resized to ≤1500 px and saved as JPEG, which keeps them to about 1–2k image tokens.
- Digital PDFs are sent as text only, at roughly a third of the cost of an image.
- Provider routing: the cheapest provider that supports structured output, excluding int4/fp4
  quantised builds (which misread characters), with `data_collection: deny` (personal data).
- Tokens and cost are logged for each upload. OpenRouter's actual cost is used when it returns
  one; otherwise the cost is estimated from the configured prices.

**Estimate**: about 1,600 input tokens + 200 output tokens per certificate:
- Qwen4 alone: ≈ $0.00006–0.00017 per certificate.
- With ~10% sent to the fallback: **≈ $0.0001–0.0002 per certificate, ≈ $10–20 per 100,000**.

**Measured on the 10 provided samples** (real OpenRouter calls, actual cost reported by OpenRouter):
10/10 extracted correctly, all by the primary model in one call each (no retries, no fallback),
0 reasoning tokens, ~1,770 input + ~160 output tokens per certificate, **$0.0013 in total =
$0.00013 per certificate ≈ $13 per 100,000**.

Duplicates cost $0. Batch APIs (about 50% cheaper) would roughly halve this for bulk imports.
The app shows the live average and its 100k projection in the stats bar.

## Code review fixes

A review of the code found 10 issues, all fixed and tested:

| Area | Problem | Fix |
|---|---|---|
| Storage | A certificate with the same number and authority (e.g. authority unread) could overwrite a different holder's record | Merge only when the holder or ship matches; otherwise fail the upload with a clear message |
| Details window | Image and raw AI reply could come from a different upload than the fields shown | Use the upload recorded as the certificate's source |
| Upload list | "View record" for a deleted certificate failed silently | Show "This record was deleted."; links change to "record deleted" |
| Table | Deleting the last row of a page left "Page 3 of 2" | Move back to the last page with rows |
| Filters | "Expiring in 30 days" used the UTC date (a day behind in IST after midnight) | Use the local date |
| Cost logging | Retrying a failed file overwrote the cost of its earlier attempts | Add the new cost to the earlier cost |
| Fallback | Upload marked "Checked by fallback model" even when the fallback call failed | Mark it only when the fallback produced the result |
| Uploads | Whole file read into memory before the size check | Read at most the limit + 1 byte |
| Search | `%` or `_` in a short search matched every record | Escape LIKE wildcards |
| Images | Images of 80–160M pixels were decoded despite the 80M cap | Pillow limit set so 80M pixels is the real cap |

## Before production I would add

- A real job queue (e.g. Redis/RQ or Celery) instead of in-process tasks; batch API for bulk imports
- PostgreSQL with `pg_trgm` and keyset pagination for very deep pages; object storage for files
- Authentication, per-client data separation, audit log, retention rules for personal data
- Soft delete (a `deleted_at` column plus an undo window) and permission checks on delete,
  instead of the current permanent delete
- A review screen for low-confidence results, plus an accuracy test set to track model changes
- Multi-page documents (currently page 1 only) and a few certificate-type synonyms
- Rate limiting, file virus scanning, monitoring and alerting on failure rate and cost
