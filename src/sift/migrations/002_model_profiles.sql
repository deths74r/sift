-- 002_model_profiles.sql: Local model catalog and persistent capability profiles

CREATE TABLE IF NOT EXISTS model_profiles (
    provider TEXT NOT NULL,
    model_id TEXT NOT NULL,
    display_name TEXT NOT NULL,
    section TEXT NOT NULL DEFAULT 'main',
    description TEXT NOT NULL DEFAULT '',
    aliases_json TEXT NOT NULL DEFAULT '[]',
    supported_efforts_json TEXT NOT NULL DEFAULT '[]',
    default_effort TEXT,
    context_window INTEGER,
    max_output_tokens INTEGER,
    is_user_default INTEGER NOT NULL DEFAULT 0,
    is_available INTEGER NOT NULL DEFAULT 1,
    raw_metadata_json TEXT NOT NULL DEFAULT '{}',
    profile_summary TEXT,
    strengths_json TEXT NOT NULL DEFAULT '[]',
    weaknesses_json TEXT NOT NULL DEFAULT '[]',
    recommended_tasks_json TEXT NOT NULL DEFAULT '[]',
    speed_tier TEXT,
    cost_tier TEXT,
    effort_by_task_json TEXT NOT NULL DEFAULT '{}',
    source_urls_json TEXT NOT NULL DEFAULT '[]',
    profiled_at TEXT,
    profiled_by TEXT,
    last_synced_at TEXT,
    PRIMARY KEY (provider, model_id)
);
CREATE INDEX IF NOT EXISTS idx_model_profiles_provider_avail
    ON model_profiles(provider, is_available, section);
