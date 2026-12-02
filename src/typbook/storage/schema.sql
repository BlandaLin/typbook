CREATE TABLE IF NOT EXISTS books (
    id TEXT PRIMARY KEY NOT NULL,
    title TEXT NOT NULL,
    author TEXT NOT NULL DEFAULT '',
    source_path TEXT NOT NULL DEFAULT '',
    source_sha256 TEXT NOT NULL DEFAULT '',
    source_type TEXT NOT NULL DEFAULT 'native_pdf' CHECK (source_type IN ('native_pdf','ocr','markdown','epub','docx')),
    approved_title TEXT NOT NULL,
    source_language TEXT NOT NULL,
    target_language TEXT NOT NULL,
    brief_prepared INTEGER NOT NULL DEFAULT 0 CHECK (brief_prepared IN (0,1)),
    ocr_ingest_sha256 TEXT NOT NULL DEFAULT '',
    profile TEXT NOT NULL CHECK (json_valid(profile))
);
CREATE UNIQUE INDEX IF NOT EXISTS books_source_sha ON books(source_sha256) WHERE source_sha256 <> '';

CREATE TABLE IF NOT EXISTS assets (
    book_id TEXT NOT NULL REFERENCES books(id) ON DELETE CASCADE,
    sha256 TEXT NOT NULL,
    mime_type TEXT NOT NULL,
    width INTEGER NOT NULL CHECK (width > 0),
    height INTEGER NOT NULL CHECK (height > 0),
    data BLOB NOT NULL CHECK (typeof(data) = 'blob' AND length(data) > 0),
    source_page INTEGER CHECK (source_page > 0),
    bbox_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(bbox_json)),
    PRIMARY KEY (book_id, sha256)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS chapters (
    id TEXT PRIMARY KEY NOT NULL,
    book_id TEXT NOT NULL REFERENCES books(id) ON DELETE CASCADE,
    position INTEGER NOT NULL CHECK (position >= 0),
    title TEXT NOT NULL,
    title_tgt TEXT NOT NULL DEFAULT '',
    summary TEXT NOT NULL,
    UNIQUE (book_id, position)
);

CREATE TABLE IF NOT EXISTS paragraphs (
    id TEXT PRIMARY KEY NOT NULL,
    chapter_id TEXT NOT NULL REFERENCES chapters(id) ON DELETE CASCADE,
    position INTEGER NOT NULL CHECK (position >= 0),
    source_text TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('heading_1','heading_2','heading_3','heading_4',
        'body','blockquote','caption','footnote','endnote','inset','reference','divider',
        'figure','table','verse','verbatim','callout')),
    page_start INTEGER CHECK (page_start > 0),
    page_end INTEGER CHECK (page_end > 0 AND page_end >= page_start),
    bboxes_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(bboxes_json)),
    note_refs_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(note_refs_json)),
    asset_sha256 TEXT,
    meta_json TEXT CHECK (meta_json IS NULL OR json_valid(meta_json)),
    continues_from_prev INTEGER NOT NULL DEFAULT 0 CHECK (continues_from_prev IN (0,1)),
    batch_id TEXT,
    text_draft TEXT NOT NULL DEFAULT '',
    text_polished TEXT NOT NULL DEFAULT '',
    text_final TEXT NOT NULL DEFAULT '',
    error_message TEXT NOT NULL DEFAULT '',
    translation TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('pending','drafted','polished','failed','skipped')),
    preset TEXT NOT NULL CHECK (preset IN ('eco','balanced','literary')),
    CHECK (status NOT IN ('drafted','polished') OR length(trim(translation)) > 0),
    UNIQUE (chapter_id, position)
);
CREATE INDEX IF NOT EXISTS paragraphs_chapter_status ON paragraphs(chapter_id, status);

CREATE TABLE IF NOT EXISTS glossary_terms (
    id TEXT PRIMARY KEY NOT NULL,
    book_id TEXT NOT NULL REFERENCES books(id) ON DELETE CASCADE,
    term_src TEXT NOT NULL,
    term_tgt TEXT NOT NULL,
    sort_key TEXT NOT NULL,
    approved INTEGER NOT NULL CHECK (approved IN (0,1)),
    local_context TEXT NOT NULL,
    category TEXT NOT NULL DEFAULT '',
    note TEXT NOT NULL DEFAULT '',
    UNIQUE (book_id, term_src, local_context)
);
CREATE INDEX IF NOT EXISTS glossary_approved ON glossary_terms(book_id, approved, sort_key, term_src);

CREATE TABLE IF NOT EXISTS translation_runs (
    id TEXT PRIMARY KEY NOT NULL,
    book_id TEXT NOT NULL REFERENCES books(id) ON DELETE CASCADE,
    stage TEXT NOT NULL CHECK (stage IN ('glossary','summary','draft','polish')),
    model TEXT NOT NULL,
    unpriced_model TEXT,
    preset TEXT NOT NULL CHECK (preset IN ('eco','balanced','literary')),
    input_cache_hit_tokens INTEGER NOT NULL CHECK (input_cache_hit_tokens >= 0),
    input_cache_miss_tokens INTEGER NOT NULL CHECK (input_cache_miss_tokens >= 0),
    input_cache_write_tokens INTEGER NOT NULL DEFAULT 0 CHECK (input_cache_write_tokens >= 0),
    output_tokens INTEGER NOT NULL CHECK (output_tokens >= 0),
    reasoning_tokens INTEGER NOT NULL DEFAULT 0 CHECK (reasoning_tokens >= 0),
    cost_nanousd INTEGER NOT NULL CHECK (cost_nanousd >= 0),
    book_prefix_sha256 TEXT,
    chapter_prefix_sha256 TEXT
);
CREATE INDEX IF NOT EXISTS runs_book ON translation_runs(book_id);

CREATE TABLE IF NOT EXISTS clean_audit_logs (
    id TEXT PRIMARY KEY NOT NULL,
    book_id TEXT NOT NULL REFERENCES books(id) ON DELETE CASCADE,
    rule TEXT NOT NULL,
    before_text TEXT NOT NULL,
    after_text TEXT NOT NULL,
    evidence_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(evidence_json)),
    page INTEGER CHECK (page > 0)
);
CREATE INDEX IF NOT EXISTS audit_book ON clean_audit_logs(book_id);

CREATE TABLE IF NOT EXISTS ocr_pages (
    id TEXT PRIMARY KEY NOT NULL,
    book_id TEXT NOT NULL REFERENCES books(id) ON DELETE CASCADE,
    page_num INTEGER NOT NULL CHECK (page_num > 0),
    image_sha256 TEXT NOT NULL DEFAULT '',
    raw_markdown TEXT NOT NULL DEFAULT '',
    cleaned_markdown TEXT NOT NULL DEFAULT '',
    asset_markdown TEXT,
    status TEXT NOT NULL CHECK (status IN ('pending','done','failed')),
    model TEXT NOT NULL DEFAULT '',
    input_tokens INTEGER NOT NULL DEFAULT 0 CHECK (input_tokens >= 0),
    output_tokens INTEGER NOT NULL DEFAULT 0 CHECK (output_tokens >= 0),
    cost_nanousd INTEGER NOT NULL DEFAULT 0 CHECK (cost_nanousd >= 0),
    error_message TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    UNIQUE (book_id, page_num)
);
CREATE INDEX IF NOT EXISTS ocr_pages_book_status_page ON ocr_pages(book_id, status, page_num);
