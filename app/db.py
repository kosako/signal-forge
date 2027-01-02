"""SQLite 接続ファクトリと migrations ランナー(設計 01 §1・§10)。

- 接続は autocommit モードで返す。**トランザクションは呼び出し側が明示的に張る**
  (`BEGIN IMMEDIATE` … `COMMIT`)。理由: collect の「全 INSERT + カーソル更新を
  同一トランザクション」等、境界は業務側が決める(設計 02 §1)。
- マイグレーションは forward-only(down なし)。適用前に DB の一貫スナップショットを
  `.bak` に取る(設計 01 §10。方式は backup API — 理由は _backup のコメント)。
"""

from __future__ import annotations

import contextlib
import fcntl
import os
import re
import sqlite3
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from app.production import migration_refusal

MIGRATIONS_DIR = Path(__file__).resolve().parent.parent / "migrations"

_MIGRATION_NAME = re.compile(r"^(\d{3})_[a-z0-9_]+\.sql$")


class MigrationError(Exception):
    """マイグレーションファイルの構成不正・適用失敗・適用してはいけない checkout からの起動。"""


class MigrationRefusedError(MigrationError):
    """適用してはいけない checkout からの起動を止めた(GH#745)。本番の異常ではない。"""


def _restrict_mode(path: Path, mode: int) -> None:
    # 権限変更の失敗だけで DB の利用を止めない。
    with contextlib.suppress(OSError):
        path.chmod(mode)


def _prepare_private_file(path: Path) -> None:
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        pass
    except OSError:
        # 作成できない場合も SQLite の既存のエラー処理に任せる。
        pass
    else:
        os.close(fd)
    _restrict_mode(path, 0o600)


def _open_existing(db_path: Path) -> sqlite3.Connection:
    """既存の WAL の DB を開く。無いか WAL でなければ、何も変えずに失敗する。"""
    conn = sqlite3.connect(f"{db_path.absolute().as_uri()}?mode=rw", uri=True, autocommit=True)
    try:
        if conn.execute("PRAGMA journal_mode").fetchone()[0] != "wal":  # 今の値を読むだけ
            raise sqlite3.DatabaseError("database is not in WAL mode")
    except sqlite3.DatabaseError:
        conn.close()
        raise
    return conn


def connect(db_path: Path, *, create: bool = True) -> sqlite3.Connection:
    """PRAGMA を一元設定した接続を返す(設計 01 §1)。

    朝バッチと受信デーモンの2プロセスが並行書き込みするため WAL + busy_timeout が必須。
    create が False なら、DB を作らず、file の権限も変えない。DB が無いか WAL でなければ
    sqlite3.DatabaseError。中身が報告と同じかは、書く前に write_withdraw が調べる。
    """
    if create:
        db_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        _restrict_mode(db_path.parent, 0o700)
        _prepare_private_file(db_path)
        for suffix in ("-wal", "-shm", ".bak", ".bak.retry"):
            _restrict_mode(db_path.with_name(db_path.name + suffix), 0o600)
        conn = sqlite3.connect(db_path, autocommit=True)
    else:
        conn = _open_existing(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA synchronous=NORMAL")
    if create:
        for suffix in ("-wal", "-shm"):
            _restrict_mode(db_path.with_name(db_path.name + suffix), 0o600)
    return conn


def each_row(conn: sqlite3.Connection, sql: str) -> Iterator[sqlite3.Row]:
    """1 行を処理するたびに、次の行を選び直して返す。

    前の行の送信や書き出しを待つ間に、sql の条件から外れた行(取り下げた記事など)を返さないため。
    sql は id の列を持ち、id が :after より大きい行を id の順に選ぶ(使うのは最初の 1 行)。
    """
    after = 0
    while (row := conn.execute(sql, {"after": after}).fetchone()) is not None:
        yield row
        after = row["id"]


def is_transient_db_error(e: BaseException) -> bool:
    """DB のロック競合(busy_timeout 超過の "database is locked" など)か。待てば解ける。

    それ以外(no such table 等のスキーマ破損・制約違反)は待っても直らない。errorcode の下位 8 bit
    (拡張コードの基本のコード)で見分ける。本文の部分一致で見ると、`no such column: blocked` も
    当たる(GH#731)。errorcode が付かない例外だけは、SQLite の決まった文で見る。
    """
    if not isinstance(e, sqlite3.OperationalError):
        return False
    code = getattr(e, "sqlite_errorcode", None)
    if code is None:
        return str(e).startswith(("database is locked", "database table is locked"))
    return code & 0xFF in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)


def is_permanent_db_error(e: BaseException) -> bool:
    """DB そのものの恒久的なエラーか(GH#731)。受信デーモンは、これだけはプロセスを落とす。

    ロック競合以外の OperationalError(no such table・disk I/O error など)と、DB の破損が当たる。
    破損は DatabaseError そのもので届くが、制約違反(IntegrityError)や引数の誤り
    (ProgrammingError)もその子クラスなので、型でなく errorcode で見分ける(拡張コードの下位 8 bit
    が基本のコード)。
    """
    if isinstance(e, sqlite3.OperationalError):
        return not is_transient_db_error(e)
    code = getattr(e, "sqlite_errorcode", 0) & 0xFF
    return code in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB)


