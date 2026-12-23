-- 週の問いの根拠(weekly_questions.evidence_json)から、X の投稿の本文を消す(GH#732)。見出しの無い
-- X の投稿は、title に本文の抜粋が入っていた。X の本文は 7 日で消す決まり(設計 01 §6)なのに、この
-- 列は purge の対象でなく、期限なしで残っていた。残った title が見出しか本文かは後から見分けられない
-- ので、x_ で始まる種類の title を一律に null にする。件数は種類から数えるので、失うのは過去の週の
-- 表示に出る例だけ。
-- JSON として読めない行と配列でない行は、変えずに残す。json_each と json_type は読めない JSON で
-- エラーになり、ここで止まると朝バッチと受信デーモンが起動できないので、上から順に評価される CASE で
-- 先に除く。
UPDATE weekly_questions
SET evidence_json = (
  SELECT '[' || group_concat(
    CASE WHEN json_extract(evidence_json, e.fullkey || '.kind') GLOB 'x_*'
         THEN json_replace(evidence_json -> e.fullkey, '$.title', NULL)
         ELSE evidence_json -> e.fullkey
    END, ',' ORDER BY e.key) || ']'
  FROM json_each(evidence_json) AS e
)
WHERE EXISTS (
  SELECT 1
  FROM json_each(CASE WHEN NOT json_valid(evidence_json) THEN '[]'
                      WHEN json_type(evidence_json) = 'array' THEN evidence_json
                      ELSE '[]' END) AS e
  WHERE json_extract(evidence_json, e.fullkey || '.kind') GLOB 'x_*'
    AND json_type(evidence_json, e.fullkey || '.title') <> 'null'
);
