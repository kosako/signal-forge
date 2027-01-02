"""Obsidian export — Vault への蓄積層(設計 04 §7)。

- Daily/(digest 全文+wikilink)と Items/(1 item 1 ノート)を出力する
- frontmatter は YAML シリアライザで生成(外部由来文字列による構造破壊・キー偽造の防止)
- 再生成は GENERATED マーカー内のみ置換。手書きメモとユーザーの frontmatter の行は元の文字列の
  まま残し、マーカー欠損時・読めないノートは上書きせず .conflict.md を並置(fail-safe)
- 書込は一時ファイル→rename のアトミック書き(同期ツールとの競合対策)。rename の直前に
  読み取り後の変更を確かめ、変わっていれば上書きしない(GH#189)
- 読み書きは vault の実体から 1 段ずつ symlink を辿らずに開いたフォルダの中で行う(途中の
  フォルダが外への symlink なら書かない。ノートが symlink なら辿らずに新版を退避する。GH#204)
- X 由来は抜粋を出力しない(恒久保存層に本文を置かない。Issue #2 の確定ポリシー)
- GENERATED 領域に書く内容(要約・抜粋など untrusted な文を含む)は、画像の埋め込みを
  リンクに変え、生の HTML を escape してから書く(開いただけで外部を読みに行かない。GH#377)
- vault へのアクセス(フォルダを開く・一覧・ノートの読み書き)は 1 回ごとに時間の上限を付け、
  DB の読み書きは呼び出し側のスレッドに残す(macOS のプライバシーの確認待ちで朝バッチの後続の
  段を止めない。見切ったスレッドの遅れた書き込みは export のロックで別の実行と重ねない。GH#341)
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import sqlite3
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from functools import partial
from itertools import chain
from pathlib import Path

import yaml

from app.config import Config
from app.export.neutralize import neutralize_markdown
from app.jst import JST
from app.language import language_mark
from app.models import EXTRACTION_FAILED_NOTE
from app.vault_dir import (
    VaultDir,
    VaultPathError,
    create_temp,
    entry_exists,
    folder_dir,
    open_regular,
)
from app.vault_guard import VAULT_TIMEOUT_S, VaultGuard, VaultStalled, VaultWriteLock
from app.withdrawals import withdrawn_item

GENERATED_BEGIN = "<!-- GENERATED:BEGIN -->"
GENERATED_END = "<!-- GENERATED:END -->"

EXCERPT_MAX_CHARS = 300  # RSS/manual の抜粋の長さ(恒久保存は要約が正本で、抜粋は補助)

_FORBIDDEN_IN_SLUG = re.compile(r'[/\\:*?"<>|#^\[\]\s]+')
_RARE_BREAKS = "\x85\u2028\u2029"  # YAML だけが改行として扱う文字
# 最初の `---` の行で閉じる(中身は空でもよい)。`---` で始まる別の形の行か、LF・CRLF でない改行が
# あれば、どこで閉じるか決められないので合わない(本文にある後ろの `---` まで進まない)
_FRONT_MATTER = re.compile(rf"\A---\r?\n((?:(?!---)[^\r\n{_RARE_BREAKS}]*\r?\n)*)---\r?\n")
# 複数行の文(YAML の `|`・`>`)の書き始めの行。コメントの無いものだけに合う
_BLOCK_SCALAR = re.compile(r"[|>][0-9+-]*[ \t]*\r?\n")
# Items ノートのファイル名の形(`YYYYMMDD-{item_id}-{slug}.md`)
_ITEM_NOTE_FILE = re.compile(r"\d{8}-\d+-.*\.md")

# ユーザー所有キー: 生成側は初期値を置くだけで、再生成時に上書きしない(設計 04 §7)
_USER_OWNED_KEYS = ("reaction",)

# export の書き込みのロック(GH#341)。DB の隣の `<DB>.export.lock`(deliver.lock と同じ名付け)
EXPORT_LOCK_SUFFIX = ".export.lock"
# 別の実行のロックを待つ上限。ふだんの export は 1 秒もかからず、超えるのは見切ったスレッドが
# 残っているとき(vault が応答しないまま)なので、vault の上限と同じ長さで諦める
_EXPORT_LOCK_WAIT_S = VAULT_TIMEOUT_S


class ExportError(Exception):
    """Vault 未設定・書込不能。watchdog 通知対象(設計 04 §8)。"""


def export_digest(
    conn: sqlite3.Connection,
    config: Config,
    digest_id: int,
    logger: logging.Logger,
    *,
    run_id: str | None = None,
    # vault へのアクセスの時間の上限(GH#341。None = 既定の上限。朝バッチは追いパスと共有する)
    vault: VaultGuard | None = None,
) -> None:
    """その日の digest の Daily ノートと、載せた item の Items ノートを書く。

    vault が応答しなければ、上限の時間で見切って ExportError にする(書けなかったノートは
    同じ日の `intel run` の再走で書く。GH#341)。
    """
    if config.obsidian.vault_path is None:
        raise ExportError("[obsidian].vault_path が未設定(宿題 H4)。export できない")
    daily_dir = folder_dir(config, "Daily")
    items_dir = folder_dir(config, "Items")

    # ノートの読み書きは vault-io のスレッドで、ノートの内容の組み立て(DB)はこのスレッドで行う
    with _export_vault(conn, vault or VaultGuard()) as io:
        digest = conn.execute("SELECT * FROM digests WHERE id = ?", (digest_id,)).fetchone()
        if digest is None:
            raise ExportError(f"digests.id={digest_id} がない")
        # 🔖 保存節の item(GH#99)も配信 item と同様に Items ノート化する(=「保存」の実体)
        # 1 件ずつ読む(前のノートを書いている間に取り下げた記事を書かない。設計 07 §7)
        rows = (row for i in _digest_item_ids(digest) for row in _load_items(conn, [i]))
        # 既にある Items ノートを item ごとに使う(後日の保存節への再掲で別日付を作らない。GH#242)
        existing_notes = io.call(partial(_prepare_dirs, items_dir, daily_dir))
        items = 0
        conflicts = 0
        for row in rows:
            note_name, note_date = _item_note_target(existing_notes, row, digest["digest_date"])
            items += 1
            if not io.call(
                partial(
                    _write_note,
                    items_dir,
                    f"{note_name}.md",
                    _item_frontmatter(row, note_date),
                    _item_generated_body(row, _load_notes(conn, row["item_id"])),
                    logger=logger,
                    run_id=run_id,
                )
            ):
                conflicts += 1

        daily_front, daily_body = _daily_note_content(
            conn, digest, _daily_wikilinks(conn, digest, existing_notes)
        )
        if not io.call(
            partial(
                _write_note,
                daily_dir,
                f"{digest['digest_date']}.md",
                daily_front,
                daily_body,
                logger=logger,
                run_id=run_id,
            )
        ):
            conflicts += 1

    if conflicts:
        logger.warning(
            f"更新できないノートの新版 {conflicts} 件を .conflict.md に退避(理由は前の WARN)",
            extra={"run_id": run_id, "stage": "export"},
        )
    logger.info(
        "export 完了",
        extra={"run_id": run_id, "stage": "export", "extra": {"items": items}},
    )


def note_projection_date(conn: sqlite3.Connection, item_id: int) -> str | None:
    """item への感想を Items ノートへ投影するときの digest_date。投影の対象外なら None。

    追いパス(export_pending_notes)が感想を投影するのは、digest に記事メッセージとして送った
    item だけ(台帳 digest_messages の記事の行が手がかり。--force の置換で印を付けた前の世代の
    行も含む。GH#190)。🔖 保存節にだけ載った X ブックマークや digest に載っていない item への
    感想は item_notes に残るが、ノートには出ない(設計 04 §5)。取り下げた記事の感想も出さない
    (人が消したノートを作り直さない。設計 07 §7)。日付は最初に送った digest の日で、
    実際の出力先は _item_note_target が item の既存のノートを優先して決める(GH#242)。
    poller の受け付けの案内も、この判定で Obsidian への反映を約束するかを決める(GH#229)。
    """
    row = conn.execute(
        "SELECT MIN(digests.digest_date) AS digest_date FROM digest_messages "
        "JOIN digests ON digests.id = digest_messages.digest_id "
        f"WHERE digest_messages.item_id = ? AND NOT {withdrawn_item('digest_messages.item_id')}",
        (item_id,),
    ).fetchone()
    return row["digest_date"]


def export_pending_notes(
    conn: sqlite3.Connection,
    config: Config,
    logger: logging.Logger,
    *,
    run_id: str | None = None,
    # vault へのアクセスの時間の上限(GH#341。None = 既定の上限)
    vault: VaultGuard | None = None,
) -> None:
    """未反映の感想を該当ノートへ投影する(item = GH#92 / digest = GH#96)。

    item 感想を投影するのは、digest に記事メッセージとして送った item だけで、item ノート名の
    digest_date も digest_messages → digests で解決する(note_projection_date。export は deliver
    より前段だが、記事メッセージへのリプライが付く時点でその item は配信済み)。--force の置換で
    印を付けた前の世代の行も含めるので、再選抜で外れた記事の感想も投影先を失わない(GH#190)。
    その名前のノートが無ければ、export_digest と同じく item の既存のノートへ投影する(GH#242)。
    digest 感想は digests.digest_date で直接 Daily を特定する。
    再描画は GENERATED 領域のみ = 手書き領域は既存契約どおり保全。
    vault が応答しなければ、上限の時間で見切って ExportError にする。書けたノートの感想だけを
    反映済みにし、残りは次の実行で書く(GH#341)。
    """
    if config.obsidian.vault_path is None:
        raise ExportError("[obsidian].vault_path が未設定(宿題 H4)。export できない")
    if (
        not conn.execute(
            "SELECT 1 FROM item_notes "
            "JOIN digest_messages ON digest_messages.item_id = item_notes.item_id "
            "JOIN digests ON digests.id = digest_messages.digest_id "
            "WHERE item_notes.exported_at IS NULL "
            f"AND NOT {withdrawn_item('item_notes.item_id')} LIMIT 1"
        ).fetchone()
        and not conn.execute(
            "SELECT 1 FROM digest_notes "
            "JOIN digests ON digests.id = digest_notes.digest_id "
            "WHERE digest_notes.exported_at IS NULL LIMIT 1"
        ).fetchone()
    ):
        return
    items_dir = folder_dir(config, "Items")
    daily_dir = folder_dir(config, "Daily")
    conflicts = 0
    # ノートの読み書きは vault-io のスレッドで、反映済みの記帳(DB)はこのスレッドで行う
    with _export_vault(conn, vault or VaultGuard()) as io:
        pending, pending_digests = _pending_note_targets(conn)
        if not pending and not pending_digests:
            return
        existing_notes = io.call(partial(_prepare_dirs, items_dir))
        for entry in pending:
            rows = _load_items(conn, [entry["item_id"]])
            if not rows:
                # 分析行が無い item(通常経路では起きない)か、前のノートを書いている間に
                # 取り下げた記事。分析行が無いだけなら、翌 run で再試行
                logger.warning(
                    "感想の投影先 item が解決できない",
                    extra={"run_id": run_id, "stage": "export", "item_id": entry["item_id"]},
                )
                continue
            row = rows[0]
            note_name, note_date = _item_note_target(existing_notes, row, entry["digest_date"])
            # 新しく作るノートも、下の Daily の wikilink の再計算で同じ出力先として扱う
            existing_notes.setdefault(note_name[8:], [note_name])
            if not io.call(
                partial(
                    _write_note,
                    items_dir,
                    f"{note_name}.md",
                    _item_frontmatter(row, note_date),
                    _item_generated_body(row, _load_notes(conn, row["item_id"])),
                    logger=logger,
                    run_id=run_id,
                )
            ):
                # conflict 退避 = 正本ノートは未更新。exported_at を立てず翌 run で再試行する
                # (立てると DB とノートが恒久不一致になる。Codex must)
                conflicts += 1
                continue
            # 書込成功ぶんだけ反映済みに(export 中に届いた新規感想は翌 run が拾う)
            conn.execute(
                "UPDATE item_notes SET exported_at = strftime('%Y-%m-%dT%H:%M:%SZ','now') "
                "WHERE item_id = ? AND exported_at IS NULL AND id <= ?",
                (entry["item_id"], entry["max_note_id"]),
            )
            conn.commit()
        io.call(daily_dir.ensure)
        for digest in pending_digests:
            front, body = _daily_note_content(
                conn, digest, _daily_wikilinks(conn, digest, existing_notes)
            )
            if not io.call(
                partial(
                    _write_note,
                    daily_dir,
                    f"{digest['digest_date']}.md",
                    front,
                    body,
                    logger=logger,
                    run_id=run_id,
                )
            ):
                # conflict 退避 = 正本ノートは未更新。exported_at を立てず翌 run で再試行する
                conflicts += 1
                continue
            conn.execute(
                "UPDATE digest_notes SET exported_at = strftime('%Y-%m-%dT%H:%M:%SZ','now') "
                "WHERE digest_id = ? AND exported_at IS NULL AND id <= ?",
                (digest["id"], digest["max_note_id"]),
            )
            conn.commit()
    if conflicts:
        logger.warning(
            f"更新できないノートの新版 {conflicts} 件を .conflict.md に退避(理由は前の WARN)",
            extra={"run_id": run_id, "stage": "export"},
        )
    logger.info(
        "感想の投影完了",
        extra={
            "run_id": run_id,
            "stage": "export",
            "extra": {"items": len(pending), "digests": len(pending_digests)},
        },
    )


def _pending_note_targets(
    conn: sqlite3.Connection,
) -> tuple[list[dict[str, int | str]], list[sqlite3.Row]]:
    pending = []
    for entry in conn.execute(
        "SELECT item_id, MAX(id) AS max_note_id FROM item_notes "
        "WHERE exported_at IS NULL GROUP BY item_id"
    ).fetchall():
        digest_date = note_projection_date(conn, entry["item_id"])
        if digest_date is None:  # 投影の対象外の感想は item_notes に残るだけ(設計 04 §5)
            continue
        pending.append(
            {
                "item_id": entry["item_id"],
                "digest_date": digest_date,
                "max_note_id": entry["max_note_id"],
            }
        )
    pending_digests = conn.execute(
        """
        SELECT digests.*, MAX(digest_notes.id) AS max_note_id
        FROM digest_notes
        JOIN digests ON digests.id = digest_notes.digest_id
        WHERE digest_notes.exported_at IS NULL
        GROUP BY digests.id
        """
    ).fetchall()
    return pending, pending_digests


# --- vault へのアクセス(時間の上限とロック。GH#341) ---


class _ExportVault:
    """export の vault へのアクセスを、時間の上限つきで export のロックの中で行う窓口。"""

    def __init__(self, vault: VaultGuard, lock: VaultWriteLock) -> None:
        self._vault = vault
        self._lock = lock

    def call[T](self, fn: Callable[[], T]) -> T:
        """fn を vault-io のスレッドで実行する(fn は DB に触れない)。"""
        return self._lock.call(self._vault, fn)


@contextlib.contextmanager
def _export_vault(conn: sqlite3.Connection, vault: VaultGuard) -> Iterator[_ExportVault]:
    """export のロックを取り、vault へのアクセスの窓口を渡す(GH#341)。

    vault が応答しないまま見切ったスレッドは中断できず、後から書き終えうる。別の実行(手動の
    `intel run` など)が新しい感想を投影して反映済みにしたノートを、遅れた書き込みが古い内容で
    置き換えないよう、見切ったときはそのスレッドが終わるまでロックを握る(プロセスが終われば
    外れる)。ロックを取れない・見切ったときは ExportError にする(朝バッチの段の失敗)。
    ロックは接続が開いている DB の隣に置く。呼ぶ前の DB の操作は読み取りだけで、待つ間に
    SQLite の書き込みのトランザクションを持たない。ノートに使う DB の行はロック取得後に読む。
    """
    if vault.stalled:  # この実行の前のアクセスが止まったまま(自分が残したロックを待たない)
        raise ExportError(_stalled_message("この実行の前の vault へのアクセスが止まったまま"))
    try:
        wait_s = min(_EXPORT_LOCK_WAIT_S, vault.remaining_s())
    except VaultStalled as e:
        raise ExportError(_stalled_message(str(e))) from e
    lock = VaultWriteLock.acquire(_export_lock_path(conn), wait_s)
    if lock is None:
        raise ExportError(
            "別の実行の export が終わっていない(vault が応答しないまま止まっている可能性)ので、"
            "この実行では export しない(書けなかったノートは同じ日の再走で、感想の投影は次の"
            "実行で書く。runbook §11)"
        )
    try:
        yield _ExportVault(vault, lock)
    except VaultStalled as e:
        raise ExportError(_stalled_message(str(e))) from e
    finally:
        # 見切ったスレッドがまだ書いているなら、それが終わるまで(またはプロセスの終了まで)握る
        lock.leave()


def _stalled_message(reason: str) -> str:
    return (
        "vault が応答しないか通算期限を過ぎたので、この実行では export を止める"
        "(書けなかったノートは同じ日の再走で、感想の投影は次の実行で書く。"
        f"runbook §11): {reason}"
    )


def _export_lock_path(conn: sqlite3.Connection) -> Path | None:
    """この接続の DB の隣のロックファイル(メモリ上の DB は別の実行と共有しないので None)。"""
    db_file = next((row[2] for row in conn.execute("PRAGMA database_list") if row[1] == "main"), "")
    if not db_file:
        return None
    db_path = Path(db_file)
    return db_path.with_name(db_path.name + EXPORT_LOCK_SUFFIX)


def _prepare_dirs(items_dir: VaultDir, *others: VaultDir) -> dict[str, list[str]]:
    """出力先のフォルダを(無ければ)作り、Items の既存のノートを返す(vault-io のスレッドで動く)。"""
    for directory in others:
        directory.ensure()
    items_dir.ensure()
    return _existing_item_notes(items_dir)


# --- ノート内容の構築 ---


def note_slug(text: str) -> str:
    """ノート名に使う題(深掘りと調査のノートも同じ規則)。使える文字が無ければ空。

    NUL を含む名前ではファイルを開けない。切った後に残った NUL だけを置き換え、今までファイルを
    作れた名前は変えない(変えると既存のノートと合わなくなる。GH#242)。
    """
    slug = _FORBIDDEN_IN_SLUG.sub("-", text).strip("-")[:40]
    return slug.replace("\x00", "-")


def _item_note_name(digest_date: str, item_id: int, title: str | None) -> str:
    """`YYYYMMDD-{item_id}-{slug}`。slug 衝突は item_id が一意性を担保するので無害。"""
    return f"{digest_date.replace('-', '')}-{item_id}-{note_slug(title or 'untitled')}"


def _item_frontmatter(row: sqlite3.Row, digest_date: str) -> dict:
    return {
        "id": row["item_id"],
        # 表示タイトルは日本語優先(analyze-v002)。ノートのファイル名は原文 title 由来のまま
        # (規則不変。設計 04 §7)
        "title": row["title_ja"] or row["title"] or "",
        "url": row["canonical_url"],  # DB の正規 URL のみ
        "source": row["source_name"],
        "source_type": row["source_type"],
        "published": row["published_at"] or "",
        "digest_date": digest_date,
        "score": row["total_score"] if row["total_score"] is not None else 0,
        # 元の記事の言語(GH#439。ja / en / zh / ko / other。未判定は空)
        "language": row["source_language"] or "",
        "reaction": None,  # フェーズ2で 👍/🔖/✅/👎 を書き戻す予約フィールド(ユーザー所有)
    }


def _item_generated_body(row: sqlite3.Row, notes: list[sqlite3.Row]) -> str:
    lines = ["## 要約"]
    # 元の記事の言語(GH#439)。要約は日本語なので、日本語でない記事だけ示す
    mark = language_mark(row["source_language"])
    if mark:
        lines += [f"> {mark}の記事", ""]
    # 記事の本文を読めずに作った要約であることを示す(GH#240)。degraded は分析が無いので出さない
    if row["extraction_failed"] and not row["degraded"]:
        lines += [f"> {EXTRACTION_FAILED_NOTE}", ""]
    lines.append(row["summary"] or "(なし)")
    # X 由来は本文・抜粋を恒久保存層に置かない(Issue #2 確定)
    if row["source_type"] in ("rss", "manual") and row["extracted_text"]:
        lines += ["", "## 抜粋", row["extracted_text"][:EXCERPT_MAX_CHARS]]
    lines += ["", "## 推薦理由", row["recommendation_reason"] or "(なし)"]
    lines += ["", "## 示唆", row["implication"] or "(なし)"]
    # 感想(Telegram リプライ。GH#92)。正本は item_notes で、ここは DB の純関数として
    # 全感想を投影する(再生成・再 export で消えない)。自分の文章のため Issue #2 対象外
    for note in notes:
        lines += ["", f"## 感想({_jst_date(note['created_at'])})", note["note"]]
    return "\n".join(lines)


def _load_notes(conn: sqlite3.Connection, item_id: int) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT note, created_at FROM item_notes WHERE item_id = ? ORDER BY created_at, id",
        (item_id,),
    ).fetchall()


def _daily_note_content(
    conn: sqlite3.Connection, digest: sqlite3.Row, wikilinks: list[str]
) -> tuple[dict, str]:
    """Daily ノートの frontmatter と GENERATED 本文(export_digest と追いパスで共用)。

    「## 感想」節はダイジェストへのリプライ(digest_notes。GH#96)を DB の純関数として
    投影する(再生成・再 export で消えない)。
    """
    front = {
        "date": digest["digest_date"],
        "item_count": digest["item_count"],
        "degraded": digest["status"] == "degraded",
    }
    links_section = "\n\n## ノート\n" + "\n".join(wikilinks) if wikilinks else ""
    notes = conn.execute(
        "SELECT note, created_at FROM digest_notes WHERE digest_id = ? ORDER BY created_at, id",
        (digest["id"],),
    ).fetchall()
    notes_section = "".join(
        f"\n\n## 感想({_jst_date(note['created_at'])})\n{note['note']}" for note in notes
    )
    return front, digest["markdown"] + links_section + notes_section


def _daily_wikilinks(
    conn: sqlite3.Connection, digest: sqlite3.Row, existing_notes: dict[str, list[str]]
) -> list[str]:
    """digest の item_ids から wikilink 一覧を計算する(配信順を維持)。"""
    item_ids = _digest_item_ids(digest)
    rows = _load_items(conn, item_ids) if item_ids else []
    return [
        f"[[{_item_note_target(existing_notes, row, digest['digest_date'])[0]}]]" for row in rows
    ]


def _digest_item_ids(digest: sqlite3.Row) -> list[int]:
    """配信 item + 🔖 保存節 item(GH#99)。順序 = 配信順 → 保存順。"""
    return json.loads(digest["item_ids"]) + json.loads(digest["bookmark_item_ids"] or "[]")


def _existing_item_notes(items_dir: VaultDir) -> dict[str, list[str]]:
    """Items/ に既にあるノート名(拡張子なし)を、日付より後ろ(`-{item_id}-{slug}`)ごとに
    名前順(= 日付の古い順)で返す(GH#242)。"""
    notes: dict[str, list[str]] = {}
    with items_dir.opened() as dir_fd:
        names = os.listdir(dir_fd)
    for name in names:
        if _ITEM_NOTE_FILE.fullmatch(name):
            stem = Path(name).stem
            notes.setdefault(stem[8:], []).append(stem)
    for names in notes.values():
        names.sort()
    return notes


def _item_note_target(
    existing_notes: dict[str, list[str]], row: sqlite3.Row, digest_date: str
) -> tuple[str, str]:
    """item のノートの出力先(ノート名と frontmatter の digest_date)を決める(GH#242)。

    従来の規則(digest_date)の名前のノートがあればそれを使う(GH#242 より前の重複は動かさない)。
    無ければ、日付の部分だけが違う同じ item のノートのうち最も早いものを使う。配信済みの記事が
    後日の 🔖 保存節に再掲されたときや、--force の置換で外れた item が後日また載ったときに、
    別の日付のノートを作らないため。どちらも無いときだけ従来の規則で新しく作る。
    slug は原文タイトルから決まり変わらないので、日付より後ろが一致するものだけを同じ item の
    ノートとみなす。退避した .conflict(`{ノート名}.conflict.md`)は名前が違うので選ばない
    (タイトル自体が `.conflict` で終わるノートは正しく選ぶ)。
    """
    note_name = _item_note_name(digest_date, row["item_id"], row["title"])
    names = existing_notes.get(note_name[8:], [])
    if not names or note_name in names:
        return note_name, digest_date
    first = names[0]
    return first, f"{first[:4]}-{first[4:6]}-{first[6:8]}"


def _jst_date(created_at: str) -> str:
    """UTC の created_at('...Z')を JST 日付に(表示は他の日付系と同じ JST 基準)。"""
    dt = datetime.strptime(created_at, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    return dt.astimezone(JST).strftime("%Y-%m-%d")


def _load_items(conn: sqlite3.Connection, item_ids: list[int]) -> list[sqlite3.Row]:
    """Items ノートにする記事。取り下げた記事は、人が消したノートを作り直さないよう除く。"""
    placeholders = ",".join("?" * len(item_ids))
    rows = conn.execute(
        f"""
        SELECT items.id AS item_id, items.title, items.canonical_url, items.published_at,
               sources.name AS source_name, sources.type AS source_type,
               analyses.title_ja, analyses.summary, analyses.recommendation_reason,
               analyses.implication,
               analyses.total_score, analyses.degraded, analyses.extraction_failed,
               analyses.source_language,
               substr(documents.extracted_text, 1, ?) AS extracted_text
        FROM items
        JOIN sources ON sources.id = items.source_id
        JOIN analyses ON analyses.id = (
            SELECT id FROM analyses WHERE item_id = items.id
            ORDER BY analyzed_at DESC, id DESC LIMIT 1
        )
        LEFT JOIN documents ON documents.item_id = items.id
        WHERE items.id IN ({placeholders}) AND NOT {withdrawn_item("items.id")}
        """,
        [EXCERPT_MAX_CHARS, *item_ids],
    ).fetchall()
    by_id = {row["item_id"]: row for row in rows}
    return [by_id[i] for i in item_ids if i in by_id]  # 配信順を維持


# --- ファイル書き込み(GENERATED マーカー・アトミック書き) ---


def _write_note(
    directory: VaultDir,
    name: str,
    frontmatter: dict,
    generated_body: str,
    *,
    logger: logging.Logger,
    run_id: str | None,
) -> bool:
    """ノートを書く。fail-safe 退避(.conflict)した場合は False を返す。

    - 新規: frontmatter + GENERATED ブロック + 手書き領域
    - 既存: GENERATED 内のみ置換。マーカー前後の手書きは verbatim 保持、
      frontmatter は機械管理キーの値だけを更新し、ほかの行は verbatim 保持(GH#859)
    - 既存の構造が判定不能(マーカー欠損/多重・frontmatter 欠落/破損・UTF-8 でない): 元ファイルに
      触れず、新版を別名の .conflict に退避して WARN を出す(既存 conflict も上書きしない。GH#860)
    - 読み取り後の変更(GH#189): rename の直前に読んだときの内容(有無を含む)と今の内容を
      比べ、変わっていれば上書きしない。読み直して 1 回だけやり直し、それでも変わって
      いれば新版を .conflict に退避して WARN を出す。比べてから rename までの短い窓は
      残る(保証の範囲は設計 04 §7)
    - 読み書きは vault の実体から symlink を辿らずに開いたフォルダの中で行う(GH#204)。
      ノートが symlink・通常のファイルでなければ、辿らず触れずに新版を .conflict に退避する
    - GENERATED の内容は、外部の画像の埋め込みをリンクに変え、生の HTML を escape して書く
      (GH#377。app/export/neutralize.py)
    """
    # マーカーを除いてから、埋め込みと生の HTML を直す(GH#377)。frontmatter と GENERATED の
    # 外(手書きの領域)には触れない
    generated_body = neutralize_markdown(_strip_markers(generated_body))
    fresh = _render(frontmatter, generated_body)
    with directory.opened() as dir_fd:
        for _attempt in range(2):  # 初回 + 読み直しての 1 回
            try:
                snapshot = _read_snapshot(dir_fd, name)
            except VaultPathError:
                logger.warning(
                    f"ノートが symlink か通常のファイルでないため、新版を .conflict に退避: {name}",
                    extra={"run_id": run_id, "stage": "export"},
                )
                return _write_conflict(dir_fd, name, fresh)
            if snapshot is None:
                content = fresh
            else:
                existing = _decode_note(snapshot)
                content = existing and _merge_existing(existing, frontmatter, generated_body)
                if not content:
                    logger.warning(
                        f"ノートの形を読めないため、新版を .conflict に退避: {name}",
                        extra={"run_id": run_id, "stage": "export"},
                    )
                    return _write_conflict(dir_fd, name, fresh)
            unchanged = partial(_unchanged, dir_fd, name, snapshot)
            if snapshot is not None and content.encode("utf-8") == snapshot:
                if unchanged():
                    logger.debug(
                        f"同じ内容のため書き込みを省略: {name}",
                        extra={"run_id": run_id, "stage": "export"},
                    )
                    return True
                continue
            if atomic_write(dir_fd, name, content, precondition=unchanged):
                return True
        logger.warning(
            f"読み取り後にノートが変更され続けたため、新版を .conflict に退避: {name}",
            extra={"run_id": run_id, "stage": "export"},
        )
        return _write_conflict(dir_fd, name, fresh)


def _merge_existing(existing: str, frontmatter: dict, generated_body: str) -> str | None:
    """既存ノートの GENERATED 内だけを置き換えた全文。構造が判定不能なら None(退避)。"""
    m = _FRONT_MATTER.match(existing)
    front = _merge_frontmatter(m.group(1), frontmatter) if m else None
    if front is None:
        # frontmatter 欠落/破損時に作り直すとユーザー追加キーが消えるため退避
        return None

    # 境界判定は fail-safe: BEGIN/END がちょうど1個ずつで正順のときだけ置換する。数えるのは
    # frontmatter の後ろだけ(題などの値に同じ文字列があっても、境界とみなさない)
    body = existing[m.end() :]
    if body.count(GENERATED_BEGIN) != 1 or body.count(GENERATED_END) != 1:
        return None
    begin = body.find(GENERATED_BEGIN)
    end = body.find(GENERATED_END)
    if end < begin:
        return None

    pre = body[:begin]  # BEGIN より前の手書きも verbatim 保持
    post = body[end + len(GENERATED_END) :]
    return (
        existing[: m.start(1)]
        + front
        + existing[m.end(1) : m.end()]
        + pre
        + GENERATED_BEGIN
        + "\n"
        + generated_body
        + "\n"
        + GENERATED_END
        + post
    )


def _read_snapshot(dir_fd: int, name: str) -> bytes | None:
    """ノートの今の中身(バイト列)。無ければ None。symlink・通常のファイルでなければ
    VaultPathError(辿らない。GH#204)。"""
    try:
        fd = open_regular(dir_fd, name)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as f:
        return f.read()


def _unchanged(dir_fd: int, name: str, snapshot: bytes | None) -> bool:
    """rename の直前の確認: 読んだときから中身(有無を含む)が変わっていないか(GH#189)。

    symlink などに置き換わっていれば変わったとみなす(読み直しで退避に回る。GH#204)。
    """
    try:
        return _read_snapshot(dir_fd, name) == snapshot
    except VaultPathError:
        return False


def _decode_note(raw: bytes) -> str | None:
    """ノートの文。UTF-8 でなければ None。本人の行を変えないよう、改行もそのまま残す。"""
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _write_conflict(dir_fd: int, name: str, content: str) -> bool:
    """新版を空いている .conflict 名に退避する(既存 conflict を上書きしない)。

    symlink は辿らず、名前があれば使用中とみなす(GH#204)。
    """
    candidate = Path(name).with_suffix(".conflict.md").name
    counter = 2
    while entry_exists(dir_fd, candidate):
        candidate = Path(name).with_suffix(f".conflict-{counter}.md").name
        counter += 1
    atomic_write(dir_fd, candidate, content)
    return False


def _merge_frontmatter(text: str, frontmatter: dict) -> str | None:
    """既存の frontmatter の、機械管理キーの値だけを書き直した文。判定不能なら None(退避)。

    ほかの行は元の文字列のまま残す(GH#859)。値として読んで書き戻すと、時刻・先頭 0 の数・
    on / no が別の値に変わり、コメントは消える。機械管理キーの行も、値が同じなら触らない。
    """
    nodes = _top_level_nodes(text)
    if nodes is None:
        return None
    keys = [key for key, _ in nodes]
    lines = {
        key: _dump_yaml({key: value})
        for key, value in frontmatter.items()
        if key not in keys or key not in _USER_OWNED_KEYS  # ユーザー編集(reaction 等)を保持
    }
    if any(keys.count(key) > 1 for key in lines):
        return None  # どちらを書き直すか決められない
    new = {key: _meaning(_represent(frontmatter[key])) for key in lines}
    merged = text
    for key, node in reversed(nodes):  # 後ろから置き換え、前の位置をずらさない
        if key not in lines or _meaning(node) == new[key]:
            continue
        span = _value_span(text, node)
        if span is None:
            return None
        value = lines[key].removeprefix(f"{key}: ")
        if span[0] == span[1]:  # 値の無いキー(`title:`)は、コロンの直後を指す
            value = f" {value}"
        merged = merged[: span[0]] + value + merged[span[1] :]
    added = [key for key in lines if key not in keys]
    merged += "".join(f"{lines[key]}\n" for key in added)
    # 読み直して、機械管理キーが新しい値で、ほかが元の値のままのときだけ使う
    wanted = [(key, new.get(key) or _meaning(node)) for key, node in nodes]
    wanted += [(key, new[key]) for key in added]
    result = _top_level_nodes(merged)
    return merged if result and [(k, _meaning(v)) for k, v in result] == wanted else None


def _value_span(text: str, node: yaml.Node) -> tuple[int, int] | None:
    """置き換えてよい値の範囲。値の中に本人のコメントがありうる形なら None。"""
    if not isinstance(node, yaml.ScalarNode):
        return None
    begin, end = node.start_mark.index, node.end_mark.index
    if node.style in ("|", ">"):
        if not _BLOCK_SCALAR.match(text, begin):
            return None
        end = begin + len(text[begin:end].rstrip(" \t\r\n"))  # 後ろの空行は残す
    elif text.startswith("!", begin):  # 型のタグと値の間にも、コメントを書ける
        return None
    return begin, end


def _top_level_nodes(text: str) -> list[tuple[str, yaml.Node]] | None:
    """YAML の 1 段目のキーと値の組(値は型に直さない)。キーと値の並びとして読めなければ None。

    文書の区切り(`---`・`...`)があれば None。BOM の後の `---` のように、行の見た目では分からない
    区切りもあり、本文まで取り込んでいるかもしれない。
    型のタグの付いたキー(`!!binary` など)も None。機械管理キーと同じキーかが、読み方で変わる。
    別名の参照(`&`・`*`)とマージ(`<<`)も None。値がどの行のものかが、位置から決まらない
    (自分自身を指す参照では、中身もたどり終わらない)。
    """
    try:
        # 先に compose を通す(深すぎる入れ子は、ここで早く RecursionError になる)
        root = yaml.compose(text, Loader=yaml.SafeLoader)
        for event in yaml.parse(text, Loader=yaml.SafeLoader):
            if getattr(event, "anchor", None) or getattr(event, "explicit", None):
                return None
    except (yaml.YAMLError, ValueError, OverflowError, RecursionError):
        return None
    if not isinstance(root, yaml.MappingNode) or root.tag != "tag:yaml.org,2002:map":
        return None
    for key, _ in root.value:
        if not isinstance(key, yaml.ScalarNode) or key.tag.endswith(":merge"):
            return None
        if text.startswith("!", key.start_mark.index):
            return None
    return [(key.value, node) for key, node in root.value]


def _meaning(node: yaml.Node) -> tuple[str, object]:
    """書き方によらない、型と値。"""
    if isinstance(node, yaml.ScalarNode):
        return node.tag, node.value
    nodes = chain.from_iterable(node.value) if isinstance(node, yaml.MappingNode) else node.value
    return node.tag, [_meaning(child) for child in nodes]


class _Dumper(yaml.SafeDumper):
    """読み直しても同じ値になる YAML を書く。"""


def _represent_str(dumper: yaml.SafeDumper, value: str) -> yaml.Node:
    # そのまま書くと空白に変わる。二重引用符の中では記号で書かれる
    style = '"' if any(c in value for c in _RARE_BREAKS) else None
    return dumper.represent_scalar("tag:yaml.org,2002:str", value, style=style)


_Dumper.add_representer(str, _represent_str)


def _represent(value: object) -> yaml.Node:
    return _Dumper("").represent_data(value)


def _dump_yaml(frontmatter: dict) -> str:
    return yaml.dump(
        frontmatter,
        Dumper=_Dumper,
        allow_unicode=True,
        sort_keys=False,
        default_flow_style=False,
    ).removesuffix("\n")


def render_frontmatter(frontmatter: dict) -> str:
    # 文字列連結で組み立てず YAML シリアライザで生成(改行・引用符入りタイトルによる
    # frontmatter 破壊や任意キー偽造を構造的に防ぐ。設計 04 §7)
    return f"---\n{_dump_yaml(frontmatter)}\n---\n"


def _render(frontmatter: dict, generated_body: str) -> str:
    return (
        render_frontmatter(frontmatter)
        + GENERATED_BEGIN
        + "\n"
        + generated_body
        + "\n"
        + GENERATED_END
        + "\n\n(この下は手書きメモ領域。再生成でも保持される)\n"
    )


def _strip_markers(content: str) -> str:
    """生成コンテンツ(LLM 出力は untrusted の影響下)からマーカー文字列を除去する。

    除いた前後の文がつながって、また境界の文字列になることがあるので、無くなるまで繰り返す。
    """
    while GENERATED_BEGIN in content or GENERATED_END in content:
        content = content.replace(GENERATED_BEGIN, "").replace(GENERATED_END, "")
    return content


def atomic_write(
    dir_fd: int, name: str, content: str, *, precondition: Callable[[], bool] | None = None
) -> bool:
    """一時ファイル→rename で書く(部分ファイルを残さない)。

    dir_fd は vault の実体から symlink を辿らずに開いたフォルダ(app/vault_dir.py。GH#204)。
    一時ファイルもその中に作り、同じフォルダの name へ rename する(パスを辿り直さない)。
    precondition は rename の直前に呼ぶ。False なら置換せず、一時ファイルを消して False を
    返す(読み取り後の変更の検出。GH#189)。置換したら True。
    """
    fd, tmp_name = create_temp(dir_fd, name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
        if precondition is not None and not precondition():
            _discard(dir_fd, tmp_name)
            return False
        os.replace(tmp_name, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
    except BaseException:
        _discard(dir_fd, tmp_name)
        raise
    return True


def _discard(dir_fd: int, name: str) -> None:
    with contextlib.suppress(FileNotFoundError):
        os.unlink(name, dir_fd=dir_fd)