@dataclass(frozen=True)
class Migration:
    version: int
    filename: str
    path: Path


def discover_migrations(migrations_dir: Path) -> list[Migration]:
    """`NNN_name.sql` を番号順に列挙し、連番(1始まり・欠番禁止・重複禁止)を検証する。"""
    migrations = []
    for path in sorted(migrations_dir.glob("*.sql")):
        m = _MIGRATION_NAME.match(path.name)
        if not m:
            raise MigrationError(f"{path.name}: NNN_name.sql 形式でない(設計 01 §10)")
        migrations.append(Migration(version=int(m.group(1)), filename=path.name, path=path))
    for i, migration in enumerate(migrations, start=1):
        if migration.version != i:
            raise MigrationError(
                f"連番が {i:03d} であるべき位置に {migration.filename}(欠番・重複禁止)"
            )
    return migrations


def verify_ledger(applied: dict[int, str], migrations: list[Migration]) -> None:
    """台帳(version → filename)の全行がファイルと一致することを確かめる(読み取りのみ)。

    ファイルに無い適用済み番号(DB より古い checkout)と filename の不一致は MigrationError。
    apply_migrations の起動時の検査と doctor #3 が共有する(GH#252)。
    """
    for version, filename in applied.items():
        expected = next((m.filename for m in migrations if m.version == version), None)
        if expected != filename:
            raise MigrationError(
                f"台帳の {version:03d} は {filename} だがファイルは {expected}"
                "(適用済みファイルの編集・改名は禁止。設計 01 §10)"
            )


def apply_migrations(
    conn: sqlite3.Connection, db_path: Path, migrations_dir: Path = MIGRATIONS_DIR
) -> list[str]:
    """未適用のマイグレーションを番号順に適用し、適用したファイル名を返す。

    - 台帳: schema_migrations(version PRIMARY KEY, filename, applied_at)
    - 1 ファイル = 1 トランザクション(BEGIN IMMEDIATE)
    - 未適用があるとき、群の最初の適用前を `<name>.bak` に保持する
    - 台帳の読み取りから退避・適用・完了印までを DB ごとのロックで直列化する(GH#200)
    - 本番の DB には、本番の checkout(migrations_dir の親)からだけ適用する(GH#745)
    """
    # 構成検証を台帳作成より先に行う(不正構成の検出だけで DB に痕跡を残さない)
    migrations = discover_migrations(migrations_dir)
    # GH#200: 朝バッチと answer などが同時に起動すると、両方が同じ未適用分を読み、後の方が
    # 適用済みの migration を流し直して起動に失敗する。後から来た方は先の適用が終わるまで待ち、
    # 台帳を読み直す(適用済みなら退避・適用しない。.bak は先の方の適用前の 1 回だけになる)
    with migration_lock(db_path):
        return _apply_pending(conn, db_path, migrations, migrations_dir.parent)


def pending_migrations(conn: sqlite3.Connection, migrations: list[Migration]) -> list[Migration]:
    """未適用のマイグレーション(読むだけ)。台帳が食い違えば MigrationError。"""
    applied: dict[int, str] = {}
    if conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'schema_migrations'"
    ).fetchone():
        applied = {
            row["version"]: row["filename"]
            for row in conn.execute("SELECT version, filename FROM schema_migrations")
        }
    verify_ledger(applied, migrations)
    return [m for m in migrations if m.version not in applied]


