-- 006_evidence_snippets.sql: Reusable, content-hashed, cross-OS evidence snippets

CREATE TABLE IF NOT EXISTS evidence_snippets (
    id TEXT PRIMARY KEY,
    workspace_id TEXT NOT NULL REFERENCES workspaces(workspace_id) ON DELETE CASCADE,
    author TEXT NOT NULL,
    kind TEXT NOT NULL,
    title TEXT NOT NULL,
    content TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    byte_size INTEGER NOT NULL,
    line_count INTEGER NOT NULL,
    command TEXT,
    exit_code INTEGER,
    file_refs_json TEXT NOT NULL DEFAULT '[]',
    tags_json TEXT NOT NULL DEFAULT '[]',
    source_os TEXT,
    machine_label TEXT,
    thread_id TEXT,
    review_request_id TEXT,
    task_id TEXT,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_evidence_workspace_created
    ON evidence_snippets(workspace_id, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_evidence_workspace_sha
    ON evidence_snippets(workspace_id, sha256);

CREATE INDEX IF NOT EXISTS idx_evidence_workspace_kind
    ON evidence_snippets(workspace_id, kind);
