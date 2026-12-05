-- offset を進めたが処理できなかった update。本文と識別子以外の個人情報は残さない。
CREATE TABLE failed_updates (
  update_id     INTEGER PRIMARY KEY,
  update_kind   TEXT    NOT NULL CHECK (update_kind IN ('callback_query', 'message', 'other')),
  error_class   TEXT    NOT NULL,
  failure_path  TEXT    NOT NULL CHECK (failure_path IN ('permanent', 'quarantined')),
  failed_at     TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
  notified_at   TEXT
) STRICT;

CREATE INDEX ix_failed_updates_pending ON failed_updates (notified_at, failed_at);