def _apply_pending(
    conn: sqlite3.Connection, db_path: Path, migrations: list[Migration], repo_dir: Path
) -> list[str]:
    pending = pending_migrations(conn, migrations)
    marker = db_path.with_name(db_path.name + ".migrate.incomplete")
    if not pending:
        marker.unlink(missing_ok=True)
        return []

    refusal = migration_refusal(repo_dir, db_path)
    if refusal is not None:
        names = "、".join(m.filename for m in pending)
        raise MigrationRefusedError(f"未適用の {names} を適用しない: {refusal}")

    # 台帳は、適用してよいと分かってから作る(止めた起動で DB に痕跡を残さない。GH#745)
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS schema_migrations (
          version    INTEGER PRIMARY KEY,
          filename   TEXT NOT NULL,
          applied_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
        ) STRICT
        """
    )
    if marker.exists():
        _backup_retry(conn, db_path)
    else:
        _backup(conn, db_path)
        db_path.with_name(db_path.name + ".bak.retry").unlink(missing_ok=True)
        marker.touch()
    for migration in pending:
        sql = migration.path.read_text(encoding="utf-8")
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.executescript(sql)
            conn.execute(
                "INSERT INTO schema_migrations (version, filename) VALUES (?, ?)",
                (migration.version, migration.filename),
            )
            conn.execute("COMMIT")
        except sqlite3.Error as e:
            conn.execute("ROLLBACK")
            raise MigrationError(f"{migration.filename} の適用に失敗: {e}") from e
    marker.unlink()
    return [m.filename for m in pending]


@dataclass(frozen=True)
class InsertOutcome:
    """items への挿入結果。outcome は 'inserted' / 'ignored' / 'duplicate'。"""

    outcome: str
    item_id: int | None  # ignored(UNIQUE 既存)のときは None


def insert_item_with_dedup(
    conn: sqlite3.Connection,
    *,
    source_id: int,
    external_id: str | None,
    url: str,
    canonical_url: str,
    title: str | None,
    author: str | None,
    published_at: str | None,
    raw_payload: str | None,
    content_hash: str,
    dedup_eligible: bool,
) -> InsertOutcome:
    """2層 dedup 付きの items 挿入(設計 01 §6)。

    1層: UNIQUE(canonical_url) / UNIQUE(source_id, external_id) に INSERT OR IGNORE
    (再実行・カーソル巻き戻し・再投入は無害に落ちる = 冪等性契約。設計 02 §1)。
    2層: 挿入成功直後、同一 content_hash で fetched_at が直近24h内の既存アイテム
    (status ≠ 'duplicate')があれば、新しい方を duplicate 化する。
    dedup_eligible=False(正規化テキストが空/20字未満。manual 等)は 2層の対象外。

    トランザクション境界は呼び出し側(collect / 受信デーモン)が張る。
    """
    cursor = conn.execute(
        """
        INSERT OR IGNORE INTO items
          (source_id, external_id, url, canonical_url, title, author, published_at,
           raw_payload, content_hash)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            source_id,
            external_id,
            url,
            canonical_url,
            title,
            author,
            published_at,
            raw_payload,
            content_hash,
        ),
    )
    if cursor.rowcount == 0:
        return InsertOutcome(outcome="ignored", item_id=None)
    item_id = cursor.lastrowid

    if not dedup_eligible:
        return InsertOutcome(outcome="inserted", item_id=item_id)

    parent = conn.execute(
        """
        SELECT id FROM items
        WHERE content_hash = ? AND id <> ? AND status <> 'duplicate'
          AND fetched_at >= strftime('%Y-%m-%dT%H:%M:%SZ', 'now', '-1 day')
        ORDER BY fetched_at, id LIMIT 1
        """,
        (content_hash, item_id),
    ).fetchone()
    if parent is None:
        return InsertOutcome(outcome="inserted", item_id=item_id)

    conn.execute(
        "UPDATE items SET status = 'duplicate', dup_of_item_id = ? WHERE id = ?",
        (parent["id"], item_id),
    )
    return InsertOutcome(outcome="duplicate", item_id=item_id)


def record_budget_cut(
    conn: sqlite3.Connection,
    kind: str,
    *,
    deferred: int,
    run_id: str | None,
    source_id: int | None = None,
) -> None:
    """段の上限か通算期限で打ち切り、deferred 件を次の実行へ回した記録。

    kind は rss_items / collect_time / extract_time / collect_deadline /
    extract_deadline / analyze_deadline。週 1 回のソースの健康診断が読む。
    トランザクションは張らない(1 行の INSERT。呼び出し側のトランザクションの外で呼ぶ)。
    """
    conn.execute(
        "INSERT INTO budget_cuts (run_id, kind, source_id, deferred) VALUES (?, ?, ?, ?)",
        (run_id, kind, source_id, deferred),
    )


@contextlib.contextmanager
def write_transaction(conn: sqlite3.Connection) -> Iterator[None]:
    """中の読み書きを 1 つのトランザクションにする。例外が出たら全部を戻し、そのまま送出する。

    中で `ROLLBACK` を実行すれば、何も残さずに終えられる。入れ子にはできない(SQLite の制約)。
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
        if conn.in_transaction:
            conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


@contextlib.contextmanager
def migration_lock(db_path: Path) -> Iterator[None]:
    """migration のプロセス間直列化(GH#200)。SQLite のロックは 1 トランザクションの間しか
    続かず、台帳の読み取り・.bak・ファイルごとの適用をまたげないため、DB の隣の専用ファイルに
    flock を取る(DB ファイル自体を開いて閉じると SQLite の POSIX ロックが外れるので使わない)。"""
    lock_path = db_path.with_name(db_path.name + ".migrate.lock")
    fd = os.open(lock_path, os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)  # close で flock は解放される


def _backup(conn: sqlite3.Connection, db_path: Path) -> None:
    _backup_to(conn, db_path, db_path.with_name(db_path.name + ".bak"))


def _backup_retry(conn: sqlite3.Connection, db_path: Path) -> None:
    _backup_to(conn, db_path, db_path.with_name(db_path.name + ".bak.retry"))


def _backup_to(conn: sqlite3.Connection, db_path: Path, backup_path: Path) -> None:
    if not db_path.exists():
        return
    # 単純な file copy や wal_checkpoint 後の copy は、他プロセス(受信デーモン)稼働中に
    # WAL 未反映分を取りこぼしうる。SQLite backup API なら並行 writer がいても一貫する
    # (設計 05 §5 の日次バックアップと同じ理由で .backup 相当を使う)。
    _prepare_private_file(backup_path)
    bak = sqlite3.connect(backup_path)
    try:
        conn.backup(bak)
    finally:
        bak.close()
