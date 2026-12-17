-- Certificate Intelligence schema (SQLite 3.37+).
-- STRICT tables enforce column types. SQLite has no DATE type, so dates are stored as
-- ISO-8601 TEXT ('YYYY-MM-DD'), enforced by CHECK constraints. ISO strings sort and compare
-- correctly, so indexes and range filters work on them exactly like a DATE column.

-- One row per real-world certificate (deduplicated).
CREATE TABLE IF NOT EXISTS certificates (
    id                      INTEGER PRIMARY KEY,
    certificate_type        TEXT    NOT NULL,
    subject_type            TEXT    NOT NULL CHECK (subject_type IN ('Person', 'Ship')),
    holder_name             TEXT,
    ship_name               TEXT,
    -- holder_name or ship_name, whichever applies: one column to search and sort on.
    subject_name            TEXT    NOT NULL,
    certificate_number      TEXT    NOT NULL,
    certificate_number_norm TEXT    NOT NULL,   -- upper-case, letters and digits only
    issuing_authority       TEXT,
    issuing_authority_norm  TEXT    NOT NULL DEFAULT '',
    issue_date              TEXT CHECK (issue_date  IS NULL OR issue_date  GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'),
    expiry_date             TEXT CHECK (expiry_date IS NULL OR expiry_date GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'),
    confidence              REAL CHECK (confidence IS NULL OR (confidence >= 0 AND confidence <= 1)),
    notes                   TEXT,
    source_upload_id        INTEGER,            -- upload that last set these fields
    created_at              TEXT    NOT NULL DEFAULT (datetime('now')),
    updated_at              TEXT    NOT NULL DEFAULT (datetime('now')),
    CHECK ((subject_type = 'Person' AND holder_name IS NOT NULL)
        OR (subject_type = 'Ship'   AND ship_name   IS NOT NULL))
) STRICT;

-- The "status" (Valid / Expiring / Expired / No expiry) is deliberately NOT stored: it changes
-- every day. It is calculated at query time from expiry_date, and a status filter becomes an
-- expiry_date range, which uses idx_cert_expiry below.

-- Same certificate uploaded twice (even as a different file) -> one record. Also serves
-- exact look-ups by certificate number.
CREATE UNIQUE INDEX IF NOT EXISTS ux_cert_number_authority
    ON certificates (certificate_number_norm, issuing_authority_norm);

-- Sort by expiry, expiry date-range filter, status filter.
CREATE INDEX IF NOT EXISTS idx_cert_expiry      ON certificates (expiry_date);
-- Filter by type + sort/filter by expiry; also makes the type list (GROUP BY) a covering scan.
CREATE INDEX IF NOT EXISTS idx_cert_type_expiry ON certificates (certificate_type, expiry_date);
-- Sort by name / issue date.
CREATE INDEX IF NOT EXISTS idx_cert_subject     ON certificates (subject_name COLLATE NOCASE);
CREATE INDEX IF NOT EXISTS idx_cert_issue       ON certificates (issue_date);

-- Partial-match search ("mehta", "04417") on name and certificate number.
-- LIKE '%term%' cannot use a B-tree index; a trigram full-text index can.
CREATE VIRTUAL TABLE IF NOT EXISTS certificates_fts USING fts5(
    subject_name,
    certificate_number,
    content='certificates',
    content_rowid='id',
    tokenize='trigram'
);

-- Keep the full-text index in sync with the table.
CREATE TRIGGER IF NOT EXISTS certificates_ai AFTER INSERT ON certificates BEGIN
    INSERT INTO certificates_fts (rowid, subject_name, certificate_number)
    VALUES (new.id, new.subject_name, new.certificate_number);
END;
CREATE TRIGGER IF NOT EXISTS certificates_ad AFTER DELETE ON certificates BEGIN
    INSERT INTO certificates_fts (certificates_fts, rowid, subject_name, certificate_number)
    VALUES ('delete', old.id, old.subject_name, old.certificate_number);
END;
CREATE TRIGGER IF NOT EXISTS certificates_au AFTER UPDATE OF subject_name, certificate_number ON certificates BEGIN
    INSERT INTO certificates_fts (certificates_fts, rowid, subject_name, certificate_number)
    VALUES ('delete', old.id, old.subject_name, old.certificate_number);
    INSERT INTO certificates_fts (rowid, subject_name, certificate_number)
    VALUES (new.id, new.subject_name, new.certificate_number);
END;

-- One row per uploaded file (deduplicated by content hash).
CREATE TABLE IF NOT EXISTS uploads (
    id                INTEGER PRIMARY KEY,
    sha256            TEXT    NOT NULL UNIQUE,   -- same file again -> no new AI call
    original_filename TEXT    NOT NULL,
    mime_type         TEXT    NOT NULL,
    size_bytes        INTEGER NOT NULL,
    stored_path       TEXT    NOT NULL,          -- original file, relative to storage dir
    rendered_path     TEXT,                      -- resized JPEG actually sent to the AI
    input_kind        TEXT CHECK (input_kind IS NULL OR input_kind IN ('image', 'scanned_pdf', 'digital_pdf', 'tiff')),
    state             TEXT    NOT NULL DEFAULT 'queued'
                      CHECK (state IN ('queued', 'processing', 'done', 'failed', 'not_certificate')),
    message           TEXT,                      -- user-facing detail (error, "record updated", ...)
    certificate_id    INTEGER REFERENCES certificates (id) ON DELETE SET NULL,
    model_used        TEXT,
    escalated         INTEGER NOT NULL DEFAULT 0, -- 1 if the fallback model was needed
    ai_calls          INTEGER NOT NULL DEFAULT 0,
    prompt_tokens     INTEGER NOT NULL DEFAULT 0,
    completion_tokens INTEGER NOT NULL DEFAULT 0,
    cost_usd          REAL    NOT NULL DEFAULT 0,
    raw_response      TEXT,                      -- JSON: every AI attempt, raw text + usage
    duplicate_hits    INTEGER NOT NULL DEFAULT 0, -- times this exact file was re-uploaded (AI calls saved)
    created_at        TEXT    NOT NULL DEFAULT (datetime('now')),
    updated_at        TEXT    NOT NULL DEFAULT (datetime('now'))
) STRICT;

CREATE INDEX IF NOT EXISTS idx_uploads_certificate ON uploads (certificate_id);
CREATE INDEX IF NOT EXISTS idx_uploads_state       ON uploads (state);
