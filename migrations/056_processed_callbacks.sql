-- 複数行の操作を含む callback の再配達を、記帳と同じ transaction で判定する。
CREATE TABLE processed_callbacks (
    callback_id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    processed_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
) STRICT;
CREATE INDEX ix_processed_callbacks_processed_at ON processed_callbacks(processed_at);
