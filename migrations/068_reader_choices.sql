-- GH#825: 外のアプリでの振り分け(ADR 0008 の決定 7。設計 07 §11)。反応(signals)には書かない。
-- 集計(KPI・今の重点・週の問い)と記事選びは、どちらの表も読まない。
--
-- 記事の「見送る」= 見たうえで選ばなかった。後から反応が付けば、行を消す(👎 とは別の記録)。
CREATE TABLE item_skips (
  item_id     INTEGER PRIMARY KEY REFERENCES items(id),
  skipped_at  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
) STRICT;

-- 今日の IT ニュースの出来事の「気になる」と「見送る」。後から選んだ方で書き換える。
--   event_key  出来事の中身(見出し・要約・材料の記事)の hash(app/news_choice.py)。配信を作り直すと
--              同じ番号が別の出来事を指しうるので、番号では持たない
CREATE TABLE news_choices (
  digest_id  INTEGER NOT NULL REFERENCES digests(id),
  event_key  TEXT    NOT NULL,
  choice     TEXT    NOT NULL CHECK (choice IN ('useful', 'skip')),
  chosen_at  TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
  PRIMARY KEY (digest_id, event_key)
) STRICT;
