-- GH#781: 興味シグナルは、1 つの種類だけが失敗しても実行は ok になる(設計 02 §2 の障害隔離)。種類ごとの
-- 失敗が続いていることを週 1 回の健康診断で知らせるために、試した種類と成否を残す。
-- {"bookmark": "failed", "like": "ok"} の形。枠が無く試さなかった種類は入れない。NULL = この migration より前の行。
ALTER TABLE x_signal_runs ADD COLUMN outcomes TEXT
  CHECK (outcomes IS NULL OR json_valid(outcomes));
