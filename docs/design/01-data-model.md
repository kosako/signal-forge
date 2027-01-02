# 設計 01: データモデル(SQLite 正本)

ステータス: v1(2026-07-05)/ 上位文書: [../PROPOSAL.md](../PROPOSAL.md)(齟齬時は PROPOSAL が優先)/ 対象読者: 実装者(本人)

## 1. 前提と共通規約

- DB は SQLite 単一ファイル(`~/.local/share/intel/intel.db` を既定、config.toml で変更可)。ORM は使わず `sqlite3` + 薄いリポジトリ層。
- DB の置き場は 0700、DB 本体と `-wal`・`-shm`、migration 前の `.bak`・`.bak.retry` は 0600 にする。既存の置き場とファイルも接続時に権限を絞る。
- **全テーブル STRICT**。理由: 型の暗黙変換によるサイレント破損を防ぐ(SQLite 3.37+ 必須。Python 3.12 同梱で充足)。
- 接続時 PRAGMA(全プロセス共通、`app/db.py` の接続ファクトリで一元設定):
  - `journal_mode=WAL` / `busy_timeout=5000` / `foreign_keys=ON` / `synchronous=NORMAL`
  - 理由: 朝バッチと受信デーモンの**2プロセスが同一 DB に並行書き込み**するため、WAL + busy_timeout が必須。
- 時刻の規約: **時刻を表す列は UTC の ISO 8601 TEXT**(`YYYY-MM-DDTHH:MM:SSZ`、`strftime('%Y-%m-%dT%H:%M:%SZ','now')`)。**暦日を表す列(`digest_date` / `signal_date` / `weekly_questions.week_date` / `dig_results.dig_date`)は JST の `YYYY-MM-DD`**。`week_date` は問いを作った日曜(migration 044)、`dig_date` は深掘り候補を選んだ日(migration 049)。理由: KPI や日次処理の「日」は生活時間(JST)で判定するが、時刻の比較・演算は UTC で行うため役割で分ける。
- JSON を持つ TEXT 列は `json_valid()` CHECK を付ける。理由: 壊れた JSON の混入を書き込み時点で弾く。

## 2. ER 図(text)

```text
sources 1 ──< collect_runs                     (コスト・実行ログ)
sources 1 ──< items ──1 documents              (本文キャッシュ、TTL付き)
                │ ├──< analyses                (LLM分析。再分析で複数行)
                │ ├──< signals                 (kind='reaction'/'followup_dig' は item_id 必須)
                │ ├──< item_notes              (感想 = Telegram リプライと外のアプリ。恒久保存。GH#92・#829)
                │ ├──1 dig_queue               (深掘りキュー。GH#104)
                │ ├──< dig_results ──< dig_questions (深掘りの実行結果 / カードへの質問と返事。GH#105・#126)
                │ ├──< item_translations       (記事の和訳の依頼と結果。GH#719)
                │ ├──< reply_targets           (和訳・📖 詳しく・追い掛けの message_id。リプライの帰属用。GH#841・#844)
                │ ├──1 item_keeps              (⭐ 保存版にした記事。GH#757)
                │ ├──1 item_skips              (外のアプリで見送った記事。GH#825)
                │ └── dup_of_item_id ──> items (自己参照: 24h dedup の親)
signals(kind='survey_*') … item_id NULL(日単位の回答)
x_signals ──> items(item_id NULL 可)          (X の興味シグナル。🔖 だけ items に紐付く。GH#58・#99)
x_signal_cursors / x_signal_runs               (シグナル取込のカーソル / 読取の実行ログ)
dig_backlog_messages                           (未消化一覧の message_id 台帳。GH#104)
dig_backlog_replies                            (未消化一覧へのリプライの受信の冪等キー。GH#335)
read_confirm_messages                          (週 1 回の読んだのまとめ確認の message_id と載せた item。GH#399)
dig_dismissals                                 (深掘りカードと夜の一覧の行の 👎 不要で未消化一覧から外した item。GH#403 / GH#409)
processed_callbacks                            (処理済み callback の id。GH#654)
reader_operations                              (外のアプリから受け取った操作の id と結果。GH#824)
dig_discussions ──> dig_results                (深掘りカードの 💬 話す で開いた議論。GH#407)
digests ──(item_ids JSON)──> items             (結合表なし。json_each で展開)
digests 1 ──< digest_messages >── items        (送信済み Telegram message_id。部分再送・リプライの帰属用)
digests 1 ──< news_choices                     (ニュースの出来事の振り分け。GH#825)
digests 1 ──< digest_notes                     (日次感想 = ヘッダと、行き先の決まらないリプライ。GH#96・#844)
telegram_state                                 (getUpdates offset 等の単一行KV)
failed_updates                                (処理できなかった update の通知台帳。migration 051)
budget_cuts ──> sources(source_id NULL 可)     (段の上限・通算期限で打ち切った記録。GH#340・#522)
short_url_resolutions                          (短縮 URL の解決の結果。collect の既知の判定用。GH#340)
schema_migrations                              (マイグレーション台帳。ランナーが管理)
```

