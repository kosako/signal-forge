"""これまでの深掘りの解説を、vault のノートから DB へ取り込む(GH#764・ADR 0008 の決定 4)。

GH#762 より前に公開した解説の全文は、vault にしか無い。ノートを読み、作ったときの本文だけを
`dig_results.kept_note_markdown` に入れる。手で 1 回だけ動かす。ノートは書き換えない。

- 入れるのは本文だけ。frontmatter(本人が status を直す)と、手書き欄から後ろは入れない。今の解説は
  frontmatter から始まる文で記帳するので、取り込んだ行は先頭で見分けられる(戻すときに使う。
  runbook §23)
- X の投稿の解説からは、投稿を写した引用の節と、レビューの指摘の行を除く。code が書いた形と
  数が合わないノートは、取り残しがありうるので取り込まない
- 対訳は取り込まない。期限(`cache_ttl_days`)で消すものなので、入れてもすぐに消える
"""

from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass, field

from app.config import Config
from app.dig_publish import DEEPDIVE_FOLDER
from app.export.neutralize import neutralize_markdown
from app.normalize import is_x_url
from app.note_body import EXPLAINER_TAIL, explainer_body, split_frontmatter
from app.vault_dir import VaultDir, folder_dir, open_regular
from app.vault_guard import VaultGuard, VaultStalled

# 引用の節(deepdive._with_quotes_section)。引用も一言も 1 行で、組ごとに空行で区切る
_QUOTES_HEADING = "## 原文から"
_QUOTES = re.compile(
    rf"^{_QUOTES_HEADING}\n\n(?:> [^\n]+\n\n→ [^\n]+(?:\n\n|\n?\Z))+", re.MULTILINE
)
# レビューの指摘の行(deepdive._review_callout)
_FINDING = re.compile(r"> \d+\. ")


class _Unusable(Exception):
    """取り込まない理由(利用者に見せる文)。"""


@dataclass
class ImportReport:
    imported: list[int] = field(default_factory=list)  # dig_results.id
    skipped: dict[str, list[int]] = field(default_factory=dict)  # 理由 → dig_results.id

    def skip(self, reason: str, ids: list[int]) -> None:
        self.skipped.setdefault(reason, []).extend(ids)


def import_explainers(
    conn: sqlite3.Connection, config: Config, vault: VaultGuard, *, write: bool
) -> ImportReport:
    """解説の全文が DB に無い行へ取り込む。write でなければ、読んで数えるだけ。

    1 件ずつ記帳するので、途中で止めても、もう一度動かせば残りから続く。
    """
    rows = conn.execute(
        """
        SELECT r.id, r.item_id, r.note_name, r.review_findings, items.canonical_url
        FROM dig_results AS r JOIN items ON items.id = r.item_id
        WHERE r.kept_note_markdown IS NULL AND r.published_at IS NOT NULL
          -- 取り下げた記事の文を、消した後に戻さない(設計 01 §6)
          AND r.item_id NOT IN (SELECT ref_id FROM withdrawals WHERE kind = 'item')
        ORDER BY r.id
        """
    ).fetchall()
    folder = folder_dir(config, DEEPDIVE_FOLDER)
    report = ImportReport()
    for index, row in enumerate(rows):
        try:
            text = vault.call(lambda name=row["note_name"]: _read(folder, name))
            body = _original_body(text, row)
        except VaultStalled:
            report.skip("vault が応答しない", [rest["id"] for rest in rows[index:]])
            break
        except FileNotFoundError:
            report.skip("ノートが無い(動かした・消した、または vault が見えない)", [row["id"]])
        except (OSError, UnicodeDecodeError) as e:
            report.skip(f"ノートを読めない({type(e).__name__})", [row["id"]])
        except _Unusable as e:
            report.skip(str(e), [row["id"]])
        else:
            if write:
                conn.execute(
                    "UPDATE dig_results SET kept_note_markdown = ?"
                    " WHERE id = ? AND kept_note_markdown IS NULL",
                    (body, row["id"]),
                )
            report.imported.append(row["id"])
    return report


def _read(folder: VaultDir, note_name: str) -> str:
    with folder.opened() as dir_fd:
        fd = open_regular(dir_fd, f"{note_name}.md")
    with open(fd, encoding="utf-8") as f:
        return f.read()


def _original_body(text: str, row: sqlite3.Row) -> str:
    """ノートから、作ったときの本文を取り出す(X の投稿では、投稿を写した所を除く)。"""
    head, rest = split_frontmatter(text)
    if not {"kind: deepdive", f"id: {row['item_id']}"} <= set(head.splitlines()):
        raise _Unusable("この深掘りのノートではない(frontmatter の id と kind が違う)")
    body, tail, _ = rest.partition(EXPLAINER_TAIL)
    if not tail:
        raise _Unusable("手書き欄の始まりが見つからない")
    if is_x_url(row["canonical_url"]):
        body = _without_excerpts(body, len(json.loads(row["review_findings"] or "[]")))
    body = neutralize_markdown(body).strip("\n")
    if not body or explainer_body(body) != body:
        raise _Unusable("本文が無いか、frontmatter のように始まる")
    return body


def _without_excerpts(body: str, findings: int) -> str:
    """引用の節と、末尾のレビューの記録にある指摘の行を除く。"""
    body = _QUOTES.sub("", body)
    if _QUOTES_HEADING in body.splitlines():
        raise _Unusable("引用の節の形が違う(X の投稿)")
    lines = body.rstrip("\n").split("\n")
    start = len(lines)
    while start and lines[start - 1].startswith(">"):
        start -= 1
    kept = [line for line in lines[start:] if not _FINDING.match(line)]
    if len(lines) - start - len(kept) != findings:
        raise _Unusable("レビューの指摘の数が合わない(X の投稿)")
    return "\n".join(lines[:start] + kept)
