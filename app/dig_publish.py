"""台帳から DeepDive ノートを公開し、公開済みカードを送信する。"""

from __future__ import annotations

import fcntl
import logging
import os
import sqlite3
import stat
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Literal

from app.config import Config
from app.db import each_row
from app.db_lock import main_db_file
from app.delivery.telegram import TelegramApi, dig_card_keyboard
from app.dig import DigCandidate
from app.dig_take import is_dismissed, is_read
from app.export.neutralize import neutralize_note
from app.export.obsidian import atomic_write
from app.item_keep import is_kept
from app.normalize import is_x_url
from app.vault_dir import DEEPDIVE_FOLDER, VaultDir, VaultPathError, folder_dir
from app.vault_guard import VAULT_TIMEOUT_S, VaultGuard, VaultStalled
from app.withdrawals import withdrawn_investigation, withdrawn_item

# ノートの公開を実行どうしで 1 つに絞るロック(台帳の DB と同じ置き場。GH#234)。
# 別の実行が握っていたら、この時間だけ待って諦める(ふだんの公開は数ミリ秒で終わる)
_PUBLISH_LOCK_NAME = "dig-publish.lock"
_PUBLISH_LOCK_WAIT_S = VAULT_TIMEOUT_S

# 公開を待つノートの行(取り下げたものは公開しない。設計 07 §7)
_UNPUBLISHED = {
    "dig_results": "dig_results AS r JOIN items i ON i.id = r.item_id"
    f" WHERE r.published_at IS NULL AND NOT {withdrawn_item('r.item_id')}",
    "news_investigations": "news_investigations AS r"
    " WHERE r.status = 'done' AND r.published_at IS NULL"
    f" AND NOT {withdrawn_investigation('r')}",
}


class DigError(Exception):
    """調査段の失敗(材料不足の明示指定・全件失敗など)。

    material_requests: 材料不足で掘れなかったリプライ指定(GH#337)。指定を外すのは、朝バッチが
    失敗の通知を送れた後(release_material_request)。段の中で外すと、通知までに止まったときに
    指定だけが消えて本人に届かないため。
    """

    def __init__(self, message: str, *, material_requests: Sequence[DigCandidate] = ()) -> None:
        super().__init__(message)
        self.material_requests: tuple[DigCandidate, ...] = tuple(material_requests)


def _publish_pending_notes(
    conn: sqlite3.Connection,
    config: Config,
    logger: logging.Logger,
    run_id: str | None,
    vault: VaultGuard,
) -> list[str]:
    """未公開ノート(過去の中断分を含む)を台帳の本文から vault へ書き出す。

    公開後は、解説と、日本語の記事の原文のノートの本文を NULL にする。外のアプリへ渡す解説は、生成の
    ときに別の列(kept_note_markdown)へ記帳してある(ADR 0008)。本文の言語が日本語以外と決まった対訳
    (purge が期限で消す)と調査の本文は、その列のまま残す。知見の置き場はノート側のまま(ADR 0004)で、
    公開した行は書き出し直さない。

    vault へのアクセスは 1 件ごとに時間の上限を付ける(GH#234。仕組みは GH#145 と同じ)。
    macOS のプライバシーの確認待ちなどで止まると、カードの送信と朝バッチの後続の段・失敗通知
    まで止まるため。上限を超えたら、その件と残りの件は本文を台帳に持ったまま未公開にして
    先へ進む(公開済みの件のカードは送り、未公開の件は次の実行で公開し直す)。止まった
    スレッドは後から書き終えうるので、それが終わるまで公開のロック(_PublishLock)を握り、
    別の実行に同じノートを公開させない。
    """
    failures: list[str] = []
    waiting = len(list(_pending_notes(conn, config, logger, run_id)))
    if not waiting:
        return failures
    lock = _PublishLock.acquire(conn)
    if lock is None:
        logger.error(
            "別の実行のノートの公開が終わっていない(vault が応答しないまま止まっている可能性)"
            f"ので、この実行では公開しない(未公開の {waiting} 件は次の実行へ。runbook §11)",
            extra={"run_id": run_id, "stage": "dig"},
        )
        failures.append(f"ノート公開: 別の実行の公開が終わっていない(未公開 {waiting} 件)")
        return failures

    def publish(unit: _PendingNote) -> None:
        if not lock.begin_write():  # 見切られた後に動き出した。ロックは放されたので書かない
            return
        try:
            unit.write()
        finally:
            lock.end_write()  # 見切られた後に終わったなら、ここで放す

    units = _pending_notes(conn, config, logger, run_id)
    try:
        for unit in units:
            try:
                vault.call(lambda unit=unit: publish(unit))
            except VaultStalled as e:
                unpublished = 1 + len(list(units))
                logger.error(
                    "vault が応答しないので、ノートの公開をこの実行では止める"
                    f"(未公開の {unpublished} 件は本文を台帳に残し、次の実行で公開する。"
                    f"runbook §11): {e}",
                    extra=unit.log_extra,
                )
                failures.append(
                    f"{unit.name}: ノート公開 VaultStalled(未公開 {unpublished} 件は次の実行へ)"
                )
                break
            except Exception as e:
                logger.error(
                    f"DeepDive ノート公開失敗 {unit.log_name}: {type(e).__name__}",
                    extra=unit.log_extra,
                    exc_info=True,
                )
                failures.append(f"{unit.name}: ノート公開 {type(e).__name__}")
                continue
            unit.mark_published()
    finally:
        # 見切ったスレッドがまだ書いているなら、それが終わるまで(またはプロセスの終了まで)握る
        lock.leave()
    return failures


