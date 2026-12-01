-- 週の答えが話題を外した時刻。手で外した話題や、手で外し直した話題は答えの修正で戻さない。
-- NULL はこの答えでは外していないことを表す。既存の行は NULL のままにする。
ALTER TABLE weekly_answers ADD COLUMN focus_dismissed_at TEXT;
