-- 外す操作ごとに世代を進める。時刻が同じ秒でも別の操作として扱う。
-- 既存の答えは操作の世代を確定できないため NULL のままにする。
ALTER TABLE focus_topics ADD COLUMN dismiss_seq INTEGER NOT NULL DEFAULT 0;
ALTER TABLE weekly_answers ADD COLUMN focus_dismiss_seq INTEGER;