@dataclass(frozen=True)
class _PendingNote:
    """公開を待つノートの 1 行ぶん(深掘りの dig_results か、出来事の調査の news_investigations)。"""

    name: str  # 失敗の記録の名前(item 5 / investigation 3)
    log_name: str  # ログの名前(item=5 / investigation=3)
    log_extra: dict
    write: Callable[[], None]  # vault-io のスレッドで動く。DB に触れない
    mark_published: Callable[[], None]  # 書けた後に台帳に記帳する(読んだ本文は書き戻さない)


def _pending_notes(
    conn: sqlite3.Connection, config: Config, logger: logging.Logger, run_id: str | None
) -> Iterator[_PendingNote]:
    """公開を待つノートを、深掘り、出来事の調査(GH#415)の順に 1 件ずつ選んで返す。"""
    for row in each_row(
        conn,
        "SELECT r.id, r.item_id, r.note_name, r.source_note_name, r.note_markdown,"
        " r.source_note_markdown, r.bilingual_language, i.canonical_url"
        f" FROM {_UNPUBLISHED['dig_results']} AND r.id > :after ORDER BY r.id LIMIT 1",
    ):
        yield _dig_note_unit(conn, config, row, logger, run_id)
    for row in each_row(
        conn,
        "SELECT r.id, r.note_name, r.note_markdown"
        f" FROM {_UNPUBLISHED['news_investigations']} AND r.id > :after ORDER BY r.id LIMIT 1",
    ):
        yield _investigation_note_unit(conn, config, row, logger, run_id)


def awaits_publishing(
    conn: sqlite3.Connection,
    table: Literal["dig_results", "news_investigations"],
    row_id: int,
) -> bool:
    """その件のノートが、公開を待っているままか。"""
    query = f"SELECT 1 FROM {_UNPUBLISHED[table]} AND r.id = ?"
    return conn.execute(query, (row_id,)).fetchone() is not None


def for_telegram(
    conn: sqlite3.Connection,
    table: Literal["dig_results", "news_investigations"],
    row_id: int,
) -> bool:
    """その件を Telegram に送るか。外のアプリからだけ頼まれた件は送らない(GH#827・GH#828)。"""
    query = f"SELECT telegram FROM {table} WHERE id = ?"
    return bool(conn.execute(query, (row_id,)).fetchone()[0])