digests↔items に KPI 用の結合表を作らない理由: 参照は表示と手動 KPI 集計のみで、`json_each(digests.item_ids)` で足りる(結合表はフェーズ2の拡張点)。`digest_messages` は KPI 用でなく配信の部分再送判定の台帳(設計 04 §2)。記事が実際に届いたかの記録として、分析の既知判定の履歴(設計 03 §3.2。GH#177)の基準にも使う。感想のリプライの帰属(設計 04 §5)と感想の投影先の解決(04 §7)にも使うので、`--force` の置換では行を消さず、`superseded_at`(migration 024)に置換の時刻を入れて前の世代として残す。部分再送の判定と一意の制約は今の世代(`superseded_at IS NULL`)の行だけで見て、リプライの帰属・感想の投影・既知判定の履歴は前の世代の行も含めて見る(前の世代のメッセージも届いたことは変わらないため。GH#190)。`news_json`(migration 037。GH#415 の 4 本目)は、出来事の調査のボタン(🔎 N)を付けて送ったヘッダの行にだけ、送ったときの `digests.trend_json` を写して残す(ボタンの N はこの写しの何件目かで読む。`--force` で trend_json が変わっても、押したメッセージの出来事を調べる。前の世代の行も写しを残す。設計 04 §2・§3)。ボタンを付けないヘッダと記事の行は NULL。`focus_json`(migration 041。GH#433 の 3 本目)も同じく、今の重点を外すボタンを付けて送ったヘッダの行にだけ、送ったときの `digests.focus_json` を写して残す(ボタンの N はこの写しの何番目かで読む。設計 04 §2・§3)。

## 3. DDL(初期スキーマ。migrations/001_init.sql + 002・005・006・019・021・024 の追加)

`failed_updates`(migration 051)は処理できなかった update を 1 件 1 行で残す。`update_id` を主キーとし、操作の種類(`callback_query` / `message` / `other`。`edited_message` は `message` に含める)、例外の class 名、失敗経路(`permanent` / `quarantined`)、失敗時刻(UTC)、通知時刻(UTC、未通知は NULL)だけを持つ。update の本文、例外の message、chat_id、user_id、URL は持たない。通知済みの行も削除しない。

ここに載せるのは初期の表と、002(analyses.title_ja)・005(item_notes)・006(digest_notes)・019(感想の受信の冪等キー)・021(analyses.extraction_failed)・024(digest_messages.superseded_at)・043(analyses.source_language)の追加まで。それより後の追加(collect_runs.requested・x_signals 系・digests の列・dig_* の表・sources.moved_url・budget_cuts・short_url_resolutions・focus_topics と focus_evidence・focus_matches・weekly_questions 系)は §3 末尾・§7・§8・設計 02 §3・設計 03 §4.1・§4.2 と `migrations/` を正とする。

```sql
CREATE TABLE sources (
  id              INTEGER PRIMARY KEY,
  type            TEXT    NOT NULL CHECK (type IN ('x','rss','manual')),
  name            TEXT    NOT NULL UNIQUE,
  config          TEXT    CHECK (config IS NULL OR json_valid(config)),   -- feed URL 等
  cursor          TEXT    CHECK (cursor IS NULL OR json_valid(cursor)),   -- since_id / etag / modified
  enabled         INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0,1)),
  last_success_at TEXT,
  last_error_at   TEXT,
  last_error      TEXT,
  consecutive_failures INTEGER NOT NULL DEFAULT 0,  -- collect 成功で 0 リセット、失敗で +1(死活閾値の判定材料。設計 02)
  created_at      TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
) STRICT;

CREATE TABLE items (
  id             INTEGER PRIMARY KEY,
  source_id      INTEGER NOT NULL REFERENCES sources(id),
  external_id    TEXT,                    -- X: tweet id / RSS: entry guid / manual: NULL
  url            TEXT    NOT NULL,        -- 取得時の生URL(表示・再訪用)
  canonical_url  TEXT    NOT NULL,        -- §4 の規則で正規化。配信・ノートにはこちらのみ使う
  title          TEXT,
  author         TEXT,                    -- X のホームTL・検索は NULL(expansions を送らない。設計 02 §2。GH#386)
  published_at   TEXT,
  fetched_at     TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
  raw_payload    TEXT    CHECK (raw_payload IS NULL OR json_valid(raw_payload)),
                                           -- JSON 形・サイズ上限・purge は §6 参照

  content_hash   TEXT    NOT NULL,        -- §5 の規則
  status         TEXT    NOT NULL DEFAULT 'new'
                 CHECK (status IN ('new','skipped','analyzed','digested','duplicate','error')),
  skip_reason    TEXT,                     -- status='skipped' 時のみ。事前選別の規則名(設計 03 §2)。合成値を status に入れない
  dup_of_item_id INTEGER REFERENCES items(id)
) STRICT;
CREATE UNIQUE INDEX ux_items_canonical ON items(canonical_url);
CREATE UNIQUE INDEX ux_items_src_ext   ON items(source_id, external_id)
  WHERE external_id IS NOT NULL;
CREATE INDEX ix_items_hash_time ON items(content_hash, fetched_at);  -- 24h dedup 走査用
CREATE INDEX ix_items_status    ON items(status);

CREATE TABLE documents (
  id                INTEGER PRIMARY KEY,
  item_id           INTEGER NOT NULL UNIQUE REFERENCES items(id) ON DELETE CASCADE,
  extracted_text    TEXT,
  language          TEXT,                    -- 本文抽出では書かない(NULL)。深掘りは NULL なら本文から判定する(設計 06 §5.2・GH#173)。配信に出す元の言語は analyses.source_language(GH#439)
  extraction_status TEXT NOT NULL CHECK (extraction_status IN ('ok','partial','failed')),
  extraction_error  TEXT,                    -- 本文を読めなかった・ページを取りに行かなかった理由。partial の行にも残る(設計 03 §2・GH#729)
  extracted_at      TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
  expires_at        TEXT NOT NULL            -- §6: 挿入時に TTL から確定
) STRICT;
CREATE INDEX ix_documents_expires ON documents(expires_at);

CREATE TABLE analyses (
  id                    INTEGER PRIMARY KEY,
  item_id               INTEGER NOT NULL REFERENCES items(id),
  run_id                TEXT,               -- 朝バッチの ULID(設計 05 §3。ログ⇔DB 突合用)
  summary               TEXT    NOT NULL,   -- 日本語要約(恒久保存の正本)
  category              TEXT    NOT NULL,   -- 主カテゴリ1つ。週次ピボット(ソース別・カテゴリ別 👍∨🔖率)用
  topic                 TEXT,               -- 重複判定用の正規化トピックラベル(設計 03 §3.3。degraded 時は NULL 可)
  relevance_score       REAL    NOT NULL CHECK (relevance_score BETWEEN 0 AND 100),
  novelty               TEXT    NOT NULL CHECK (novelty IN ('new','update','known')),  -- 設計 03 §3.3 の enum をそのまま保存
  negative_labels       TEXT    NOT NULL DEFAULT '[]' CHECK (json_valid(negative_labels)),  -- 03 の negative 配列。ペナルティ計算は ranking/
  total_score           REAL    CHECK (total_score IS NULL OR total_score BETWEEN 0 AND 100),
                                            -- 生産者は app/ranking/(式 v1、設計 03 §6)。analyze 段の INSERT 時は NULL、
                                            -- digest 直前に決定的に算出して UPDATE で書き戻す
  recommendation_reason TEXT    NOT NULL,   -- 推薦理由(PROPOSAL の必須出力)
  implication           TEXT    NOT NULL,   -- 「自分への示唆」(同上)
  degraded              INTEGER NOT NULL DEFAULT 0 CHECK (degraded IN (0,1)),  -- LLM の失敗でタイトルのみ記録
  engine                TEXT    NOT NULL CHECK (engine IN ('codex-cli','claude-cli','anthropic-api')),
  model                 TEXT    NOT NULL,   -- 答えたモデル。表示を読めなければ指定した名前、指定も無ければ 'engine-default'。
                                            -- 答えが無ければ 'none'(03 §5)
  prompt_version        TEXT    NOT NULL,   -- prompts/ のファイル名に対応(例 'analyze-v002')
  input_hash            TEXT    NOT NULL,   -- 実際にLLMへ渡した入力の sha256
  input_tokens          INTEGER,
  output_tokens         INTEGER,
  estimated_cost_usd    REAL    NOT NULL DEFAULT 0,  -- サブスク枠実行時は 0
  analyzed_at           TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
  title_ja              TEXT,                         -- 日本語見出し(002 で追加のため末尾列。
                                                      -- NULL = v001 世代 / degraded。表示側は
                                                      -- title_ja 優先・無ければ items.title)
  extraction_failed     INTEGER NOT NULL DEFAULT 0 CHECK (extraction_failed IN (0,1)),
                                                      -- 021(GH#240・GH#729)。1 = 記事のページの本文を
                                                      -- 読めず、見出しとフィードの説明文(あれば)だけを
                                                      -- LLM に渡した(degraded とは別。設計 03 §2)。
                                                      -- 021 より前の行は 0
  source_language       TEXT CHECK (source_language IN ('ja','en','zh','ko','other'))
                                                      -- 043(GH#439)。元の記事の言語。分析の時に
                                                      -- 本文(無ければ見出し)からコードで決める
                                                      -- (設計 03 §3.3)。NULL = 決められなかった・
                                                      -- 043 より前の行
) STRICT;
CREATE UNIQUE INDEX ux_analyses_idem ON analyses(item_id, prompt_version, input_hash);
CREATE INDEX ix_analyses_item ON analyses(item_id, analyzed_at);

CREATE TABLE signals (
  id          INTEGER PRIMARY KEY,
  kind        TEXT    NOT NULL CHECK (kind IN
                ('reaction','survey_patrol','survey_read_min','followup_dig')),
  item_id     INTEGER REFERENCES items(id),
  value       TEXT    NOT NULL,
  signal_date TEXT    NOT NULL,             -- JST 'YYYY-MM-DD'。§7 の帰属規則
  created_at  TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
  CHECK ((kind IN ('reaction','followup_dig')) = (item_id IS NOT NULL)),
  CHECK (kind <> 'reaction'      OR value IN ('useful','dig','known','noise')),
  CHECK (kind <> 'survey_patrol' OR value IN ('yes','no')),
  CHECK (kind <> 'followup_dig'  OR value IN ('yes','no'))
) STRICT;
CREATE INDEX ix_signals_item      ON signals(item_id);
CREATE INDEX ix_signals_kind_date ON signals(kind, signal_date);

CREATE TABLE digests (
  id              INTEGER PRIMARY KEY,
  digest_date     TEXT    NOT NULL UNIQUE,  -- JST。1日1件
  run_id          TEXT,                     -- 朝バッチの ULID(設計 05 §3)
  generated_at    TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
  status          TEXT    NOT NULL DEFAULT 'ok' CHECK (status IN ('ok','degraded')),
  markdown        TEXT    NOT NULL,
  item_ids        TEXT    NOT NULL CHECK (json_valid(item_ids)),  -- 配信順の items.id 配列
  item_count      INTEGER NOT NULL,
  delivery_status TEXT    NOT NULL DEFAULT 'pending'
                  CHECK (delivery_status IN ('pending','sent','failed')),
  sent_at         TEXT
) STRICT;

CREATE TABLE collect_runs (
  id                 INTEGER PRIMARY KEY,
  source_id          INTEGER NOT NULL REFERENCES sources(id),
  started_at         TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
  finished_at        TEXT,
  status             TEXT    NOT NULL DEFAULT 'running'
                     CHECK (status IN ('running','ok','error')),
  items_fetched      INTEGER NOT NULL DEFAULT 0,
  api_reads          INTEGER NOT NULL DEFAULT 0,   -- X の課金対象読み取り件数
  estimated_cost_usd REAL    NOT NULL DEFAULT 0,   -- api_reads × Day 0 実測単価
  error              TEXT
) STRICT;
CREATE INDEX ix_collect_runs_src ON collect_runs(source_id, started_at);

-- Telegram 受信デーモンの状態(getUpdates offset 等)。単一行 KV
CREATE TABLE telegram_state (
  key        TEXT NOT NULL PRIMARY KEY,     -- 例 'getupdates_offset'
  value      TEXT NOT NULL,
  updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
) STRICT;

-- 配信済み Telegram メッセージの台帳(送信途中失敗時の部分再送用。設計 04 §2)
-- superseded_at(migration 024。GH#190)= --force の置換で前の世代になった時刻。NULL = 今の世代。
-- 置換は行を消さずにこの列を入れる(Telegram に残る置換の前のメッセージへのリプライの帰属と、
-- 再選抜で外れた記事の感想の投影に使う。設計 04 §2・§5・§7)。024 より前の行は NULL。
CREATE TABLE digest_messages (
  id            INTEGER PRIMARY KEY,
  digest_id     INTEGER NOT NULL REFERENCES digests(id),
  item_id       INTEGER REFERENCES items(id),  -- NULL = ヘッダメッセージ
  message_id    INTEGER NOT NULL,              -- Telegram の message_id
  sent_at       TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
  superseded_at TEXT                           -- migration 024
) STRICT;
-- SQLite の UNIQUE index は NULL 同士を別値として扱うため、ヘッダ行(item_id IS NULL)は
-- 複合 UNIQUE では一意にならず重複挿入できてしまう。部分 UNIQUE index 2本で担保する
-- (message_kind 列の追加案より、列と挿入コードの変更が不要な index 2本の方がシンプル)。
-- 一意にするのは今の世代の中だけ(migration 024 で superseded_at IS NULL を条件に足した。
-- 置換の後の配信が、前の世代と同じヘッダ・記事を記帳できるように)。
CREATE UNIQUE INDEX ux_digest_messages_item   ON digest_messages(digest_id, item_id)
  WHERE item_id IS NOT NULL AND superseded_at IS NULL;
CREATE UNIQUE INDEX ux_digest_messages_header ON digest_messages(digest_id)
  WHERE item_id IS NULL AND superseded_at IS NULL;

-- 感想(Telegram 配信の記事メッセージへのリプライ。GH#92 / migration 005)。
-- 「その場で書いた自分の take」= 知見の種(ADR 0003)。自分の文章のため Issue #2
-- (X 本文の TTL 制約)の対象外で恒久保存する。正本は本テーブル、Obsidian の item ノート
-- (GENERATED 領域「## 感想」節)は DB の純関数として投影。KPI には接続しない
-- (reaction を自動記帳しない = 測定定義の汚染防止)。
-- chat_id・message_id(migration 019。GH#193)= 感想を書いたリプライの chat と message_id。
-- 組で UNIQUE にし、poller は INSERT … ON CONFLICT DO NOTHING で記帳する(記帳と処理済みの
-- 判定を同じ 1 文で確定する)。記帳の後、offset を保存する前に止まって同じ update が
-- 再配達されても、同じ感想を 2 行にしない(設計 04 §1)。019 より前の行は NULL。
CREATE TABLE item_notes (
  id          INTEGER PRIMARY KEY,
  item_id     INTEGER NOT NULL REFERENCES items(id),
  note        TEXT    NOT NULL,
  created_at  TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
  exported_at TEXT,                         -- Obsidian へ反映済みか(NULL = 未反映)
  chat_id     INTEGER,                      -- migration 019
  message_id  INTEGER                       -- migration 019
) STRICT;
CREATE INDEX ix_item_notes_item ON item_notes(item_id);
CREATE INDEX ix_item_notes_pending ON item_notes(item_id) WHERE exported_at IS NULL;
CREATE UNIQUE INDEX ux_item_notes_message ON item_notes(chat_id, message_id);

-- 日次感想(ダイジェストのヘッダメッセージへのリプライ。GH#96 / migration 006)。
-- item_notes の相似形。正本は本テーブル、Obsidian の Daily ノート(GENERATED 領域
-- 「## 感想」節)は DB の純関数として投影。KPI・シグナル未接続(活用は後決め)。
-- chat_id・message_id は item_notes と同じ受信の冪等キー(migration 019。GH#193)。
CREATE TABLE digest_notes (
  id          INTEGER PRIMARY KEY,
  digest_id   INTEGER NOT NULL REFERENCES digests(id),
  note        TEXT    NOT NULL,
  created_at  TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
  exported_at TEXT,                         -- Obsidian へ反映済みか(NULL = 未反映)
  chat_id     INTEGER,                      -- migration 019
  message_id  INTEGER                       -- migration 019
) STRICT;
CREATE INDEX ix_digest_notes_digest ON digest_notes(digest_id);
CREATE INDEX ix_digest_notes_pending ON digest_notes(digest_id) WHERE exported_at IS NULL;
CREATE UNIQUE INDEX ux_digest_notes_message ON digest_notes(chat_id, message_id);

-- manual ソースは1行固定(手動URL投入の親)
INSERT INTO sources (type, name) VALUES ('manual', 'manual');
```

共通語彙6テーブルに加える運用系テーブルは `collect_runs`(X 従量コストと doctor 月次見込みに必要な読み取り件数の時系列。`requested`(migration 065。GH#778)= 予定した読み取りをすべて要求して終わった実行なら 1)、`telegram_state`(getUpdates offset の永続化と、通知の送信済みなどの受信デーモンの状態)、`failed_updates`(処理できなかった update。migration 051)、`digest_messages`(部分再送の判定とリプライの帰属の台帳。GH#190)、`item_notes`(記事感想。GH#92 / migration 005)、`digest_notes`(日次感想。GH#96 / migration 006)、`dig_queue`(深掘りキュー。GH#104 / migration 009。§7 末尾)、`dig_backlog_messages`(未消化一覧のリプライ先台帳。同)、`dig_backlog_replies`(未消化一覧へのリプライの受信の冪等キー。GH#335 / migration 026。§7 末尾)、`read_confirm_messages`(週 1 回の読んだのまとめ確認の台帳。GH#399 / migration 030。§7 末尾)、`dig_dismissals`(深掘りカードと夜の一覧の行の 👎 不要の台帳。GH#403 / migration 031・GH#409 / migration 033。§7 末尾)、`dig_discussions`(深掘りカードの議論。GH#407 / migration 032。§7 末尾)、`dig_results`(深掘り実行結果の台帳。GH#105 / migration 010。§7 末尾)、`dig_review_calls`(深掘りのレビュー呼び出しの費用台帳。GH#474 / migration 050。§7 末尾)、`dig_questions`(深掘りカードへの質問と返事の台帳。GH#126 / migration 011。§7 末尾)、`x_signals`(X の興味シグナル)・`x_signal_cursors`(自 RT の取込の since_id カーソル。ブックマーク・いいねは既知の id に着いたら打ち切るのでカーソルを持たない)・`x_signal_runs`(シグナル取込の読取件数とコスト。GH#58 / migration 004。backfill の印は migration 023。§7)、`budget_cuts`(collect・extract の段の上限と、朝バッチの通算期限で打ち切り、残りを次の実行へ回した記録。1 回の打ち切り = 1 行。kind は `rss_items` / `collect_time` / `extract_time` / `collect_deadline` / `extract_deadline` / `analyze_deadline`。`deferred` は collect でソース数、extract・analyze で記事数。RSS のときのソースと朝バッチの run_id も持つ。週 1 回のソースの健康診断が直近 7 日を読む。GH#340・#522 / migration 028・052)、`short_url_resolutions`(collect が解決した短縮 URL と、その先の canonical_url。鍵はソースと記事の識別子(`guid:` + guid、無ければ `url:` + 元の URL。種別で名前空間を分け、URL と同じ文字列の guid の記事が guid の無い記事の結果を使わない)で、同じソースの同じ記事を次の実行で読み直すときだけ、解決し直さずに既知の判定と正規化に使う。新しい記事やほかのソースは同じ短縮 URL でも解決し直す(転送先が後で変わったとき、新しい記事を古い先との重複として捨てないため)。ほかのソースと同じ先の記事は保存で無視され、元の URL と記事の対応が items に残らないため。確定した正規化のエラー(解決先を分解できない等)は canonical_url を NULL で残し、次の実行は HTTP の前に error の行で取り込み済みと分かる。通信の失敗は一時的なので残さず、次の実行で解決し直す。§6 の削除ジョブが 30 日より前の行を消す。GH#340 / migration 028)、`llm_fallback_calls`(主のエンジンが失敗したときの予備の呼び出しの台帳。GH#156 / migration 018。§9)、`news_investigations`(出来事の調査の依頼と結果。GH#415・#596 / migration 035・055。§7 末尾)、`investigation_x_reads`(出来事の調査の X の反応の検索の費用の台帳。GH#415 / migration 036。§7 末尾)、`analysis_reviews`・`analysis_review_calls`(分析の確かめの台帳。GH#423 / migration 038。§7 末尾)、`focus_topics`・`focus_evidence`(今の重点の話題と、話題に振り分けたシグナル。GH#433 / migration 039。設計 03 §4.1)、`focus_matches`(今の重点に当たる記事。GH#433 / migration 042。§7 末尾)、`focus_x_slots`(今の重点で X の検索の枠を 1 本入れ替える案。GH#433 / migration 046。§7 末尾)、`weekly_questions`・`weekly_answers`・`weekly_question_notes`(週の仮説の問いと、ボタンの答えとリプライ。GH#440 / migration 044。§7 末尾)、`weekly_profile_proposals`(関心プロファイルに足す案。GH#440 / migration 045。§7 末尾)、`processed_callbacks`(callback の再配達の台帳。GH#654 / migration 056)、`item_translations`(記事の和訳の依頼と結果。GH#719 / migration 058。§7 末尾)、`reply_targets`(和訳と 📖 詳しくを送ったメッセージと記事の対応。GH#841 / migration 073。§7 末尾)、`item_keeps`(⭐ 保存版にした記事。GH#757 / migration 060。§7 末尾)、`withdrawals`(外のアプリへの取り下げの記録。GH#763 / migration 063。§6)の 38。認可拒否 update の記録はテーブル化せず poller.log への WARN 1行とする(設計 04 §6。1人運用で照会頻度がほぼゼロのデータにマイグレーションを増やさない)。

### items.status の状態遷移

| status | 意味 | 遷移契機(書き手) |
|---|---|---|
| `new` | 収集直後。手動URL投入も `new` | collect / 受信デーモン(manual)/ x_signals(ブックマークが合流した `skipped` の item を戻す。blocklist 以外の規則のときだけ。設計 02 §2・GH#176) |
| `skipped` | 事前選別で除外。規則名は `skip_reason` に記録 | analyze Stage 1(設計 03 §2) |
| `duplicate` | 24h 内容 dedup の子(§6)。以後の段の対象外 | collect(挿入直後) |
| `analyzed` | LLM 分析済み(degraded 含む) | analyze Stage 2 |
| `digested` | 当日ダイジェストに採用 | digest |
| `error` | scheme 不正 URL(§4)・処理不能 | 各段 |

## 4. canonical_url 正規化規則(u1)

正規化はコード内の定数ルール(バージョン `u1`)として実装し、**挿入前に1回だけ計算、以後不変**。理由: UNIQUE キーの遡及再計算は dedup 衝突と履歴断絶を生むため、ルール改定時は新規挿入分から適用し混在を許容する(`u1|` 等のプレフィックスは付けず、必要になったら列追加で対応)。

適用順:

0. **scheme allowlist(全ソース共通)**: scheme が `http` / `https` 以外の URL(`javascript:` 等)はアイテムごと reject(`status='error'`)。manual 投入経路だけでなく X・RSS 由来にも適用する。分解できない URL(IPv6 の括弧の不整合など。短縮 URL の解決の途中と解決先も同じ)も、正規化に渡ったアイテムは同じくアイテムごと reject し、同じソースの他のアイテムは保存する(GH#186)。host の無い URL(`https://`・`http:///a`・`https://?x=1` など。短縮 URL の解決先も同じ)も page を指さないので、同じくアイテムごと reject する。括弧で囲んだ host が IPv6 でない URL(`[v1.x]` など)も、括弧が外れて別の host と同じキーになるか、キーを分解し直せなくなるので reject する(GH#687)。短縮 URL の解決の途中で追えない転送先に当たったときも、同じくアイテムごと reject する(手順 1。GH#691)。RSS の記事リンクは正規化の前に feedparser が解決し、分解できないものは entry ごと取り込まない(error 行も残らない。設計 02 §3)。
1. 短縮 URL 展開: X は API の `entities.expanded_url` を使う(HTTP 不要)。RSS で `t.co` / `bit.ly` 等の既知短縮ドメインのみ 1 回 GET で最終 URL に解決(転送は各ホップの応答のヘッダで判定し、本文は読まない。転送先が本文の上限を超える PDF などでも解決できる。GH#328)。解決の失敗は、送り直しても同じかどうかで分ける(GH#691)。転送先が取りに行けない形なら、そのアイテムだけを reject し、同じソースの他のアイテムとカーソルは保存する。次の実行でも同じ結果になるからである。取りに行けない形は、host が無いか空・http/https でない・ポートが不正・httpx が URL として受けない・Location が無いか複数・転送が 5 回を超える、のどれか(設計 05 §8)。`https:/a` や `https:///a` は、scheme が元の URL と同じでも元の host を補わない(RFC 9110 §4.2.1)。通信や名前解決の失敗と、SSRF の検査で止めた転送先は、一時的でありうる。これらは今までどおりソースの失敗にし、次の実行で解決し直す。それ以外はリダイレクト解決しない。理由: 全 URL の解決はコストと失敗点を増やす。**例外: manual(Telegram 投入。plan #18)は展開しない** — 受信デーモンの外向き HTTP を Telegram API のみに保つ(SSRF 面と失敗点を増やさない)。短縮 URL の手動投入は collect 由来と canonical が割れて重複しうるが、頻度・実害とも小さく許容する。
2. scheme・host を小文字化。デフォルトポート(:80/:443)除去。scheme の書き換え(http→https)はしない。
3. `twitter.com` / `www.twitter.com` / `mobile.twitter.com` / `www.x.com` → `x.com` に統一。X ポストの canonical は `https://x.com/i/web/status/{id}` 形式で組み立てる。理由: screen_name 変更に対して不変。同じホストの集合を、ブックマークの外部リンクの判定で内部リンクとして除外する(設計 02 §2)。www つきは GH#232 からで、それより前の行は www つきの canonical のまま残る(遡及しない)。2026-12-26 の時点で、その形の行は本番の DB に 1 件も無い。
4. fragment(`#...`)除去。
5. クエリ: トラッキング系パラメータを削除(`utm_*, fbclid, gclid, yclid, igshid, mc_cid, mc_eid, ref, ref_src, s, t`)。残りはキー昇順にソート(同じキーが複数あれば値の昇順)。
6. path 末尾の `/` を除去(root `/` は除く)。path が無い URL は root の `/` にする(`https://example.com` と `https://example.com/` は、HTTP の URL では同じ page を指す。RFC 3986 §6.2.3。GH#682。ユーザーの判断。2026-12-10)。`/` だけが続く path(`//` など)も `/` になる。GH#682 より前に入った、path の無いキーは書き換えない(上の「新規挿入分から適用」)。

**同じキーになる書き換え**(GH#682): 上の手順から、次の書き換えは同じキーになる。u1 はこれらを、同じ page を指す URL とみなす。厳密には別のリソースになりうるもの(path 末尾の `/` の有無、同じキーが複数あるパラメータの順番)も、重複を見つけるために同じとみなす決まりで、手順 5・6 の既存の扱いと同じ。性質の test(`tests/test_normalize_properties.py`)は、この一覧の書き換えで確かめる。

- scheme と host の大文字・小文字(手順 2)
- 既定のポート(http の `:80`、https の `:443`)を書くか、書かないか(手順 2)
- X のホストの別名どうし(手順 3)。既定でないポートを付けた URL は X の page を指さないので、統一しない
- fragment の有無と中身(手順 4)
- トラッキング系パラメータの有無と位置、残りのパラメータの順番(手順 5)
- path 末尾の `/` の有無と数、path が無いか `/` だけか(手順 6)
- URL の前後の空白

次の違いは、別のキーのまま残す。http と https(X ポストは手順 3 で https に組み立てるので除く)、path の大文字・小文字、host の `www` の有無(X のホストは除く)。性質の test は、この 3 つと、手順が消さない違い(既定でないポートの有無、path の中身、トラッキング系でないパラメータ)でキーが変わることも確かめる(GH#688)。

配信・Obsidian ノートに載せる URL は常に `canonical_url`(LLM 出力の URL は使わない。PROPOSAL §プロンプトインジェクション対策)。

## 5. content_hash 規則(h1)

- 入力テキスト: `title + "\n" + 収集時点で得られる本文`(X: full_text / RSS: summary または content / manual: 空)。抽出後の再計算はしない。理由: ハッシュ可変にすると dedup 判定が時点依存になる。
- **manual は正規化テキストが空になる**(URL のみ投入でタイトル・本文が無い)ため、content_hash は記録するが 24h 内容 dedup の対象外とする(§6。空ハッシュ同士の一致で無関係な別 URL が duplicate 化するのを防ぐ)。
- 正規化: NFKC → 小文字化 → URL 文字列除去(`https?://\S+`。X の t.co 混入対策)→ 連続空白を 1 個に → 前後 trim。
- 値: `sha256:` + hex(sha256(`"h1|"` + 正規化テキスト))。`h1` はルールバージョンで、改定時の新旧混在を識別する。

## 6. 重複排除(2層)と本文キャッシュ TTL

### 恒久・厳密 dedup(冪等性の担保)

- `UNIQUE(canonical_url)` と `UNIQUE(source_id, external_id)` に対し `INSERT OR IGNORE`。collect の再実行・カーソル巻き戻し・同一 URL の再投入は無害に落ちる。

### 24h 内容 dedup(横断シンジケーション対策)

- 挿入成功直後に同一 `content_hash` で `fetched_at` が直近 24 時間内の既存アイテム(status ≠ 'duplicate')を検索し、あれば新しい方を `status='duplicate'`, `dup_of_item_id=既存id` にする。duplicate は extract/analyze/digest の対象外。
- **スキップ条件**: content_hash の正規化テキスト(§5)が**空または 20 字未満**のアイテムは、24h 内容 dedup の親にも子にもしない(manual の URL のみ投入・本文なし RSS entry 等)。manual の挿入直後の重複判定は **canonical_url のみ**で行う(設計 02 §4)。理由: 実質空のハッシュ同士が一致し、別 URL のアイテムまで duplicate 化される誤爆を防ぐ。
- 24h に限る理由: 古い記事の再掲は「再浮上」として分析する価値が残るのと、`(content_hash, fetched_at)` 索引の走査を常に安価に保つため。

### items.raw_payload の JSON 形(collect → extraction の受け渡し)

collect と extraction は DB 経由でのみ受け渡す(設計 00 §3)ため、コネクタが返す `RawItem.raw_content`(RSS の content/summary 等。設計 02 §1)の永続先を本列に定義する:

```json
{"raw_content": "…ソース同梱本文。無ければキー省略…",
 "meta": {"…ソース固有情報(RT種別等)。RawItem.meta をそのまま…"},
 "x": {"…X のみ: API レスポンス該当部(full_text 等)…"},
 "cached_at": "…本文を書き戻した時刻(UTC ISO 8601)。通常は省略…"}
```

- **サイズ上限**: `raw_content` は 50,000 字で切り詰めて保存(巨大な全文フィードで DB を肥大化させない。本文の正本は documents 側)。
- **purge 対象**: raw_payload は本文キャッシュと同じ TTL で NULL 化する(下記削除ジョブ 2.)。恒久保存の対象ではない。
- **`cached_at`**: 取込の後に本文を書き戻したときだけ付き、TTL の起点を `fetched_at` から置き換える(今はブックマークで skip を戻す経路だけ。設計 02 §2。GH#332)。

### 本文キャッシュ TTL と削除ジョブ

- `documents.expires_at` は**挿入時に確定**する: RSS/manual は `extracted_at + cache_ttl_days`(config、既定 30 日)、X 由来は `x_cache_ttl_days`(**7 日で確定。Day 0 の Developer Agreement 確認(2026-07-06、Issue #2)より: 規約に一律の保存期間上限は存在せず、義務は「X 側の削除・変更との同期」。TTL 7日は削除・非公開化が最長7日で自動的にキャッシュから消える同期実装として妥当**)。理由: purge 側が `expires_at <= now` の比較だけで済み、ソース種別の分岐を持たない。
- X の本文は DB から 7 日で消える。日次バックアップは 14 世代を保つため、バックアップには最長で約 3 週間(7 日 + 14 世代)残る(GH#598、2026-12-09 の判断)。
- **削除リクエストの即時対応(Developer Agreement IV.B)**: X または投稿者から特定コンテンツの削除要求を受けたら **24時間以内**に消す義務がある(TTL では代替できない)。手順は本節に完結させる。対象を探すのも、DB から文を消すのも `intel withdraw`(GH#768)で行う。
  1. `intel withdraw [URL か投稿の ID ...] [--item N] [--investigation N] [--week 日付]` で報告を見る。DB は読むだけ。記事は URL も出るので、求められたものかを見る。候補のうち当たるものを引数に足し、対象が決まるまで繰り返す。
  2. 残したい文と、報告の「vault から人が消すもの」に出たノートの名前を控える。ノートの名前は DB からも消えるので、文を消した後は出せない。朝の処理は、送る前に Daily のノートを書く。送る前に `intel digest --force` で作り直した配信は、前の中身が DB に残らず、日付が報告に出ないことがある。記事の id(`-5-` の形)、URL、話題の名前でも vault を探す。
  3. 同じ引数に `--write` を付ける。同じ報告をもう一度出してから確認を求め、`y` と答えると、取り下げを記録し、文を消す。
  4. 人が消すものを消す。vault のノート(DeepDive の解説には、X の投稿の引用も載る)、関心プロファイルの file に入れた 1 行、Telegram に送ったメッセージ、下に書くバックアップ。
- `--write` が書くものは、すべて報告に出す。書き込みは 1 つのトランザクションで行い、途中で失敗すれば何も残らない(`app/withdraw_write.py`)。
  - 対象の記事と調査を `withdrawals` に記録する。文が残る列を、NULL か空にする。行は消さない。URL・投稿の ID・hash は、同じ記事をもう一度集めないために残す。
  - 終わっていない仕事を閉じる。記事は `skipped`(`skip_reason` は `withdrawn`)にして、選抜の対象から外す。深掘りのキューの順番待ちは `passed`、受け付けたか作っている途中の調査は `failed`(`failure` は `withdrawn`)にし、報告に id を出す。リンク先の記事だけを材料にしたものも閉じる。今の重点の話題は外し、証拠から切り離す。証拠が無ければ、「↩️ 戻す」を押しても重点に戻らず、LLM にも渡さない。
  - 確認に答えた後、報告を DB から作り直し、見せた報告と 1 文字でも違うか、待つ間に DB の file が別のものに替わっていれば、何も書かない。書いた後は、同じ対象で文が残っている行を数え直し、0 行でなければ取り消す。
  - ほかの処理が DB を使っている間(設計 05 §1.4)と、受信デーモンが今と違うコードで動いている間は、何も書かない。動いている処理が、メモリに持つ文を後から書き戻すのを防ぐためである。古いコードのデーモンは、このロックを取らないことがある。未適用の migration があるときも書かない。適用した後に報告が変わると、何も消さないまま DB の形だけが変わるため。
  - 本文がほかの列と合わない配信があれば、その配信の文だけを残し、ほかは消して、日付を出して exit 1 で終わる。1 件の配信のために、24 時間以内に消せるものまで残さないため。報告の候補にも、消す前に日付が出る。もう一度かけても、文が残っている間は、同じ日付を出して exit 1 で終わる。その配信から文を消す方法は、まだ無い(GH#768)。
    - 送り終えていない配信が合わないときは、何も書かない。残した文が、後で送るヘッダに載るためである。今日の分は `intel digest --force` で作り直す。前の日の分は `intel deliver --date 日付` で送り終える。このときは、取り下げる前の文も Telegram に届くので、後で人が消す。
  - 消した文は戻せない。記録の行を消しても、一覧に題の無い記事が出るだけなので、文を消した後は記録も消さない。
  - 消した文があった所は、できる範囲で 0 で上書きする(`secure_delete`)。バックアップは、DB の file の空いた所もコピーするためである。前の書き換えで空いた所と `-wal` には断片が残りうるので、DB の file から完全に消えるとは限らない。
  - 指す記事の行が無い投稿は、抜粋を消すだけで、記録できない。記録は `items.id` を指すためで、同じ投稿のシグナルは、また入りうる。いいねとリポストだけで知った投稿と、前からある記事(取り下げていないもの)に合流したブックマークの投稿が当たる。報告と、書いた後の表示に、その投稿の ID を出す。
- 報告には、対象、文が残っている行の数、閉じる行の数、丸ごと消える文、自分で書いた文、人が消すもの、候補を出す。文を消すと戻せないので、対象は狭く決め、決めきれないものは候補に出す。一覧から隠す条件(設計 07 §7)は、記録を消せば戻るので広く取っていて、これとは一致しない。
  - 対象にする記事は、正規化した URL か投稿の ID が一致する行と、同じ文で重ねた行(`dup_of_item_id` の親と子)。`--item` で足した記事や重ねた行と同じ URL の行も入れる。同じ URL とみなすのは、root の `/` の有無だけが違う行(§4 の手順 6)と、host の別名で保存した同じ投稿の行だけで、保存した URL は正規化し直さない(もう一度正規化すると、別の記事の URL になることがある)。対象の記事を材料にした調査(`item_ids`)と、対象の投稿のシグナル(kind を問わない)も対象にする。
  - 対象の投稿がリンクした先の記事(リンク付きの投稿をブックマークした行)は、記録して一覧から外し、投稿から入れた列(`author` と `raw_payload`)だけを消す。別の人が書いた記事なので、題と分析は消さない。本文を読み切れなかった記事は、投稿の文も分析に使っている(設計 03 §2)。中身を見て、当たるなら `--item` で足す。記録するのは、その行の `external_id` が、同じ投稿のいいねとリポストを見分ける鍵になるため。既にある記事に合流したブックマークは、`x_signals.item_id` がその記事を指すが、記事の分析は投稿の文を使っていないので、対象にも候補にもならない。
  - 投稿の ID は、`canonical_url` の投稿の URL で見分け、全体が一致するものだけを選ぶ。`mobile.x.com` などの別名の host も同じ投稿として読む。記事を求められたときは、その記事をリンクした投稿を対象にしない。その投稿のシグナルの行だけは、抜粋が記事の題を写していることがあるので、文が残っている行に数える。
  - 次のものは候補に出し、人が中身を見て決める。当たる記事・調査・週は、`--item`・`--investigation`・`--week` で足す。配信と話題を足す方法は、まだ無い(GH#768)。
    - `content_hash` が同じ記事。24 時間を過ぎて来た同じ文は、重ねた行にならないため。
    - 材料の節に同じ URL がある調査。ノートは、外部の文に合わせてリンクの記号を崩すことがあり(設計 04 §7)、崩れた行から元の URL へは戻せない。そこで、書いたとおりに読めた行の数が frontmatter の `materials` と同じときだけ、URL を比べる。数が合わない調査と、材料が DB に無い調査(`note_markdown` が NULL)は、「材料の URL を読めない調査」として分けて出し、vault のノートを人が見る。見落とすより、余分に出す方を選んでいる。
    - 配信への感想と、週の問いへの補足。どの記事のことかが残っていないため。
    - 今日のニュースの材料が分からない配信のうち、対象を分析した日(JST)のもの。材料の記事の id を残す前(GH#413)の配信と、対象の id が無く、材料の id も足りない出来事のある配信が当たる。id が足りないのは、`source_ids` が無いか空のときと、残す上限まで埋まっているとき。
    - 対象の文が入りうる週の問い。対象が DB に入ってから作った週を、すべて出す。下の「週の問いは」で説明する。
    - 本文がほかの列と合わない配信。下の「配信からは」で説明する。
    - 対象のほかにも証拠がある、今の重点の話題。
    - 選んだ話題の検索の語で集めた、別の記事。`raw_payload` に検索の語が残っていて、本文のキャッシュと同じ期限で消える。
  - 次のものは見つけられない。URL の違う転載と、Google ニュースの URL で入った見出し。同じ題か同じ本文の行が別の URL で入っていても、`content_hash` が違えば候補に出ない。本番の 44 件で調べると、4 件に、題が同じ別の行があった(2026-12-28)。ほかの記事の分析・深掘り・返事に、言い換えて写った文。投稿の編集で変わる前の ID(求めを受けるときに、前後の ID を聞く)。DB を直接書き換えた配信の、カードの文と 🔖 の題の食い違い。
  - 配信の本文、今日のニュース、今の重点の話題、週の問いには、ほかの記事の文も混ざる。`app/withdraw.py` の `mixed_rows` が、対象の文を除いた後の値を作り、今の値と違う行を選ぶ。除いた値にもう一度かけても変わらないので、文を消した後は 0 行になる。取り下げの記録を先に入れても、選ぶ行は変わらない。
    - 配信からは、対象の記事のカード、対象を材料にした出来事の見出しと要約、🔖 の行、対象の話題の名前だけを除く。番号と並びは変えない(ボタンと外のアプリが、番号で指すため)。ヘッダのコピー(`digest_messages`)は、`--force` で作り直す前の世代も 1 行ずつ見る。
      - 読むのは、`app/digest/builder.py` が 1 回で書いた `digests` の行と、その行をこの処理が書き換えた行だけ。本文を書く処理は、ほかに無い。本文と `trend_markdown`・`trend_json`・`focus_json` は、いつも一緒に書き換える。
      - カードより前の行は、builder と同じ関数でほかの列から組み立て直し、全部が同じことを確かめる。🔖 の題とカードの文は、ほかの列に残っていないので、リンクの宛先、見出しの番号、URL の行だけを確かめる。合わない配信は、本文もほかの列も変えずに候補に出す。
    - 今の重点の話題は、証拠(`focus_evidence`)がすべて対象のものだけを選ぶ。名前と検索の語は、LLM が証拠から作った文なので、丸ごと消す。X の検索枠に入れた文と、記事をその話題に当てた理由の文も、同じ話題のものを消す。
    - 週の問いは、行に対象の話題の id があるものだけを選ぶ。話題を来週も続けるかを聞く、コードが書いた問いで、名前が入る。
      - LLM が書いた問いは、週の単位で候補に出し、消す週は人が `--week` で選ぶ。LLM は週の材料の全部を読んで書くので、選んだ週の LLM の問いと、関心プロファイルに足す 1 行は、丸ごと消す。
      - 自動で選ばないのは、どの材料を LLM に渡したかが残っていないため。件数の上限で外れたか、抜粋が残っていたか、いつ頼んだ調査か、重点の機能が有効だったかは、後からは分からない。
      - 候補から外すのは、対象が DB に入る前に作った週と、もう文の無い週だけ。入った時刻は、書いた後に変わらない列(`items.fetched_at`、`x_signals.observed_at`、`focus_topics.created_at`、調査のもとの `digests.digest_date`)の一番早いものにする。LLM には前の 4 週の問いも渡すので、取り下げを記録した後の週も外さない。
      - 作る前の 8 日に対象への反応などの記録がある週と、対象の話題を続けるかを聞いた週は、先に見る週として分けて出す。
    - 丸ごと消える文は、消す前に人が読めるように報告に出す。承認した 1 行は、関心プロファイルの file にも入っているので、そちらは人が消す。
  - 文が入る列の一覧は、`app/withdraw.py` の `TEXT_COLUMNS` と `MIXED_COLUMNS`(混ざった文)が正本。文を持てる列(INTEGER と REAL のほか。table はすべて STRICT)のうち、時刻と日付でないものは、`tests/test_withdraw.py` が、対象の文・混ざった文・人が決める文・残す鍵(URL、投稿の ID、hash)・文が入らない列の 5 つに分ける。列を足すと、分類するまで test が落ちる。
- `withdrawals`(migration 063。GH#763)に記録すると、外のアプリへの一覧が、その記事と、それをもとに作ったものを出さなくなる(範囲は設計 07 §7)。記録するのは次の 2 つ。
  - 記事は、`kind` を `item`、`ref_id` を `items.id` にする。報告の「記事」と「対象の投稿がリンクした先の記事」を、すべて入れる。
  - 調査は、`kind` を `investigation`、`ref_id` を `news_investigations.id` にする。調査は、検索で足した投稿や報道も材料にし、それを `item_ids` に残さない。報告の「調査」は、すべて入れる。候補の「材料に同じ URL がある調査」と、「材料の URL を読めない調査」のうちノートを見て当たるものは、`--investigation` で足す。`items` に行があるときも必ず、`note_markdown` の「材料」の節を、次の項のとおり題でも探す。この列が NULL の行(GH#762 より前)は、vault にある調査のノートの同じ節を見る。作っている途中の調査(`status` が `requested` か `running`)は、材料をまだ残していないので、終わってから見る。`card_json` には根拠に挙げた材料しか入らないので、探すのには使わない。
  - 調査の材料は、どの種類でも、URL と、題(X の投稿なら投稿の文)と媒体の host の両方で探す。URL だけでは当たらないことがある。検索した報道は転送される前の URL で載り、括弧は `%28`・`%29` に変わる。Google ニュースから足した見出しは、X の投稿を指すものも Google の URL で載り、host が無いこともある。URL の中の投稿の ID は、全体が一致するものを選ぶ(一部の一致では別の投稿に当たる)。求められたものかを決めきれない調査は、文を消さずに、`withdrawals` の行だけを人が入れる。違うと分かれば、その行を消せば戻る。当たると分かれば、`--investigation` で足して文も消す。
- 外のアプリをつないでいるなら、記録が効いたことを 2 回に分けて確かめる。人が入れた行の `ref_id` を間違えても、エラーにならない。
  1. 記録した後、相手を動かす前に、相手が持っている項目の `id` と `rev` を `intel reader list --known` に渡す(設計 07 §9)。記録した記事と調査のうち相手が持っているものが、`removed` に `withdrawn` で並べばよい。
  2. 相手を 1 回動かし、動かした後の `id` と `rev` を同じように渡す。`removed` と `entries` のどちらも空になればよい。`entries` に残るのは、置き換える方が届いていないためで、取り下げる前の中身が相手に残っていることがある。空になるまで、相手をもう一度動かす。
- 削除リクエストでは、DB から消した後、既存の日次バックアップの全世代(`intel-YYYYMMDD.tar.gz`)と DB の隣の `<DB>.bak`・`<DB>.bak.retry`、復旧で退避した `<DB>.pre-restore.*`(runbook §7。GH#792 より前の手順では `<DB>.pre-restore` など)も消す。削除前の本文を含む世代を残さないため。`--write` は、バックアップを取る処理が動いている間は書かないので、消した後に取るバックアップに、消した文の行は入らない。新しい日次世代は次の朝の backup 段で作られる(GH#598、2026-12-09 の判断)。
- 削除ジョブは `intel run` の backup の直前の段(段の順序の正本は設計 00 §2。単独実行は `intel doctor --purge`):
  1. `DELETE FROM documents WHERE expires_at <= now`
  2. `raw_payload` の NULL 化は **documents から独立して**行う: 本文キャッシュの取得時刻 + TTL <= now の**全行**(documents の有無・status を問わない。duplicate・skipped・抽出未実行の行も対象)の `raw_payload` を NULL 化。TTL はソース別(X: `x_cache_ttl_days` / RSS・manual: `cache_ttl_days`)。理由: documents.expires_at 起点にすると documents 行を持たない items が purge から漏れる。特に X は full_text の無期限残存が本文非保持ポリシー違反になる(恒久保存は `analyses.summary` + メタ + URL のみ)。TTL 超過残存は doctor #11 が同じ条件で検査する(設計 05 §2)。取得時刻は payload の `cached_at` があればそれ、無ければ `items.fetched_at`。`cached_at` が異常な値(文字列でない・`%Y-%m-%dT%H:%M:%SZ` の形の実在する日時でない・未来)なら、`fetched_at` が新しくても期限切れとして扱い NULL 化する(X の本文を長く残す向きに外さない)。実在する日時かは、SQLite の日時の関数で正規化を強いた値(修飾子 `'+0 days'`)との一致で見る(時の 24・2/30・平年の 2/29 は繰り上がり、時の 25・分や秒の 60・月日の 00 は NULL になって一致しない)。`cached_at` は TTL 切れの skip 済みの X の投稿をブックマークで戻し、今回の全文を書き戻したときだけ付く(書き戻した本文を古い時刻で直ちに消さないため。設計 02 §2。GH#332)。`fetched_at` は初回の取込の時刻として動かさない(週次の健康診断の新着の判定と 24h dedup が使う)
  3. `short_url_resolutions` の 30 日より前の行を消す(フィードに残る期間を超えたら既知の判定に要らない。消しても次に解決し直すだけ。GH#340)。中身は URL だけで本文を含まないので、X の本文非保持ポリシーの対象ではない(短縮 URL と解決先の URL は `items.url` / `canonical_url` にも残る)
  4. `processed_callbacks` の 30 日より前の行を消す。同じ callback の再配達期間より十分長く保つ(GH#654)。
  5. 深掘りカードの 🇯🇵 和訳の文(`dig_results.translation_ja`。GH#708)は、カードを作った時刻(`created_at`)から `cache_ttl_days` を過ぎたら NULL にする。和訳は日本語以外の Web 記事の本文から作った文なので、記事の本文と同じ期間だけ持つ(対訳の全文は vault の対訳ノートに残る)。カードの行と送った印は残す。記事の和訳(`item_translations.translation_ja`。GH#719)も同じ期間で NULL にし、訳した時刻(`translated_at`)から数える。purge は文を消すだけで、依頼の状態は変えない。送り終えていない依頼は、次の `intel translate` が失敗(`expired`)として閉じて知らせる。
  6. 深掘りの対訳ノートの写し(`dig_results.source_note_markdown`。GH#762)は、カードを作った時刻(`created_at`)から `cache_ttl_days` を過ぎたら NULL にする。原文を含むため(ADR 0008)。vault の対訳ノートと、外のアプリへ渡す解説(`kept_note_markdown`)は残す。まだ vault に書き出していない行(`published_at` が NULL)は、本文がほかに無いので消さない。
  7. 削除行と NULL 化行の合算が 1,000 行を超えた回は `VACUUM`(NULL 化も大きな空きを生むため合算で判定)。理由: auto_vacuum のブートストラップ順序の罠を避け、DB は高々百 MB 級なので都度 VACUUM で十分。

## 7. signals の表現(4ボタン+夜アンケート+追い掛け)

追記専用(UPDATE/DELETE しない)の単一テーブルに `kind × value` で持つ。理由: ボタン種別ごとの列やテーブルを分けるより、KPI のアドホック集計(手動運用)と将来のフィードバックループ入力に単一の時系列が最も扱いやすい。

| kind | value | item_id | signal_date の帰属 |
|---|---|---|---|
| `reaction` | `useful`(👍)/ `dig`(🔖)/ `known`(✅)/ `noise`(👎) | 必須 | そのアイテムを配信した digest_date |
| `survey_patrol` | `yes` / `no`(巡回した?) | NULL | 質問対象日。翌日 12:00 JST までの遅延回答も対象日に帰属(夜アンケートは 2026-11-22 で送るのをやめたので、その日までの質問の答えだけ。GH#440) |
| `survey_read_min` | 分数の整数文字列 | NULL | 同上 |
| `followup_dig` | `yes` / `no`(深掘りした?) | 必須(🔖済みアイテム。take の記録では 🔖 の無い深掘りアイテムも。`intel reader apply` の読んだでは、一覧に出ているどの記事も) | 🔖 の reaction と同じ日(そのアイテムを配信した digest_date。KPI 06 の帰属)。**MVP で送信・記録する**(🔖 を押した翌日の夜に追い掛け1通。押した日は reaction の created_at を JST に直した日付で決め、配信日の signal_date では決めない。過去の digest に後から付けた 🔖 も追い掛けるため。GH#226。設計 04 §4。フェーズ2境界の「50%深掘り」判定に必要)。深掘りカードへの take(GH#106)と、カードの ✅ 読んだ(GH#398)でも `yes` を記録する(読んだを取り消すと `no`)。外のアプリの読んだ・未読に戻す(GH#824。設計 07 §11)でも `yes` / `no` を記録する。🔖 の無いアイテムは take の日・押した日・操作を実行した日(どれも JST の暦日。KPI 06 の分子には入れない) |

- `callback_id`(migration 053)は NULL 可の列。受信デーモンが反応・夜アンケート・追い掛けの callback を記録するとき、その callback の id を入れる。NULL でない値だけ一意とし、同じ callback の再配達では行を足さない。既存行と callback 以外からの記録は NULL のまま。
- 同一アイテムへの再タップは行を追加し、**集計は created_at 最新の行を採用**(同じ秒は id の大きい方。未消化 🔖 一覧が見る `followup_dig` も最新の行。GH#195)。理由: 上書きせず履歴を残すと、👍校正(遅延スポットチェック)の乖離分析材料になる。
- 日次 KPI(👍∨🔖 ≥3)の手動の集計は、正本の `scripts/kpi/01-daily-kpi.sql` を使う(一覧と使い方は `docs/project/kpi-queries.md`)。母集団は配信済みの digest で、反応ゼロの配信日も無効日として行に出る。反応は item × 日の最新の行(上の再タップの規則のとおり、同じ秒は id の大きい方)を採用する。ここに SQL の例を複製しない(正本とずれるため。GH#342)。
- 受信デーモンは callback の `from.id` を allowlist 照合してから書き込む(認可は設計 04 Telegram の責務。本テーブルは認可済みデータのみ格納)。
### X 興味シグナル(x_signals・migration 004 + 007。GH#58 S1b / ADR 0001 / GH#99)

Telegram 反応(**活用** = 提示済みへの評価)とは出所が違う**探索**シグナル(X 上の自分の行動)を別テーブルで持つ(ADR 0001「探索と活用を区別」)。like / self_rt は tweet_id ベースで items を参照しない(collect 経路に乗っていない tweet が普通)。**bookmark だけは保存アイテムとして items にも登録し、`item_id`(migration 007)で紐付ける**(GH#99。取込時に item 化。外部リンク付きはリンク先を canonical_url に、リンクなしはツイート URL。帰属先は enabled=0 の sources 行 `x:bookmark` = mode "bookmark")。

- `kind`: `bookmark`(🔖・強)/ `like`(❤️・弱)/ `self_rt`(🔁・強。RT 元ツイートの id・著者を記録)
- `item_id`(NULL 可): bookmark の保存アイテム参照(GH#99)。like / self_rt と item 化導入前の既存 bookmark 行は NULL(過去分は `--backfill --kind bookmark` の再読取で遡って紐付く)
- `UNIQUE (kind, tweet_id)` + INSERT OR IGNORE で再観測を吸収(差分検出は「新→旧に読み既知 id 到達で打ち切り」。bookmarks / liked_tweets は since_id 非対応のため)
- `observed_at` = 初回観測時刻。`bookmarked_at` 等を API が提供しないため、**直近性の代理**とする(cold start の --backfill 一括取込分は「直近」として扱えない制約を含む)
- `text_excerpt`(≤280字。記事の本文と同じく `&amp;` などを元の文字に戻した文から切る。GH#863)は **TTL キャッシュのみ**(purge が `x_cache_ttl_days` で NULL 化。§6 の X 本文非保持ポリシー準拠)。恒久保存は id・著者・時刻
- 取込コストは `x_signal_runs`(collect_runs は sources 行が前提のため独立の台帳)に記録し、doctor #9 が合算する(§9)。`backfill`(migration 023。GH#178)は `intel x-signals --backfill` の取込なら 1、通常の取込なら 0(既存の行は 0)。取込の日次の上限は同じ日(JST)の通常の取込の行の `api_reads` の合計から残りを出すので、backfill の行はそこから外す(日次の上限の外の別枠。費用の集計には入る。設計 02 §2)。`outcomes`(migration 066。GH#781)は、試した種類と成否の JSON(`{"bookmark": "failed", "like": "ok"}`)。枠が無く試さなかった種類は入れない。migration より前の行は NULL

### 深掘りキュー(dig_queue / dig_outside_requests / dig_backlog_messages / dig_backlog_replies・migration 009・022・026・027・029・071。GH#104 / GH#388 / GH#828 / 設計 06 §2〜3)

夜の入口の永続化。新規 🔖 の item 化時に無条件で `dig_queue` へ積み(backfill 再読取は対象外)、未消化一覧への自由文リプライ(番号 + 観点 / パス)が upsert する。深掘りカードへのリプライが調べ直しの依頼なら、`intel answer` が同じ規則で upsert する(観点 = リプライの原文。GH#137)。`source` は**初回投入の経路で以後不変**(自動投入 = `bookmark` / リプライで新規作成 = `request` / その日の digest の上位から選んで掘った = `digest`。明示指定の有無は `requested_at` と `status` で導出する)。朝の調査段(GH#105)が `status='queued'` から日次上限件数を選んで実行し `done` にする。上限に足りない分を digest の上位から選んだ item(設計 06 §3 の ③。GH#349)は、選ぶ時点では積まず、生成物を `dig_results` へ write-ahead するのと同じトランザクションで `source = 'digest'`・`status = 'done'` の行を足す。行を足すのは行が無いときだけで、生成中に poller などが同じ item の行を作っていたら、本人の明示の操作(`requested_at` のある指定・`passed`)は変えず、自動投入の行(`requested_at` が無い `queued`)だけを `done` にする(どちらも生成物は記帳する。設計 06 §3)。`digest` は migration 009 の CHECK(`bookmark` / `request`)に無かったので、migration 027 で表を作り直して足した(列・既定値・外部キー・UNIQUE・索引は 009・022 のまま。GH#349)。

- `item_id` UNIQUE(1 item 1 行。状態遷移で履歴を持たない — 観点は最新だけあれば調査に足りる)、items へ ON DELETE CASCADE
- `status`: `queued` / `passed`(深掘り対象外。未消化一覧の表示には影響しない。リプライのパスと、一覧の skip のボタン(設計 06 §2・GH#349)が付ける)/ `done`。パス済みへの再ブックマークでは復帰させない(明示指示を自動投入が覆さない)。リプライの再指定(request)だけが `queued` へ戻す
- `angle` = 観点の自由文(リプライから番号・パス構文を除いた残り)。`requested_at` = 明示指定時刻(調査段の優先順位① > 新着 🔖 順)。本文の材料が無い指定は、1 回知らせた後に NULL へ戻す(状態・観点は変えない。設計 06 §3・GH#197)。戻すのは朝バッチの失敗の通知を送れた後で、調査段の中では戻さない(通知の前に止まっても指定が残り、次の実行がまた知らせる。GH#337)
- `backlog_op_question_id`(migration 022)= 未消化一覧への本人の最後の操作(パス・skip のボタン・指定。深掘りカードの 👎 不要も含む。GH#403)を反映した時点で、受け付け済みだった質問(`dig_questions.id`)の最大(質問がまだ無ければ 0)。受付の順序の印で、深掘りカードへの調べ直しの依頼は、自分の id がこれ以下なら(操作より前に受け付けた)積まない(GH#235・設計 06 §6)。時刻は秒の単位で同じ秒の先後が分からないので、質問の id を目盛りにする。調べ直しの依頼と朝の深掘りの `done` は変えない。NULL = 未消化一覧での操作がまだない(migration 022 より前の操作を含む)
- `now_requested_at` / `now_started_at` / `now_callback_id`(migration 029。GH#388)= 今すぐの依頼(未消化一覧の ⚡ のボタン。設計 06 §3)。`now_requested_at` = 依頼を受け付けた時刻(NULL = 依頼なし)、`now_started_at` = `intel dig-now` が作り始めた時刻(1 回押して 1 回だけ作るための印)。`queued` の行に依頼を付けるときは `updated_at`・観点・`requested_at` を変えない(朝の生成中の done 化の照合を外さない)。行が無ければ `source = 'request'` で足し、`passed` なら `queued` に戻す(`updated_at` を進める)。作り終えたとき(done 化)と、作れずに明朝の深掘りへ回したとき(`requested_at` を付ける)に両方を NULL に戻す。本人がパスしたときは `now_requested_at` だけを戻し、`now_started_at` は作り終えるまで残す(作っている間は朝の選定がこの行を選ばない)。`intel dig-now` のロックの中で `now_started_at` の残った行を見つけたら、前の実行が途中で止まったとみなし、作り直さずに明朝へ回す(パス済みなら印だけを消す)。`now_callback_id` = 今すぐのボタンの callback のうち、最後に受け付けた(受け付け済み・作成中と答えたものを含む)id。依頼を閉じても残し、同じ callback の再配達を新しい依頼にしない
- `dig_outside_requests`(migration 071。GH#828)は、外のアプリからの深掘りの依頼(設計 07 §11)。`item_id`(UNIQUE。頼み直しは同じ行を使う)・`status`(`requested` / `running` / `done` / `failed`)・`requested_at`・`started_at`・`finished_at`・`failure`(例外の型名などの種類だけ)。`dig_queue` に積まないのは、夜の一覧と朝の選定に混ぜないため。`dig_results` に記帳するのと同じトランザクションで、どの経路で掘っても `done` にする
- `dig_backlog_messages` は一覧メッセージの message_id 台帳(リプライ先と skip・今すぐのボタンの押されたメッセージの認識。owner DM 限定のため message_id 単独で一意 = digest_messages と同じ前提)。`old_item_ids`(migration 047。GH#449)は、その 1 通の古い記事の枠に載せた item の id(JSON の配列。枠の無い 1 通は NULL)で、「まとめて不要」の対象にする(設計 06 §2)
- `read_confirm_messages`(migration 030。GH#399)は、週 1 回の読んだのまとめ確認(設計 04 §4)の 1 通ごとの台帳。`message_id`(主キー。owner DM 限定のため単独で一意)・`sent_date`(JST)・`item_ids`(載せた item の id の JSON 配列。載せた順)。ボタンを受け付けるときに、押されたメッセージがまとめ確認であることと、押された item が載せたものであることを確かめ、盤面をこの順で作り直す
- `dig_dismissals`(migration 031。GH#403)は、深掘りカードの 👎 不要(設計 06 §5.3)と、夜の一覧の行の 👎 不要(設計 06 §2。GH#409)の台帳。`item_id`(主キー。1 item に 1 行)・`dig_result_id`(押したカード。NULL = 一覧の行から押した。カードの無い記事も不要にできるよう、migration 033 で NOT NULL を外した)・`dismissed_at`(UTC)。行のある item は、未消化一覧(設計 04 §4)と日曜の読んだのまとめ確認に載せない。取り消すと行を消す(今の状態だけを持ち、履歴は持たない)。反応(signals)には書かないので、🔖 の数・ソースの健康診断・KPI 06 の数え方は変わらない(ユーザーの判断。2026-11-11)
- `processed_callbacks`(migration 056。GH#654)は、深掘りカードの読んだ・不要・和訳(和訳は送り終えた後に書く。GH#708)、まとめて読んだ、未消化一覧の読んだ・不要・古い記事のまとめて不要、週の問いの答え、digest の記事と追い掛けの和訳の依頼(GH#719・GH#720)、追い掛けの詳しく(送った後に書く。GH#720)、保存版(GH#757)を処理した callback の台帳。`callback_id`(主キー)・`kind`・`processed_at`(UTC)。状態の書き込みと同じ transaction で追加し、同じ id の再配達では状態を書き換えない。purge は 30 日より前の行を消す。反応・夜アンケート・追い掛けの はい / いいえ は `signals.callback_id`、今すぐの深掘り(追い掛けの ⚡ を含む)と出来事の調査は各台帳の id で判定する。
- `dig_backlog_replies`(migration 026。GH#335)は、指定を反映したリプライの `chat_id`・`message_id` の台帳(主キーは組。message_id は chat 単位)。poller は指定を反映した後に offset を保存するので、その間に止まると同じ update が再配達される。指定をやり直すと `requested_at` が動き、生成中の深掘りの compare-and-set が外れ、掘り終えた `done` の行も `queued` に戻る。poller は記帳(`INSERT ... ON CONFLICT DO NOTHING`)と指定の反映を同じトランザクションで行い、記帳済みなら反映も確認の返信もしない(感想の migration 019 と同じ形。設計 04 §1)。本人が別のメッセージで指定し直したときは受け付ける。番号が無く案内だけを返したリプライは記帳しない

### 深掘り実行結果(dig_results・migration 010・017・029・049・057・061・062・071。GH#105 / GH#153 / GH#388 / GH#481 / GH#708 / GH#762 / GH#763 / GH#828 / 設計 06 §4〜5)

朝の調査段の実行台帳(1 実行 = 1 行)。LLM 生成物(ノート本文・カード文)を先に
ここへ **write-ahead** し、ファイル公開(`published_at`)→ カード送信(`message_id`)を
台帳から再開する。どの段で中断しても再実行は同一生成物の続きだけを行い、ノートと
カード・観点の生成元が食い違わない。

- `note_name` / `source_note_name` = 解説 / 原文・対訳ノートのファイル名(拡張子なし。`source_note_name` NULL = ツイート本文のみ等でソースノート無し)
- `note_markdown` / `source_note_markdown` = 解説 / 原文・対訳ノートの、公開(vault への書き出し)までの本文。知見の置き場は vault(ADR 0004)なので、解説と原文は公開のときに NULL にする。対訳は、`bilingual_language` がある行だけ、外のアプリへ渡すために残し(ADR 0008)、カードを作った時刻から `cache_ttl_days` で消す(§6 の削除ジョブ 6.)。既存ファイルは公開時に上書きしない(公開済みノートの take 保護)
- `kept_note_markdown`(migration 061。GH#762) = 外のアプリへ渡す解説の全文(ADR 0008)。生成のときに `note_markdown` と一緒に記帳し、期限なしで残す。作ったときの文で、手書きのメモ・take は反映しない。前後の枠(frontmatter と末尾の手書き欄)は、渡すときに除く(設計 07 §10)
  - X の投稿(`is_x_url`)の解説では、`## 原文から` の節と、レビューの記録の指摘の行(原文を引くことがある)を入れずに組み立てる。それ以外は `note_markdown` と同じ文。解説の地の文に LLM が短く引いた語句までは見ない(長い引用と全文の再掲はプロンプトで禁じている)。`card_text` と `review_findings` には引用が残るので、外へ渡すときはそこで除く
  - migration 061 より前に記帳した行は NULL。過去の解説は `intel import-explainers` で vault から取り込む(GH#764・runbook §23)。取り込んだ行は、frontmatter と手書き欄の無い本文だけを持つ。X の投稿では、引用の節と指摘の行を除いてから入れる
- `translation_ja`(migration 057。GH#708) = カードの 🇯🇵 和訳で送る日本語の文。日本語以外の Web 記事の対訳(LLM の出力)から、原文の折りたたみ(`> [!quote]- 原文(英語)` とその引用の行)を除き、長さの上限で打ち切った注記を文に直したもの。`source_note_markdown` と同じ write-ahead で記帳し、公開の後も残す(削除ジョブ 5. が、対訳と同じ期限で NULL にする)。日本語の記事・X の投稿だけの item・対訳の無い行は NULL。GH#762 より前の版は、ホストの別名(`mobile.x.com` など)の投稿を Web の記事として訳していたので、その行には残りうる(期限で消える)。`translation_sent_at` = 和訳を送り終えた時刻(UTC)。同じカードの和訳を 2 回送らないための印で、NULL = 送っていない
- `bilingual_language`(migration 064。GH#765) = 対訳にした本文の言語(`en` / `zh` / `ko` / `other`)。生成のときに、対訳にした本文から `detect_language` で決める。NULL は、対訳でない行、本文にかなが 1 字でも混じる行(引用や URL の中も見る)、言語を決めきれない行、migration 064 より前に記帳した行。コードが本文より多い日本語の記事にも対訳を作る(設計 06 §5.2)ので、NULL の行の対訳と和訳は、日本語の原文を含みうるものとして外のアプリへ渡さず(設計 07 §6)、記事の和訳にも使い回さない(設計 06 §10.1)。分析の行の `source_language` は、題だけで決めた後に本文を取り直すことがあるので使わない
- `card_text` = 概要カードの確定送信文(再送時に LLM を呼ばず同一文を送る)。`message_id` NULL = 未送信(公開済みの行だけ次回 run / `intel dig` が送る)。送信後は `message_id` → item のリプライ帰属(GH#106 の take 記録)に使う(owner DM 限定のため message_id 単独で引ける)
- `card_json`(migration 062。GH#763) = 外のアプリへ渡すカードの中身(ADR 0008)。`card_text` は Telegram に送る HTML で、案内の文や vault の path、X の投稿の引用が混ざるので、後から取り出さず、生成のときに欄を分けて記帳する。`{"title", "writer_stance", "for_you", "for_world", "quotes": [{"text", "why"}]}` の形で、値は escape も長さの打ち切りもしない文。X の投稿では `quotes` を空にする(`kept_note_markdown` と同じ分け方)。期限なしで残す。migration 062 より前に記帳した行は NULL
- `item_id` は UNIQUE にしない(done → リプライ再指定で別の日に再実行できる。ノート名は実行日プレフィクスで衝突しない)
- `dig_date`(migration 049。GH#481) = 候補を選び、ノート名にも使った JST 暦日。朝の日次上限と同じ item の同日重複判定はこの列で数える。`on_demand` = 1 の行は日次上限に数えない。既存行は `date(created_at, '+9 hours')` で埋める。`created_at` は実際の記帳時刻として残す
- `on_demand`(migration 029。GH#388)= 1 なら今すぐの依頼で作った(`intel dig-now`)。朝の 1 日の上限(`[dig].daily_cap`)の外にある。同じ item を同じ JST の暦日に 2 回は掘らない(ノート名の衝突)規則は、朝と今すぐで共通
- `telegram`(migration 071。GH#828)= 0 なら外のアプリからだけ頼まれた深掘りで、カードを Telegram に送らない。既定は 1。作り終えた後に ⚡ を押されたら 1 に変える
- キューの done 化は選定時 `updated_at` の compare-and-set(生成中の poller 再指定・パスを done で上書きしない。後発の依頼が次回実行で生きる。digest の上位から選んだ item(キューの行が無い)は、行が無いときだけ足し、生成中にできた行は上の `dig_queue` の規則で扱う。GH#349)
- `review_status` / `review_findings` / `review_cost_usd`(migration 017。GH#153)= 別系統の AI のレビューの結果。`review_status` NULL = レビューしていない(無効・017 より前の行)/ `clean` = 指摘なし / `revised` = 指摘あり → 書き手が 1 回直した / `revise_failed` = 直すのに失敗(本文は直す前のまま)/ `failed` = レビュー自体が失敗(未レビュー)/ `skipped` = 月の上限額に達して省いた、またはドラフトを予備の Claude が書いたので省いた(レビュー役と同じ系統。GH#180。どちらかはカード・ノートの記録の文言で分かる)。`review_findings` は指摘の JSON 配列(`clean` は空配列、`failed`・`skipped` は NULL)で、本文列と違い公開後も残す(続けるかを決める材料)。`review_cost_usd` はやり直しの分を含む API 費用の見積もりを生成物に添える列。月の集計には使わない。応答の usage を受け取れず費用が分からなかった呼び出しは、課金されうる最大の額の見積もりを実額と同じ列に合算する(GH#323。設計 06 §4)

### 深掘りカードへの質問と返事(dig_questions・dig_discussions・migration 011〜015・020・025・032・072。GH#126 / GH#141 / GH#137 / GH#236 / GH#336 / GH#407 / GH#829 / ADR 0005 / 設計 06 §6)

概要カードへのリプライ(質問・感想)と、それへの返事の台帳(1 リプライ = 1 行)。返事は
**write-ahead** で作る: 答え(または失敗)を先に記帳し(`status` を `answered` / `failed` へ)、
送れたら `answer_message_id` を記帳する。どこで中断しても、次の `intel answer` は未送信の
行の送信から再開し、同じ質問の答えを作り直さない。

- `dig_result_id` = どのカードへの質問か(スレッド)。カードへのリプライも返事へのリプライも同じカードに帰属させ、同じカードのそれまでのやり取りを返事の材料に含める
- `question_message_id` = 本人のリプライの message_id。返事はこれへのリプライとして送る(owner DM 限定)。UNIQUE(migration 012): poller が台帳に積んだ後、offset を保存する前に止まると同じ update が再配達されるため、同じリプライを 2 回受け付けない。カードのボタンからの依頼では NULL(返事はカード = `dig_results.message_id` へのリプライ。migration 014)。外のアプリから届いた行でも NULL
- `telegram`(migration 072。GH#829)= 0 なら外のアプリから届いた質問か感想(設計 07 §11 の `comment`)で、返事も失敗の知らせも Telegram に送らない(`answer_message_id`・`sent_at` は空のまま)。既定は 1
- `item_note_id`(migration 072。GH#829)= 外のアプリの行と一緒に記録した感想(`item_notes.id`)。質問として出したものを、記事の感想としても数えないために使う。同じ文でやり直した行は、感想を足さないので NULL。Telegram のリプライも、`question_message_id` で対応が分かるので NULL
- `request`(migration 014)= カードのボタンの種類(`summary` = 📝 要約 / `more` = 📖 詳しく。NULL = 本人のリプライ)。`question` には決まった依頼文が入る。Telegram の行では、`request` が NULL ⇔ `question_message_id` がある(CHECK)。外のアプリの行では両方とも NULL になる。同じカードの同じボタンは 1 行だけ(部分 UNIQUE。再配達・二重押しで 2 回作らない)。NOT NULL を外すため、migration 014 で表を作り直した
- `kind` = LLM がリプライを分けた結果(`question` / `take` / `both`)。返事を作る呼び出しとは別の、本人の入力だけを渡す意図の判定の呼び出しが返す(外部由来の材料が判定を動かせないように。GH#245)。take の記録(GH#106)がこれを使う。ボタンからの依頼は判定を呼ばずに `question`
- `take_recorded_at`(migration 013)= take(`take` / `both`)を解説ノートと `followup_dig` に記録した時刻。NULL = 未記録で、次の `intel answer` が記録し直す(設計 06 §6)
- `received_signal_id`(migration 025)= 質問を受け付けた時点で記帳済みだった `signals.id` の最大(signals がまだ無ければ 0)。受付の順序の印で、take の記録は、最新の `followup_dig` の id がこれより大きければ(take の受付の後の追い掛けの回答)`yes` を足さない(GH#336・設計 06 §6)。時刻は秒の単位で同じ秒の先後が分からないので、signals の id を目盛りにする(`signals` の行は消さないので id は記帳の順に増える)。migration 025 より前の行は、受付の時刻より前に記帳された signals の id の最大で埋めた(同じ秒の signals は受付の後とみなす)
- `redig`(migration 015)= 1 なら、意図の判定(GH#245)が調べ直しの依頼と分け、`dig_queue` に積んだ(返事の末尾に知らせが付く)。返事の記録と同じトランザクションで積む。0 = 依頼でない・積まなかった(深掘りの段が止まっている・ボタンからの依頼・キューに積めなかった・質問を受け付けた後に本人がそのアイテムをパス・指定し直していた(GH#235)・元記事の本文が保存の期間を過ぎて材料が無い(返事の末尾に理由が付く。GH#197))
- `status='failed'` も失敗の知らせを送る(本人を待たせたままにしない)。`error` は理由(ログと同じ要約)
- `retry_of`(migration 020)= 失敗の知らせへのリプライなら、答えられなかった元の質問の id(GH#236)。poller が返信先の message_id(失敗の行の `answer_message_id`)から引いて積む。返事の材料に元の質問を添える(やり直しも失敗していれば最初の質問まで辿る。最初の質問は必ず渡し、途中のやり直しは直近の分だけで合わせて 5 件まで。元がボタンからの依頼なら材料もボタンと同じ元記事の本文)。NULL = カード・返事へのリプライ、ボタンからの依頼
- `discussion_id`(migration 032)= 議論の中のリプライなら、その議論(`dig_discussions.id`。GH#407)。NULL = 今までどおりの質問・感想・ボタンの依頼。議論の一手は意図の判定を呼ばずに `kind = question` にし、take としては記録しない。返事の材料のやり取りは、その議論の行だけ(直近 20 件)
- `discussion_wrap`(migration 032)= 1 なら「まとめて」(議論を閉じるまとめ)。まとめは、議論の中に本人の発言があれば `kind = take` にし、返事を送った後に、議論の中の発言(`discussion_wrap = 0` の行の `question`)の原文を古い順に並べて 1 つの take として記録する(記録番号はまとめの行の id)
- `dig_discussions`(migration 032。GH#407)= 深掘りカードの議論。`dig_result_id`(議論しているカード)・`started_at`(「💬 話す」で開いた時刻)・`closed_at`(「まとめて」を受け付けて閉じた時刻。NULL = 議論中)。1 枚のカードで同時に開く議論は 1 つ(`closed_at IS NULL` の部分 UNIQUE。再配達・二重押しで 2 つ開かない)。まとめを作れなかったら `closed_at` を NULL に戻して開き直す(その間に次の議論を開いていれば戻さない)。1 つの議論で take にするまとめは 1 つだけ(作れなかったまとめのやり直しは、その議論のまとめが作っている・作れた状態なら受けない)
- 返事の材料のノート本文は vault から読む(dig_results に残る本文には、本人が足したメモと感想が無いため)。カードのボタンからの依頼は、元記事の本文を `documents` から読む(保持期限を過ぎていれば原文/対訳ノート)
- `news_investigations`(migration 035・055・062・070。GH#415・#596・#763・#827)= 出来事の調査(設計 06 §9)の依頼と結果。`digest_id`・`generation_key`(ヘッダの `digest_messages.id` を `header:<id>` として記録。ヘッダがない CLI 依頼は `trend_json` の SHA-256 を `trend:<hash>` として記録。旧行で世代を特定できないときは NULL)・`event_index`(依頼したときの出来事の番号)・`label`・`summary`・`item_ids`(材料の記事の id の JSON 配列)は依頼したときの写し(`--force` で trend_json が変わっても、頼んだ出来事のまま)。`UNIQUE (digest_id, generation_key, event_index)` で同じ世代の同じ番号の出来事を 1 件にまとめる。見出しは識別に使わない。旧行の世代は、番号・見出し・要約・材料がヘッダの写し 1 通に一致した場合だけ埋める。複数または一致なしの場合は誤った世代に結び付けないため NULL とする。`status` は requested → running → done / failed(`failure` に失敗の種類。外部由来の本文は残さない)。失敗した行は、もう一度頼めば requested に戻す。`request_callback_id`(migration 037)= ヘッダのボタンで頼んだ(か、受け付け済みと答えた)callback の id。同じ callback の再配達では、失敗して閉じた行を受け付け直さない(dig_queue.now_callback_id と同じ。手で頼む `intel investigate` は残さない)。`telegram`(migration 070)= カードと知らせを Telegram に送るか。0 は外のアプリからだけ頼まれたもので、`message_id`・`sent_at` は空のまま(GH#827)。done の行は `note_markdown`(公開した後も、外のアプリへ渡すために残す。検索で足した投稿は URL だけを、手元の材料は題と URL を載せる。題は分析が付けた日本語の見出しで、見出しが無ければ原題になる。検索した報道の題は、検索の結果のまま載せる。そのため、X の投稿を指す Web の記事や報道では、投稿の文が題に残りうる。GH#762 より前に公開した行は NULL)・`card_text`・`card_json` を先に記帳し、`published_at`・`message_id`・`sent_at` で公開と送信を進める(深掘りの dig_results と同じ流れ)。深掘りの台帳(dig_queue・dig_results)とは混ぜない(記事 1 本を単位にした規則を、出来事の調査に当てないため)
  - `card_json`(migration 062。GH#763)= 外のアプリへ渡すカードの中身。`{"title", "what_happened", "background", "impact", "coverage", "reactions": [{"stance", "summary", "sources"}], "unknowns", "materials": [{"number", "kind", "title", "host", "url", "published_at"}], "materials_summary"}` の形で、文の中の `[番号]` と `sources` は `materials` の `number` を指す。`materials` は根拠に挙げた材料で、1 つも無ければ手元の記事。X の投稿を指す材料の `title` は、手元の記事に分析が付けた日本語の見出しだけを入れ、無ければ null にする。検索で足した投稿や報道の題と、記事の原題は、投稿の文でありうるため。投稿を指すかは、URL と媒体の host で見て、Google ニュースの見出しで媒体の host を取れなかったものも同じ扱いにする。migration 062 より前に作った行は NULL
- `dig_review_calls`(migration 050。GH#474)= 深掘りの別系統の AI のレビューの呼び出しごとに 1 行(失敗も)。`run_id`・`item_id`・`model`・`ok`・`cost_usd`・`created_at` を持ち、応答本文と指摘は残さない。費用の正本で、この段の月の上限(`[dig].review_monthly_cap_usd`。UTC の暦月)と doctor #9 に使う。呼び出しの直後に独立して記帳し、直しや生成物の保存に失敗しても費用を残す。記帳に失敗した item は失敗とし、その実行で次のレビューへ進まない。今すぐの深掘りでは、同じ実行に残る依頼を作らず明朝の深掘りへ回し、今すぐの依頼を閉じる。旧 `dig_results` の正の額は migration で同じ額と日時の 1 行へ移す。旧行のモデルは不明なので `legacy` とする。
- `investigation_x_reads`(migration 036。GH#415 の 3 本目)= 出来事の調査の X の反応の検索の費用の台帳。検索を送るたびに 1 行(失敗も)。`investigation_id`(news_investigations)・`searched_at`(UTC)・`query`(送った語。外部由来の題から LLM が作り、コードが検査したもの)・`status`(pending / ok / failed)・`api_reads`(課金されうる読取の数。200 の応答の data の件数。数が分からない失敗は `[investigate].x_posts` で多めに数える)。送る前に `x_posts` 件の pending の行を書き(予約)、応答の後に ok / failed と実際の数に直す。`searched_at` は予約の時刻で、応答の後に応答を受けた時刻に直す(予約と送信の間に月が変わったら、送った後の月に数える)。送った後に実行が止まっても、pending の行が上限の件数のまま月の合計に数えられる。上限の判定では、前の月の pending の行も今の月に数える(送ったのが月をまたいだ後かもしれないため。doctor #9 は予約した月だけに数える)・`estimated_cost_usd`(`api_reads × [x].unit_price_usd`)。この機能の月の上限(`[investigate].x_monthly_cap_usd`。UTC の暦月)の判定と、doctor #9 の当月の費用に使う(§9)。依頼を頼み直しても行は消さない(読んだ費用は残る)。X の日次の読取上限(collect_runs の当日の合計。設計 02 §2)には数えない(別の上限で止める)
- `analysis_reviews` / `analysis_review_calls`(migration 038。GH#423)= 分析の確かめ(設計 03 §3.6)の台帳。`analysis_reviews` は確かめた分析ごとに 1 行: `analysis_id`(確かめた Codex の analyses の行。UNIQUE = 1 つの分析は 1 回だけ確かめる)・`item_id`・`call_id`(下の呼び出し)・`verdict`(ok / fixed)・`fixed_analysis_id`(fixed のときに足した analyses の行。fixed のときだけ必須)・`changed_fields`(変わった項目の名前の JSON 配列。ItemAnalysis の名前)・`note`(直した理由の 1 文。外部の記事に由来しうる LLM の出力で、配信・ノートには出さない)。`analysis_review_calls` は Claude API の呼び出しごとに 1 行(失敗も): `run_id`・`model`・`ok`・`error_kind`(失敗の種類だけ。応答の本文は書かない)・`item_count`・`input_tokens` / `output_tokens`・`cost_usd`。費用の正本で、この段の月の上限(`[analysis_review].monthly_cap_usd`。UTC の暦月)の判定と doctor #9 に使う(§9)。トークン数が空で額がある行は、応答の usage を受け取れず費用が分からなかった呼び出しで、額は課金されうる最大の額(llm_fallback_calls と同じ。GH#241)。直して足した analyses の行は、今の版では `prompt_version = analyze-review-v004`・`engine = anthropic-api`・`estimated_cost_usd = 0` で、item の最新の分析になる。前の版で足した行の `prompt_version = analyze-review-v001`〜`v003` はそのまま残る。Stage 1 の日次上限の使用量(設計 03 §2 の規則 4)には数えない
- `focus_topics`(migration 039)= 今の重点の話題(設計 03 §4.1)。`status` は candidate / active / dismissed。`dismissed_at` は最後に外した時刻。`dismiss_seq`(migration 054)は外す操作ごとに 1 増える世代で、戻しても減らさない。migration 前の行は 0 から始まる
- `focus_matches`(migration 042。GH#433 の 4 本目)= 今の重点に当たる記事(設計 03 §4.1・§6)。digest の暦日(JST。`digest_date`)と記事ごとに 1 行(UNIQUE)で、`topic_id`(当たった話題)・`reason`(当たった理由の一言。LLM が外部の本文から書いた文で、配信・ノートには出さない)・`run_id`・`prompt_version`。当たらなかった記事は行を作らない。同じ日に選び直すとその日の行を入れ替え、選び直しの LLM が失敗したときはその日の行を使う。ランキングはこの日の当たりのうち digest に出す重点の話題のものだけに点を足す
- `weekly_questions`(migration 044。GH#440)= 週の仮説の問い(設計 03 §4.2)。`week_date`(作った JST の日曜)と `position`(1 から。UNIQUE)・`kind`(interest_shift / fatigue / habit / source / focus / patrol / other)・`question`(LLM が外部の本文をもとに書いた文。送るときに 1 行に潰して escape する)・`evidence_json`(根拠にした材料の写し。`[{"kind": "tg_dig", "title": "…"}, {"kind": "stat"}]` の形で、title は記事や出来事の見出し。外部の本文に由来する。期限なしで残る列なので、見出しの無い X の投稿は title を null にして種類だけを残し、本文の抜粋を入れない(§6。GH#732)。前に入れた分は migration 059 が、`x_` で始まる種類の title を一律に null にして消した)・`run_id`・`prompt_version`・`message_id`(送った Telegram のメッセージ。NULL = まだ送っていない。部分 UNIQUE)・`sent_at`・`focus_topic_id`(migration 045。今の重点ごとにコードが足した問いの話題。LLM が書いた問いは NULL)・`profile_line`(migration 045。関心が移った・飽きたの仮説に LLM が添えた、関心プロファイルに足す 1 行の案。外部の本文に由来する文で、人が承認したときだけ足す)。その週の行があれば、同じ週にもう作らない
- `weekly_answers`(migration 044)= 問いのボタンの答え(`question_id`・`value` = yes / no / unsure)。`focus_dismissed_at`(migration 048)は、その答えが話題を外した時刻の写し。`focus_dismiss_seq`(migration 054)は、その操作で進んだ `focus_topics.dismiss_seq` の写し。答えが外していない場合と migration 前の答えは NULL。訂正時は世代がある答えだけを照合する。追記だけで、押し直しは新しい行にして、集計は最新(created_at・id の新しい行)を採る(signals と同じ)
- `focus_x_slots`(migration 046。GH#433 の 6 本目)= 今の重点で X の検索の枠を 1 本入れ替える案(設計 03 §4.1・02 §2)。`topic_id`・`activated_at`(案を出した重点の入り。`focus_topics.activated_at` の写し。`(topic_id, activated_at)` は UNIQUE で、同じ入りには 1 回だけ聞く)・`query`(話題の検索の語から作って検査を通した検索の文。外部の本文に由来する。人が承認する文と収集が送る文は同じ)・`status`(proposed = 案を作った・送った / approved = 入れ替え中 / declined = 入れない / expired = 答える前に重点から外れた / reverted = 元に戻した)・`slot` と `replaced_query`(承認したときの、入れ替えた枠の番号と元の文。approved と reverted のときだけ)・`message_id`(送った案のメッセージ。部分 UNIQUE)・`shown_slots`(案を送ったときに並べた config の枠の写し。JSON の配列。`message_id` と一緒に入る)・`sent_at`・`decided_at`・`reverted_at`(reverted のときだけ)。approved と proposed は、それぞれ同時に 1 行まで(部分 UNIQUE)
- `weekly_profile_proposals`(migration 045。GH#440 の 2 本目)= 関心プロファイルに足す案(設計 03 §4.2・04 §3)。問いごとに 1 行(`question_id` UNIQUE)。⭕ そう を記録したときに作る。`section`(up = ↑ 上げる / down = ↓ 下げる)と `line` は送ったときの写しで、承認したときはこの写しを足す・`status`(proposed = 承認待ち / applied = 足した / declined = やめた。やめた後に足すことはできる)・`message_id`(送った案のメッセージ。NULL = まだ送れていない。部分 UNIQUE)・`sent_at`・`decided_at`(proposed の間は NULL)
- `weekly_question_notes`(migration 044)= 問いへのリプライ(補足)。`question_id`・`note`・`chat_id`・`message_id`(同じリプライの再配達は `(chat_id, message_id)` の UNIQUE で 1 回だけ記録する。item_notes と同じ。GH#193)。本人の文章で、次の週の材料に入れる
- `item_translations`(migration 058。GH#719)= 記事の和訳(設計 06 §10)の依頼と結果。1 回の依頼が 1 行。`item_id`・`reply_to_message_id`(返信先のメッセージ。migration 069 から空にでき、空 = 外のアプリからの依頼で、Telegram に送らないので `sent_at` も空のまま。GH#826)・`status`(requested → running → done / failed)・`failure`(失敗の種類。例外の型名か `interrupted` / `no_source` / `empty` / `expired`。外部由来の本文は残さない)を持つ。失敗した行を除いて、同じ記事の同じメッセージの依頼は 1 行だけ(部分 UNIQUE)。外のアプリからの依頼は、終わっていないものを記事ごとに 1 行だけにする(別の部分 UNIQUE)。失敗した行は残し、頼み直しは新しい行にする。1 日の上限は、失敗した分も含めた受け付けの数(`requested_at` を JST の暦日で数える)で判定するため
  - `translation_ja` は送る前に記帳し、送信に失敗しても LLM を呼び直さない。`sent_parts` は送り終えた通数で、途中で送れなくなったら続きから送る。`sent_at` は和訳か、作れなかった知らせを送り終えた時刻
  - `translated_at` は訳した時刻。同じ記事のほかの依頼や深掘りの対訳を使い回したときは、元の時刻を写す。使い回しで、§6 の削除ジョブが消す時期を延ばさないため
- `reply_targets`(migration 073。GH#841)= 1 つの記事について送ったメッセージ(🇯🇵 和訳・追い掛けの 📖 詳しく・夜の追い掛け。追い掛けは GH#844)と、その記事の対応。1 通が 1 行で、`chat_id` と `message_id` の組が主キー(message_id は chat ごとの番号)。リプライを記事に帰属させるために使う(設計 04 §5)。`dig_result_id` は深掘りカードから送った和訳のカードで、ほかは NULL
  - 送れた後に 1 通ずつ書く。書けなくてもログに残すだけにして、送り直さない
  - 対応が無い通へのリプライは、どの記事か分からないので、最新のダイジェストへの感想として残す(設計 04 §5。GH#844)。対応が無いのは、書けなかった通、Telegram が受け取った後に応答を失った通(番号が分からない)、対応を残し始める前に送った通
  - `intel translate`(記事と追い掛けの和訳)は受信デーモンと別のプロセスなので、Telegram が届けてから、応答が戻って対応を書くまでに受けたリプライも、対応が無い通と同じになる。送った後に番号を残す `digest_messages` や `dig_questions` と同じ形で、待ち合わせない。カードの和訳・📖 詳しく・追い掛けは、受信デーモンが送って書いてから次の update へ進むので、この間は無い
  - 作れなかった・送りきれなかったという知らせは残さない。「もう一度」のようなリプライを、その記事への感想にしないため(行き先の決まらないリプライとして、最新のダイジェストへの感想になる)
  - 本文を持たないので、purge の対象にしない
- `item_keeps`(migration 060。GH#757)= 「⭐ 保存版」にした記事(設計 06 §11)。`item_id`(主キー。1 つの記事に 1 行)と `kept_at`(保存版にした時刻)を持つ。ボタンの付くどのメッセージから押しても同じ行になり、外すと行を消す。`signals` には書かないので、KPI、ソースの健康診断、今の重点、週の仮説の問いには影響しない。期限は無く、削除ジョブ(§6)の対象にしない
- `reader_operations`(migration 067。GH#824)= 外のアプリから受け取った操作の結果(設計 07 §11)。`operation_id`(主キー。相手が付けた id)・`kind`(操作の種類)・`refused_reason`(断った理由。受け付けたなら NULL)・`processed_at` を持つ。操作の書き込みと同じトランザクションで入れ、同じ id が 2 度届いたら、実行せずにこの結果を返す。どの記事への操作かと、利用者の文は入れない。期限は無く、削除ジョブ(§6)の対象にしない。消すと、遅れて届いた同じ操作をもう一度実行するため
- `item_skips`(migration 068。GH#825)= 外のアプリで「見送る」にした記事。`item_id`(主キー)と `skipped_at` を持つ。後から反応(`signals` の `reaction`)が付くと、同じトランザクションで行を消す
- `news_choices`(migration 068。GH#825)= 今日の IT ニュースの出来事の「気になる」と「見送る」。`digest_id` と `event_key`(見出し・要約・材料の記事から作る hash)の組が主キーで、`choice`(`useful` か `skip`)と `chosen_at` を持つ。番号ではなく中身で持つのは、配信を作り直すと同じ番号が別の出来事を指しうるため。前の中身に付けた行は残り、一覧には出ない
  - 2 つの表は `intel reader` だけが読む。`signals` に書かないので、KPI・ソースの健康診断・今の重点・週の問い・記事選びには影響しない。期限は無く、削除ジョブ(§6)の対象にしない
- sources の行 `hn:focus`(GH#433 の 5 本目)= 今の重点の検索の語で Hacker News を検索した記事の帰属先(設計 02 §6)。type は rss(本文の抽出・保存の期間・ノートへの書き出しが RSS の記事と同じ)、config は `{"mode": "hn_focus"}`、enabled=0(collect の段では回さない。`x:bookmark` と同じ)。migration は無く、focus_collect 段が初めて走るときに作る。同じ名前で別の形の行があれば、記事を混ぜずに段の失敗にする

## 8. digests

- 1 暦日(JST)1 行、`digest_date` UNIQUE。再生成は同日行を置換(`INSERT OR REPLACE`)ではなく、生成済みなら skip を既定とし `--force` で置換。理由: 朝バッチの多重起動(launchd のまとめ実行)で二重配信しないための冪等キー。朝バッチで analyze 段か extract 段が失敗し、載せる記事が無い日は行を作らない(障害の空を「該当なし」として確定すると、同じ日の再実行が skip するため。設計 00 §6・GH#191)。
- `item_ids` は配信順の JSON 配列。KPI の分母・ソース別ピボットは `json_each(item_ids)` で items に結合する。
- `trend_markdown`(migration 003。GH#75)= その日の冒頭の節(GH#413 から「📰 今日の IT ニュース」)のプレーンテキスト。リンクを含まない。NULL = 節なし(対象が少ない・synthesis の失敗・degraded 配信。設計 03 §3.5)。
- `focus_json`(migration 040。GH#433)= digest を作ったときの今の重点(設計 03 §4.1)。`{"topics": [{"topic_id", "name", "subjects"}]}`(重みの高い順)。`[focus].enabled` の日だけ digest 段が写す。NULL = 重点が無い日、off の日、この列より前の digest。名前は外部の本文から LLM が作った文で、出す側で escape する(設計 04 §2)。
- `trend_json`(migration 034。GH#413)= 冒頭の節の出来事と、リンクにする記事の id。`{"events": [{"label", "summary", "item_ids", "source_ids"}]}`(出来事の大きい順)。`source_ids` は出来事を報じた記事の id(リンクにしない分も含めて最大 8 件。出来事の調査の材料。GH#415)で、`item_ids` はその中から選ぶ。読むときは、`source_ids` に無いリンクの記事も材料に足す。`source_ids` の無い前の digest では、リンクの記事だけが材料になる。URL は持たず、Telegram の配信のときに items の正規 URL を引く。NULL = 構造なし(節なし、またはこの列より前の digest。前の digest の配信は trend_markdown の文で出す)。
- `bookmark_item_ids`(migration 008。GH#99)は「🔖 保存」節に載せたブックマーク item の JSON 配列(保存順)。ランキング外の must-include 別枠で、`item_ids` とは重ならない。KPI の分母(item_count / json_each(item_ids))には含めない。
- `delivery_status` で watchdog(digest 未生成・未送検知)が判定する。`status='degraded'` は LLM 全滅時(当日に分析された候補の最新の分析がすべて degraded。GH#175)のタイトルのみ配信。

## 9. コスト記録

- LLM: `analyses.engine / model / input_tokens / output_tokens / estimated_cost_usd`。サブスク枠(codex-cli / claude-cli)は 0 を記録し、トークン数だけ残す(API 切替時の試算材料。クォータ消費率の表示は未実装 = 拡張点)。
- X API: `collect_runs.api_reads × 単価(config、Day 0 実測値)` を `estimated_cost_usd` に記録。失敗の行(`status='error'`)も、それまでに読んだぶんを記録する(部分取得のあとの失敗 = GH#183・GH#182、途中の 401/403 と保存の失敗 = GH#178。X の日次の読取上限の当日の使用量にも使う。設計 02 §2)。S1b の興味シグナル取込は `x_signal_runs` に同形で記録(GH#58)。興味シグナルの費用には、応答の `includes` の物(expansions で返るユーザー・ポストなど)の数 × 種類ごとの単価を足す(GH#386。X の従量課金が 2026-11-22 から数えるため。数は列に持たない。設計 02 §2)。
- Claude API(GH#153・#156): 深掘りのレビューは `dig_review_calls.cost_usd`(migration 050。呼び出しごと)、主のエンジンが失敗したときの予備は `llm_fallback_calls`(migration 018。1 呼び出し = 1 行。段・朝バッチの run_id・モデル・主の失敗の種類(`skipped` = 主を飛ばした)・予備が答えたか・トークン数・見積もり額。予備も失敗した呼び出しも残す)。予備の月の上限の判定にも使う(UTC の暦月)。トークン数が空で額がある行は、応答の usage を受け取れず費用が分からなかった呼び出しで、額は課金されうる最大の額の見積もり(GH#241。設計 00 §5)。
- Claude API の記帳の限界(GH#619。ユーザーの判断。2026-12-07): `analysis_review_calls`・`llm_fallback_calls`・`dig_review_calls` は呼び出し後に費用を記帳する。呼び出しから記帳までにプロセスが止まると、その 1 回の費用は台帳に残らず、月の上限判定と doctor #9 の当月費用が実際より少なくなる。呼ぶ前に上限額を予約し、後で実額に直す行は持たない。停止がこの数秒間に重なる場合だけで、取りこぼすのは 1 回分(平均で数セント)に限られるため。予備の月の上限で枠を予約しない判断(設計 00 §5。GH#576。2026-12-06)と同じ考え方。
- 出来事の調査の X の反応(GH#415 の 3 本目): `investigation_x_reads` に検索 1 回 = 1 行(§7 末尾)。
- 分析の確かめ(GH#423): `analysis_review_calls` に Claude API の呼び出し 1 回 = 1 行(§7 末尾)。
- `intel doctor` の月次見込み = 当月 `sum(analyses.estimated_cost_usd) + sum(dig_review_calls.cost_usd) + sum(llm_fallback_calls.cost_usd) + sum(analysis_review_calls.cost_usd) + sum(collect_runs.estimated_cost_usd) + sum(x_signal_runs.estimated_cost_usd) + sum(investigation_x_reads.estimated_cost_usd)` の日割り外挿(月は UTC の暦月)。X の額には出来事の調査の分を添える(`X $… (うち出来事の調査 $… / 上限 $5)`)。LLM の額には分析の確かめの分を添える(`LLM $… (うち分析の確かめ $… / 上限 $30)`)。

## 10. マイグレーション運用

- `migrations/NNN_name.sql`(3桁ゼロ埋め連番・欠番禁止)。自前ランナー(`app/db.py`)が `schema_migrations(version INTEGER PRIMARY KEY, filename TEXT, applied_at TEXT)` を台帳に、未適用分を番号順に **1 ファイル = 1 トランザクション**(`BEGIN IMMEDIATE`)で適用する。
- CLI 起動時(collect/run 等)に自動適用、`intel doctor` は未適用の有無と台帳の不整合(ファイルに無い適用済み番号・filename の不一致。自動適用は起動を拒否する)を表示。理由: 単一ユーザー・単一ホストでは適用忘れによる稼働停止の方が怖い。
- **本番の DB には、本番の checkout からだけ適用する**(`app/production.py`。GH#745)。DB の既定の場所はどの checkout から動かしても同じなので、開発用の worktree や clone で CLI を 1 回動かすと、未 merge の migration が本番の DB に当たる。本番のコードは台帳に知らない番号があると起動しないので、次の朝バッチから止まる。未適用があるときだけ次の 2 つを調べ、当てはまらなければ退避も適用もせずに `MigrationError` で止める。
  - 本番の DB = 既定の設定(`~/.config/intel/config.toml`)が指す DB(`[storage].db_path`、未設定なら既定の場所)。launchd の 2 ジョブが使うものと同じ。相対 path なら、plist の `WorkingDirectory` を起点に解く。ほかの DB には、どの checkout からでも適用する。
  - 本番の checkout = `~/Library/LaunchAgents/` に配置した 2 ジョブの plist の `WorkingDirectory`。どちらかと同じ directory なら適用する。plist が無い・読めない・場所が絶対 path でない・指す directory が無いときは、本番の場所が分からない。このときは linked worktree(`.git` がファイル)だけを止め、通常の checkout は通す。初回のセットアップと新しい machine での復旧は、launchd に登録する前に DB を作るため。
  - 残ること: 本番の checkout で branch を切り替えた場合と、この検査より古いコードの checkout は止められない。止めるのは migration だけで、開発用の checkout の CLI が本番の DB と Telegram を使うこと自体は変わらない。
- 台帳の読み取りから退避・印の管理・適用までを、DB の隣の `<DB>.migrate.lock`(既定 `intel.db.migrate.lock`)の flock で直列化する(GH#200)。朝バッチと `intel answer` などの起動が重なっても、後から来た方は先の適用が終わるまで待ってから台帳を読むので、同じ migration を流し直して起動に失敗しない(適用済みなら退避・適用せず、`.bak` も取り直さない)。SQLite のロックは 1 トランザクションの間しか続かず、ファイルごとの適用をまたげないため専用のファイルを使う。
- **forward-only(down なし)**。未適用があり、DB の隣に `<DB>.migrate.incomplete`(既定 `intel.db.migrate.incomplete`)が無いときは、backup API で `<DB>.bak`(既定 `intel.db.bak`)へ一貫したスナップショットを取る。その後に印を作って適用を始める。途中で失敗したら印を残し、次の起動では `.bak` を上書きせず、再試行前の DB を `<DB>.bak.retry`(既定 `intel.db.bak.retry`)に取る。新しい群を始めるときは前の群の `.bak.retry` を消すため、`.bak.retry` があるのはその群を再試行したときだけ。群の未適用分が無くなれば印を消す。単純なファイルコピーでは WAL に未反映の分を取りこぼしうるため、退避には backup API を使う。理由: 個人運用ではロールバック SQL の保守より単一ファイルコピー復元が確実。
- 群が完了した後、最初に成功した日次バックアップで `.bak` と `.bak.retry` を消す。今回の snapshot 開始前に更新されたコピーだけを対象とする。`<DB>.migrate.incomplete` があれば残す。判断と削除は `<DB>.migrate.lock` を持つ間に行い、新しい群のコピーを誤って消さない(GH#598、2026-12-09 の判断)。
- 適用済みファイルは編集禁止。修正・変更は必ず新番号のファイルで行う。

## 11. 拡張点(実装しない。必要時にマイグレーション追加)

- FTS5 による全文検索(documents に外部コンテンツテーブル)/ digest_items 結合表 / signals の Obsidian 反映用カラム / ランキング自動調整の特徴量列 / `analyses.entities`。いずれもフェーズ2の判断まで作らない。
