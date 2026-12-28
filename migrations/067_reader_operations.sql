-- GH#824: 外のアプリから受け取った操作の結果(設計 07 §11)。同じ id の操作が 2 度届いたら、もう一度
-- 実行せずに、ここに残した結果を返す。操作の書き込みと同じトランザクションで入れる。
-- 利用者の文は入れない。期限も無い(1 行が小さく、消すと、遅れて届いた同じ操作をもう一度実行する)。
--   operation_id    相手が付けた id(英数字と _ - の 64 字まで)
--   kind            操作の種類(app/reader_apply.py の一覧)
--   refused_reason  断った理由。受け付けたなら NULL
--   processed_at    処理した時刻(UTC)
CREATE TABLE reader_operations (
  operation_id   TEXT PRIMARY KEY,
  kind           TEXT NOT NULL,
  refused_reason TEXT,
  processed_at   TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
) STRICT;