def _dig_note_unit(
    conn: sqlite3.Connection,
    config: Config,
    row: sqlite3.Row,
    logger: logging.Logger,
    run_id: str | None,
) -> _PendingNote:
    # 残すのは、日本語以外と決まった本文の対訳だけ(日本語の原文を残さない。GH#765)。X の投稿の対訳は
    # 作らないが(deepdive._dig_one)、ホストの別名を見落として作っていても残さない
    keep_translation = row["bilingual_language"] is not None and not is_x_url(row["canonical_url"])

    def mark() -> None:
        conn.execute(
            "UPDATE dig_results SET published_at = strftime('%Y-%m-%dT%H:%M:%SZ','now'),"
            " note_markdown = NULL,"
            " source_note_markdown = CASE WHEN ? THEN source_note_markdown END WHERE id = ?",
            (keep_translation, row["id"]),
        )

    return _PendingNote(
        name=f"item {row['item_id']}",
        log_name=f"item={row['item_id']}",
        log_extra={"run_id": run_id, "stage": "dig", "item_id": row["item_id"]},
        write=partial(_publish_row_notes, config, row, logger, run_id),
        mark_published=mark,
    )


def _investigation_note_unit(
    conn: sqlite3.Connection,
    config: Config,
    row: sqlite3.Row,
    logger: logging.Logger,
    run_id: str | None,
) -> _PendingNote:
    def write() -> None:
        _publish_note(
            _deepdive_dir(config),
            f"{row['note_name']}.md",
            neutralize_note(row["note_markdown"]),
            logger,
            run_id,
        )

    def mark() -> None:
        conn.execute(
            "UPDATE news_investigations SET published_at = strftime('%Y-%m-%dT%H:%M:%SZ','now')"
            " WHERE id = ?",
            (row["id"],),
        )

    return _PendingNote(
        name=f"investigation {row['id']}",
        log_name=f"investigation={row['id']}",
        log_extra={"run_id": run_id, "stage": "dig", "extra": {"investigation": row["id"]}},
        write=write,
        mark_published=mark,
    )


def _publish_row_notes(
    config: Config, row: sqlite3.Row, logger: logging.Logger, run_id: str | None
) -> None:
    """台帳の 1 行のノート(解説・原文/対訳)を書き出す(vault-io のスレッドで動く。DB に触れない)。

    本文は書き出す直前にも、外部の埋め込みと生の HTML を直す(GH#377)。この直しより前に
    台帳へ記帳した未公開の本文も、直してから公開するため(組み立てで直した本文は変わらない)。
    """
    deepdive_dir = _deepdive_dir(config)
    if row["note_markdown"] is not None:  # NULL = 旧経路の公開済み残骸は再書出不能
        _publish_note(
            deepdive_dir,
            f"{row['note_name']}.md",
            neutralize_note(row["note_markdown"]),
            logger,
            run_id,
        )
    if row["source_note_name"] is not None and row["source_note_markdown"] is not None:
        _publish_note(
            deepdive_dir,
            f"{row['source_note_name']}.md",
            neutralize_note(row["source_note_markdown"]),
            logger,
            run_id,
        )


class _PublishLock:
    """ノートの公開を、同じ台帳を使う実行どうし(朝バッチと `intel dig`)で 1 つに絞る(GH#234)。

    vault が応答せず見切ったスレッドは中断できず、後から書き終えうる。その間に別の実行が
    同じノートを公開し、本人が take を足したあとで、遅れた書き込みがノートを置き換えないよう、
    見切ったときはそのスレッドが終わるまで握る。flock なのでプロセスが終われば外れる
    (止まったスレッドもプロセスと一緒に消える)。answer.lock(GH#145)と同じ考え方。

    放す役は 1 つの mutex の下で決める: 書き出しのスレッドの終わり(end_write)と呼び出し側の
    離脱(leave)のうち、後になった側が放す。見切りの判定の直後にスレッドが書き終えても、
    どちらも放さずに残ることはない。
    """

    def __init__(self, fd: int | None) -> None:
        self._fd = fd
        self._mutex = threading.Lock()
        self._writing = False  # 書き出しのスレッドが動いている
        self._left = False  # 呼び出し側が公開を終えた(見切った場合を含む)

    @classmethod
    def acquire(cls, conn: sqlite3.Connection) -> _PublishLock | None:
        """取れなければ None(別の実行が _PUBLISH_LOCK_WAIT_S を過ぎても握っている)。"""
        path = _publish_lock_path(conn)
        if path is None:  # ファイルでない DB は、別の実行と台帳を共有しない
            return cls(None)
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            deadline = time.monotonic() + _PUBLISH_LOCK_WAIT_S
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    return cls(fd)
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        break
                    time.sleep(0.1)
        except BaseException:
            os.close(fd)
            raise
        os.close(fd)
        return None

    def begin_write(self) -> bool:
        """書き出しのスレッドの始まり。呼び出し側が既に離れていれば False(書かない)。"""
        with self._mutex:
            if self._left:
                return False
            self._writing = True
            return True

    def end_write(self) -> None:
        """書き出しのスレッドの終わり。呼び出し側が先に離れていれば、ここで放す。"""
        with self._mutex:
            self._writing = False
            if self._left:
                self._close()

    def leave(self) -> None:
        """呼び出し側の離脱。書き出し中のスレッドがあれば、放すのはその終わり(end_write)に任せる。"""
        with self._mutex:
            self._left = True
            if not self._writing:
                self._close()

    def _close(self) -> None:
        """放す(fd を閉じると flock も外れる。2 回目は何もしない)。mutex の中で呼ぶ。"""
        if self._fd is not None:
            os.close(self._fd)
            self._fd = None


def _publish_lock_path(conn: sqlite3.Connection) -> Path | None:
    """この接続の DB と同じ置き場のロックファイル(設定の値でなく、開いている台帳から決める)。"""
    db_file = main_db_file(conn)
    return db_file.with_name(_PUBLISH_LOCK_NAME) if db_file is not None else None


def _send_pending_cards(
    conn: sqlite3.Connection,
    config: Config,
    api: TelegramApi,
    logger: logging.Logger,
    run_id: str | None,
) -> list[str]:
    """未送信カードを送り message_id を記帳する(公開済みの行だけ。1 件ごとに永続化)。

    送信成功と記帳の間で中断すると同一カードが再送されうるが、これは digest 配信
    (deliver_digest = 送信 → digest_messages 記帳)と同じ、**設計として許容済みの
    稀な二重送信**(設計 05 §8。2026-07-08 監査で「無配信より二重送信」に倒すと
    確定)。fail-closed(記帳先行)にすると中断時に未達のまま送信済み扱いになり、
    通知の欠落 = 沈黙障害の方が実害が大きい。
    """
    failures: list[str] = []
    for row in each_row(
        conn,
        "SELECT r.id, r.item_id, r.card_text, i.canonical_url,"
        " r.translation_ja IS NOT NULL AS has_translation FROM dig_results r "
        "JOIN items i ON i.id = r.item_id "
        "WHERE r.message_id IS NULL AND r.published_at IS NOT NULL AND r.telegram = 1 "
        f"AND NOT {withdrawn_item('r.item_id')} AND r.id > :after ORDER BY r.id LIMIT 1",
    ):
        # 🔗 元記事 / 📖 詳しく(GH#141。スマホの Telegram で完結させる)と ✅ 読んだ(GH#398)。
        # 💬 話すと 👎 不要は付けない(GH#706)。掘り直したカードでは今の状態を出し、不要にして
        # ある item なら ↩️ 不要を取り消すも付ける。対訳の日本語があれば 🇯🇵 和訳も(GH#708)。
        # ⭐ 保存版(GH#757)は、朝の記事のメッセージで付けてあれば ✓ を付けて送る
        keyboard = dig_card_keyboard(
            row["id"],
            row["canonical_url"],
            with_requests=config.dig.answer_daily_cap > 0,
            read=is_read(conn, row["item_id"]),
            dismissed=is_dismissed(conn, row["item_id"]),
            translation=bool(row["has_translation"]),
            kept=is_kept(conn, row["item_id"]),
        )
        try:
            message_id = api.send_message(
                config.telegram.owner_chat_id, row["card_text"], reply_markup=keyboard
            )
        except Exception as e:
            logger.error(
                f"概要カード送信失敗 item={row['item_id']}: {type(e).__name__}",
                extra={"run_id": run_id, "stage": "dig", "item_id": row["item_id"]},
            )
            failures.append(f"item {row['item_id']}: カード送信 {type(e).__name__}")
            continue
        # 接続は autocommit(送信 1 件ごとに即永続化 = 中断しても再送は未送信分のみ)
        conn.execute(
            "UPDATE dig_results SET message_id = ?, "
            "sent_at = strftime('%Y-%m-%dT%H:%M:%SZ','now') WHERE id = ?",
            (message_id, row["id"]),
        )
    failures.extend(_send_pending_investigation_cards(conn, config, api, logger, run_id))
    return failures


def _send_pending_investigation_cards(
    conn: sqlite3.Connection,
    config: Config,
    api: TelegramApi,
    logger: logging.Logger,
    run_id: str | None,
) -> list[str]:
    """出来事の調査(GH#415)の未送信カードを送る(公開済みの行だけ。深掘りのカードと同じ扱い)。

    ボタンは付けない(返事・読んだ・不要はこの Issue の外。材料のリンクはカードの本文にある)。
    """
    failures: list[str] = []
    for row in each_row(
        conn,
        "SELECT v.id, v.card_text FROM news_investigations AS v WHERE v.status = 'done'"
        " AND v.telegram = 1 AND v.message_id IS NULL AND v.published_at IS NOT NULL"
        f" AND NOT {withdrawn_investigation('v')} AND v.id > :after ORDER BY v.id LIMIT 1",
    ):
        try:
            message_id = api.send_message(config.telegram.owner_chat_id, row["card_text"])
        except Exception as e:
            logger.error(
                f"出来事の調査のカード送信失敗 investigation={row['id']}: {type(e).__name__}",
                extra={"run_id": run_id, "stage": "dig", "extra": {"investigation": row["id"]}},
            )
            failures.append(f"investigation {row['id']}: カード送信 {type(e).__name__}")
            continue
        conn.execute(
            "UPDATE news_investigations SET message_id = ?, "
            "sent_at = strftime('%Y-%m-%dT%H:%M:%SZ','now') WHERE id = ?",
            (message_id, row["id"]),
        )
    return failures


def _publish_note(
    directory: VaultDir, name: str, content: str, logger: logging.Logger, run_id: str | None
) -> None:
    """既存ノートは上書きしない(Codex P1)。

    公開(ファイル書出)と published_at 記帳の間で中断すると、次回 run が同じ
    ノートを再書出する。公開済みノートにはユーザーが take を書き込みうるため、
    盲目的な上書きは take 領域の破壊になる。atomic_write は部分ファイルを残さない
    ので、既存ファイル = 完全な公開済みノート。それを正として再書出は破棄する
    (write-ahead により内容は同一生成物なので、失われるのは何もない)。

    既存かどうかは置き換え(rename)の直前に確かめる(GH#234)。vault が応答せず上限の時間で
    見切ったスレッドは後から書き終えうるので、その間にできたノートを置き換えないため。
    別の実行の公開との競合は、公開のロック(_PublishLock)で防ぐ。

    書き出し先は vault の実体から 1 段ずつ symlink を辿らずに開いた DeepDive の置き場(GH#204)。
    途中のフォルダが外への symlink なら書かない(VaultPathError でその件の公開の失敗になり、
    本文は台帳に残る)。
    """
    with directory.opened() as dir_fd:
        absent = partial(_note_absent, dir_fd, name)
        if not atomic_write(dir_fd, name, content, precondition=absent):
            logger.warning(
                f"既存の DeepDive ノートを保持(再書出は破棄): {name}",
                extra={"run_id": run_id, "stage": "dig"},
            )


def _note_absent(dir_fd: int, name: str) -> bool:
    """置き換えの直前の確認: 同じ名前のノートが無いか(GH#234)。

    同じ名前が symlink・通常のファイルでなければ、辿らず置き換えずに公開の失敗にする(既存の
    ノートとみなして本文を台帳から消すと、ノートの中身がどこにも残らないため。GH#204)。
    """
    try:
        st = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        return True
    if not stat.S_ISREG(st.st_mode):
        raise VaultPathError(f"DeepDive の {name} が symlink か通常のファイルでない")
    return False


def _deepdive_dir(config: Config) -> VaultDir:
    if config.obsidian.vault_path is None:
        raise DigError("[obsidian].vault_path が未設定(宿題 H4)。DeepDive ノートを書けない")
    base = folder_dir(config, DEEPDIVE_FOLDER)
    base.ensure()
    return base
