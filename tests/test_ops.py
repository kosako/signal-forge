import logging
import os
import plistlib
import re
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from app.backup import backup_daily
from app.config import AnalysisConfig, Config, StorageConfig
from app.db import MIGRATIONS_DIR, apply_migrations, connect
from app.production import LAUNCHD_JOBS

OPS_DIR = Path(__file__).resolve().parent.parent / "ops" / "launchd"
RUNBOOK = Path(__file__).resolve().parent.parent / "ops" / "runbook.md"
README = Path(__file__).resolve().parent.parent / "README.md"

PLACEHOLDERS = {
    "__UV_BIN__": "/opt/homebrew/bin/uv",
    "__UV_DIR__": "/opt/homebrew/bin",
    "__CODEX_DIR__": "/opt/homebrew/codex-bin",  # analyze(morning)と intel answer(poller の子)
    "__REPO_DIR__": "/tmp/repo",
    "__HOME__": "/tmp/home",
}


def plist_text_without_comments(name: str) -> str:
    text = (OPS_DIR / f"{name}.plist").read_text(encoding="utf-8")
    return re.sub(r"<!--.*?-->", "", text, flags=re.DOTALL)


def load_plist(name: str) -> dict:
    text = plist_text_without_comments(name)
    for placeholder, value in PLACEHOLDERS.items():
        text = text.replace(placeholder, value)
    # runbook の sed が置換する種類以外のプレースホルダが紛れていない(置換漏れ検知)
    assert not re.search(r"__[A-Z_]+__", text)
    return plistlib.loads(text.encode("utf-8"))


def test_labels_match_doctor_launchd_jobs() -> None:
    labels = {load_plist(job)["Label"] for job in LAUNCHD_JOBS}
    assert labels == set(LAUNCHD_JOBS)  # doctor #8 の検査対象と一致


def test_morning_plist_contract() -> None:
    plist = load_plist("com.intel.morning")
    assert plist["ProgramArguments"] == ["/opt/homebrew/bin/uv", "run", "intel", "run"]
    assert plist["StartCalendarInterval"] == {"Hour": 6, "Minute": 30}  # 仮 H5(設計 05 §1.1)
    assert "KeepAlive" not in plist  # 自動再実行しない(手動再走に一本化)
    # EnvironmentVariables は PATH/HOME のみ。ANTHROPIC_API_KEY を構成で遮断(設計 05 §1.1)
    assert set(plist["EnvironmentVariables"]) == {"PATH", "HOME"}
    # PATH に codex(node)の dir を含む。無いと analyze が「codex not found」で全 degraded(#72)
    assert "/opt/homebrew/codex-bin" in plist["EnvironmentVariables"]["PATH"]


def test_poller_plist_contract() -> None:
    plist = load_plist("com.intel.poller")
    assert plist["ProgramArguments"] == ["/opt/homebrew/bin/uv", "run", "intel", "poll"]
    assert plist["KeepAlive"] is True
    assert plist["ThrottleInterval"] == 30
    assert set(plist["EnvironmentVariables"]) == {"PATH", "HOME"}
    # poller が起動する `intel answer`(GH#126)も codex を使う。無いと返事が全件失敗する(#72)
    assert "/opt/homebrew/codex-bin" in plist["EnvironmentVariables"]["PATH"]
    # poller は常駐+内蔵タイマー。カレンダー起動を持たない(設計 05 §1.2)
    assert "StartCalendarInterval" not in plist


def test_codex_dir_comes_before_uv_dir_in_path() -> None:
    # uv と同じ dir に別の版の codex があっても、導入の手順で選んだ codex(と node)が先に見つかる。
    # 両方のジョブが codex を名前で起動するので、どちらの PATH も同じ並び(GH#347)
    for job in LAUNCHD_JOBS:
        dirs = load_plist(job)["EnvironmentVariables"]["PATH"].split(":")
        assert dirs.index("/opt/homebrew/codex-bin") < dirs.index("/opt/homebrew/bin")


def test_no_secrets_in_plists() -> None:
    for job in LAUNCHD_JOBS:
        text = plist_text_without_comments(job)  # コメントは説明用語を含むため除外
        assert "ANTHROPIC" not in text
        assert "TOKEN" not in text
        assert "/Users/" not in text  # 実パスの焼き込みなし(public safety)


@pytest.mark.parametrize("restored_db", ["missing", "invalid", "valid"])
def test_restore_checks_db_before_moving_existing_files(tmp_path: Path, restored_db: str) -> None:
    if shutil.which("sqlite3") is None:
        pytest.skip("sqlite3 CLI が必要")

    blocks = restore_blocks()
    check = blocks["アーカイブを展開して確かめる"][-1]
    [move] = blocks["手順 4. 確かめた DB を配置する"]

    db_path = tmp_path / "current" / "intel.db"
    db_path.parent.mkdir()
    db_path.write_bytes(b"existing database")
    sidecars = {suffix: f"existing {suffix}".encode() for suffix in ("-wal", "-shm")}
    for suffix, contents in sidecars.items():
        Path(f"{db_path}{suffix}").write_bytes(contents)

    restore_dir = tmp_path / "extracted"
    restore_dir.mkdir()
    if restored_db == "invalid":
        (restore_dir / "intel.db").write_bytes(b"not a sqlite database")
    elif restored_db == "valid":
        source = sqlite3.connect(tmp_path / "source.db")
        target = sqlite3.connect(restore_dir / "intel.db")
        try:
            source.execute("PRAGMA journal_mode=WAL")
            source.execute("CREATE TABLE sentinel (value TEXT)")
            source.execute("INSERT INTO sentinel VALUES ('restored')")
            source.commit()
            source.backup(target)
        finally:
            target.close()
            source.close()
        assert (restore_dir / "intel.db").read_bytes()[18:20] == b"\x02\x02"
        assert not (restore_dir / "intel.db-wal").exists()
        assert not (restore_dir / "intel.db-shm").exists()

    script = (
        "RESTORE_UNPACKED=1\nRESTORE_OK=\nRESTORE_PLACED=\n"
        + check
        + move
        + '[ "${RESTORE_PLACED}" = 1 ]\n'
    )
    result = subprocess.run(
        ["sh"],
        input=script,
        text=True,
        capture_output=True,
        env={"PATH": os.environ["PATH"], "DB_PATH": str(db_path), "RESTORE_DIR": str(restore_dir)},
        check=False,
    )

    saved = list(db_path.parent.glob("*.pre-restore.*"))
    if restored_db == "valid":
        assert result.returncode == 0, result.stderr
        connection = sqlite3.connect(db_path)
        try:
            assert connection.execute("SELECT value FROM sentinel").fetchone() == ("restored",)
        finally:
            connection.close()
        [saved_dir] = saved
        assert (saved_dir / "intel.db").read_bytes() == b"existing database"
        for suffix, contents in sidecars.items():
            assert (saved_dir / f"intel.db{suffix}").read_bytes() == contents
            assert not Path(f"{db_path}{suffix}").exists()
    else:
        assert result.returncode != 0
        assert "復旧を停止" in result.stdout
        assert db_path.read_bytes() == b"existing database"
        assert saved == []
        for suffix, contents in sidecars.items():
            assert Path(f"{db_path}{suffix}").read_bytes() == contents


@pytest.mark.parametrize("has_db", [False, True])
def test_restore_from_real_archive_into_home_without_config(tmp_path: Path, has_db: bool) -> None:
    """実際の世代を、~/.config の無い HOME へ、手順の順に 2 回戻す(GH#792・#793・#795)。"""
    if shutil.which("sqlite3") is None:
        pytest.skip("sqlite3 CLI が必要")
    home = tmp_path / "home"
    old = tmp_path / "old"  # 世代を作った Mac
    (old / "conf").mkdir(parents=True)
    (old / "conf" / "config.toml").write_text("", encoding="utf-8")
    (old / "conf" / ".env").write_text("TELEGRAM_BOT_TOKEN=tok\n", encoding="utf-8")
    (old / "conf" / ".env").chmod(0o644)
    (old / "my-profile.md").write_text("profile", encoding="utf-8")
    config = Config(
        config_dir=old / "conf",
        analysis=AnalysisConfig(profile_path=str(old / "my-profile.md")),
        storage=StorageConfig(
            db_path=str(old / "intel.db"), backup_dir=str(home / "Backups" / "intel")
        ),
    )
    conn = connect(old / "intel.db")
    try:
        conn.execute("CREATE TABLE sentinel (value TEXT)")
        conn.execute("INSERT INTO sentinel VALUES ('backup')")
        archive = backup_daily(conn, config, logging.getLogger("test-ops"))
    finally:
        conn.close()

    db_path = home / ".local" / "share" / "intel" / "intel.db"
    suffixes = ("", "-wal", "-shm", ".migrate.incomplete")
    if has_db:
        db_path.parent.mkdir(parents=True)
        for suffix in suffixes:
            Path(f"{db_path}{suffix}").write_text(f"original{suffix}", encoding="utf-8")

    blocks = restore_blocks()
    names = list(blocks)
    # 手順 0 は、launchd と、本番も含めた process の一覧に触れるので動かさない
    assert names[0].startswith("手順 0.") and names[-1].startswith("手順 8.")
    steps = "".join(block for name in names[1:-1] for block in blocks[name])
    date = archive.name.removeprefix("intel-").removesuffix(".tar.gz")
    steps = steps.replace("<日付>", date).replace("<ファイル名>", "my-profile.md")
    cleanup = "".join(blocks[names[-1]])
    log = tmp_path / "uv.log"
    write_tool(tmp_path / "bin" / "uv", 'echo "$*" >> "${TEST_TMP}/uv.log"')

    def run(script: str) -> str:
        # 手順は HOME の下を動かして消すので、一時の HOME だけを渡す。引数の無い mktemp -d は
        # TMPDIR を見ない(macOS)ので、展開先も一時の場所に作らせる
        guard = """[ "${HOME}" = "${TEST_HOME}" ] || exit 99
mktemp() {
  if [ $# -eq 1 ]; then command mktemp -d "${TEST_TMP}/extract.XXXXXX"; else command mktemp "$@"; fi
}
"""
        result = subprocess.run(
            ["sh"],
            input=guard + script,
            text=True,
            capture_output=True,
            env={
                "PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}",
                "HOME": str(home),
                "TEST_HOME": str(home),
                "TEST_TMP": str(tmp_path),
            },
            cwd=tmp_path,
            check=False,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        return result.stdout

    def restored() -> str:
        conn = sqlite3.connect(db_path)
        try:
            [(value,)] = conn.execute("SELECT value FROM sentinel").fetchall()
            conn.execute("UPDATE sentinel SET value = 'after first restore'")
            conn.commit()
            return value
        finally:
            conn.close()

    assert "復旧を停止" not in run(steps)
    assert log.read_text(encoding="utf-8").splitlines() == [
        "run intel doctor --cost",
        "run intel doctor",
    ]
    settings = home / ".config" / "intel"
    assert sorted(path.name for path in settings.iterdir()) == [
        ".env",
        "config.toml",
        "interest-profile.md",
    ]
    modes = [path.stat().st_mode & 0o777 for path in (settings / ".env", db_path, db_path.parent)]
    assert modes == [0o600, 0o600, 0o700]
    assert not Path(f"{db_path}.migrate.incomplete").exists()
    assert not list(tmp_path.glob("extract.*"))  # .env を含む展開先を残さない
    assert restored() == "backup"

    # 別の日付でやり直しても、最初の退避(元の DB)は残る
    [first] = db_path.parent.glob("*.pre-restore.*")
    assert "復旧を停止" not in run(steps)
    assert restored() == "backup"
    assert {path.name: path.read_text(encoding="utf-8") for path in first.iterdir()} == (
        {f"intel.db{suffix}": f"original{suffix}" for suffix in suffixes} if has_db else {}
    )
    saved = sorted(db_path.parent.glob("*.pre-restore.*"))
    assert len(saved) == 2
    [second] = [path for path in saved if path != first]
    conn = sqlite3.connect(second / "intel.db")
    try:
        assert conn.execute("SELECT value FROM sentinel").fetchone() == ("after first restore",)
    finally:
        conn.close()

    # 前の手順の退避も消し、名前が似ているだけのものは残す
    for suffix in ("", "-wal", "-shm", ".migrate.incomplete"):
        Path(f"{db_path}{suffix}.pre-restore").touch()
    (db_path.parent / "intel.db.pre-restore.copying.ABCDEF").mkdir()
    others = [
        "intel.db.pre-restore-notes.md",
        "intel.db.pre-restore.20261226-070000.ABCDEF.md",
        "intel.db.pre-restore.20261226-070000.bak.01",
        "intel.db.pre-restore.copying.01.bak",
        "intel.db.pre-restore.notes",
        "intel.db.test.pre-restore.20261226-070000.ABCDEF",
    ]
    for name in others:
        (db_path.parent / name).mkdir()
    not_dir = "intel.db.pre-restore.20261226-080000.ABCDEF"
    (db_path.parent / not_dir).touch()
    run(cleanup)
    assert sorted(path.name for path in db_path.parent.iterdir()) == sorted(
        ["intel.db", not_dir, *others]
    )
    (db_path.parent / "intel.db.pre-restore").mkdir()  # ファイルでないもの
    run(cleanup)
    assert (db_path.parent / "intel.db.pre-restore").is_dir()


@pytest.mark.parametrize("failing", ["cp", "rm"])
def test_restore_retry_keeps_existing_db_files_together(tmp_path: Path, failing: str) -> None:
    """退避の途中で失敗してやり直しても、元の一式は、いちばん古い退避にそろって残る(GH#792)。"""
    [move] = restore_blocks()["手順 4. 確かめた DB を配置する"]
    db_path = tmp_path / "current" / "intel.db"
    db_path.parent.mkdir()
    originals = {
        f"intel.db{s}": f"original{s}" for s in ("", "-wal", "-shm", ".migrate.incomplete")
    }
    for name, text in originals.items():
        (db_path.parent / name).write_text(text, encoding="utf-8")
    restore_dir = tmp_path / "extracted"
    restore_dir.mkdir()
    (restore_dir / "intel.db").write_text("restored", encoding="utf-8")
    # 1 回目だけ、一式の途中で失敗する
    first = '[ ! -e "${TEST_TMP}/failed" ] && touch "${TEST_TMP}/failed"'
    write_tool(
        tmp_path / "bin" / failing,
        f'case "$*" in *-wal*) {first} && /bin/rm -f -- "$3" && exit 1 ;; esac\nexec /bin/rm "$@"'
        if failing == "rm"
        else f'case "$2" in *-wal) {first} && exit 1 ;; esac\nexec /bin/cp "$@"',
    )

    def run() -> str:
        return subprocess.run(
            ["sh"],
            input="RESTORE_OK=1\nRESTORE_PLACED=\n" + move,
            text=True,
            capture_output=True,
            env={
                "PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}",
                "DB_PATH": str(db_path),
                "RESTORE_DIR": str(restore_dir),
                "TEST_TMP": str(tmp_path),
            },
            check=False,
        ).stdout

    assert "復旧を停止" in run()
    assert (restore_dir / "intel.db").exists()
    assert db_path.exists() is (failing == "cp")
    assert all((db_path.parent / name).exists() for name in originals if name != "intel.db")
    assert run() == ""
    assert db_path.read_text(encoding="utf-8") == "restored"
    finished = [path for path in db_path.parent.glob("*.pre-restore.2*")]
    whole = [{f.name: f.read_text(encoding="utf-8") for f in path.iterdir()} for path in finished]
    assert originals in whole
    assert len(whole) == (1 if failing == "cp" else 2)


def restore_blocks() -> dict[str, list[str]]:
    """復旧手順の見出しごとの command。"""
    steps = RUNBOOK.read_text(encoding="utf-8").split("**復旧手順**", 1)[1].split("\n### ", 1)[0]
    return {part.split("\n", 1)[0]: code_blocks(part) for part in steps.split("\n#### ")[1:]}


def code_blocks(text: str) -> list[str]:
    blocks = re.findall(r"(?ms)^( *)```sh\n(.*?)^\1```", text)
    return [re.sub(rf"(?m)^{indent}", "", body) for indent, body in blocks]


def has_comment(line: str) -> bool:
    # 引用した # は説明ではない
    unquoted = re.sub(r"'[^']*'|\"(?:\\.|[^\"\\])*\"", "Q", line)
    return re.search(r"(^|\s)#", unquoted) is not None


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("# 説明", True),
        ("  #    (b) `intel answer` の説明", True),
        ("db=~/x.db   # 説明", True),
        ('  "SELECT 1;" # 説明', True),
        ("'a' # 説明", True),
        ("echo '# 6' \"# 6\"", False),
        ('echo "doctor \\" #6\\""', False),
        ("a=${#b}; grep '^#!' x", False),
    ],
)
def test_comment_is_told_from_quoted_hash(line: str, expected: bool) -> None:
    assert has_comment(line) is expected


@pytest.mark.parametrize("path", [README, RUNBOOK], ids=lambda path: path.name)
def test_shell_blocks_have_no_comments(path: Path) -> None:
    # 対話の zsh は # をコメントとして扱わない。説明が引数になるか行ごと失敗し、`…` は実行される
    # (GH#754)
    lines = "".join(code_blocks(path.read_text(encoding="utf-8"))).splitlines()
    assert lines
    assert [line for line in lines if has_comment(line)] == []


def test_readme_update_stops_poller_before_pull() -> None:
    # 止めずに pull すると、新しいコードの子が適用した表を、古いコードの poller が使う(GH#745)
    readme = README.read_text(encoding="utf-8")
    section = readme.split("**コードを更新したとき**", 1)[1].split("\n## ", 1)[0]
    commands = "".join(code_blocks(section))
    order = ["bootout", "pgrep", "git rev-parse", "git pull", "uv sync", "git reset", "bootstrap"]
    positions = [commands.index(command) for command in order]
    assert positions == sorted(positions)
    assert "#" not in commands  # 対話の zsh は、行の途中の # をコメントとして扱わない


def write_tool(path: Path, body: str) -> None:
    path.parent.mkdir(exist_ok=True)
    path.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
    path.chmod(0o755)


def test_readme_update_stops_on_failure_and_can_go_back(tmp_path: Path) -> None:
    # pull か sync が失敗したら先へ進まず、やり直しても、更新の前のコードへ戻せる
    section = README.read_text(encoding="utf-8").split("**コードを更新したとき**", 1)[1]
    blocks = code_blocks(section)
    remember = next(block for block in blocks if "git rev-parse" in block)
    update = next(block for block in blocks if "git pull" in block)
    undo = next(block for block in blocks if "git reset" in block)
    assert "git pull --ff-only" in update  # 失敗したときに、作業ツリーを途中の状態にしない
    head, log, fail = tmp_path / "head", tmp_path / "log", tmp_path / "fail"
    head.write_text("old\n", encoding="utf-8")
    write_tool(
        tmp_path / "bin" / "git",
        f"""echo "git $*" >> "{log}"
[ "$1" = "$(cat "{fail}")" ] && exit 1
case "$1" in
  rev-parse) cat "{head}" ;;
  pull) echo new > "{head}" ;;
  reset) echo "$3" > "{head}" ;;
esac""",
    )
    write_tool(tmp_path / "bin" / "uv", f'echo "uv $*" >> "{log}"\n[ "$1" != "$(cat "{fail}")" ]')

    def run(failing: str, script: str) -> str:
        """failing の段だけが失敗する。どの段を呼んだかの記録を返す。"""
        fail.write_text(failing, encoding="utf-8")
        log.write_text("", encoding="utf-8")
        script = f'fail() {{ printf %s "$1" > "{fail}"; }}\n' + script
        env = {"PATH": f"{tmp_path / 'bin'}:/usr/bin:/bin"}
        subprocess.run(["sh"], input=script, text=True, capture_output=True, env=env, check=False)
        return log.read_text(encoding="utf-8")

    assert "uv" not in run("pull", remember + update)
    assert head.read_text(encoding="utf-8") == "old\n"
    calls = run("sync", remember + update + "fail none\n" + update)
    assert calls.count("git diff --stat old HEAD") == 2  # やり直しても、同じ所から比べる
    assert calls.rstrip().endswith("uv sync")
    head.write_text("old\n", encoding="utf-8")
    calls = run("sync", remember + update + update + "fail none\n" + undo)
    assert head.read_text(encoding="utf-8") == "old\n"
    assert calls.rstrip().endswith("uv run intel doctor")  # 台帳が先に進んでいないかを見る


def make_db(path: Path, migrations: list[Path], migrations_dir: Path) -> None:
    migrations_dir.mkdir(parents=True)
    for migration in migrations:
        shutil.copy(migration, migrations_dir)
    conn = connect(path)
    try:
        apply_migrations(conn, path, migrations_dir)
    finally:
        conn.close()


def ledger(path: Path) -> int:
    conn = sqlite3.connect(path)
    try:
        return conn.execute("SELECT max(version) FROM schema_migrations").fetchone()[0]
    finally:
        conn.close()


def test_readme_tries_migration_on_copy_of_production_db(tmp_path: Path) -> None:
    if shutil.which("sqlite3") is None:
        pytest.skip("sqlite3 CLI が必要")
    readme = README.read_text(encoding="utf-8")
    script = code_blocks(readme.split("**migration を本番の DB のコピーで試す**", 1)[1])[0]
    assert script.count("sqlite3 ") == script.count("sqlite3 -init /dev/null ")

    # 本番の DB は最後の 1 本が未適用
    all_migrations = sorted(MIGRATIONS_DIR.glob("*.sql"))
    home, seen, mine = (tmp_path / name for name in ("home", "seen", "mine"))
    production_db = home / ".local" / "share" / "intel" / "intel.db"
    for directory in (production_db.parent, seen, mine):
        directory.mkdir(parents=True)
    # --cost は本物を動かす。フラグなしの doctor は codex を呼ぶので、代わりに、できたコピーを控える
    write_tool(
        tmp_path / "bin" / "uv",
        f"""shift 2
case "$*" in
  *--cost*) exec "{sys.executable}" -m app.cli "$@" ;;
  *) cp "$(dirname "$3")"/intel.db* "{seen}"; dirname "$3" > "{seen}/work" ;;
esac""",
    )

    def run() -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["sh"],
            input=script,
            text=True,
            capture_output=True,
            env={
                **os.environ,
                "HOME": str(home),
                "PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}",
                "work": str(mine),  # 同じ名前の変数を、前から使っているシェル
            },
            cwd=README.parent,
            check=False,
        )

    # コピー元を間違えたら、空の DB を作って成功したように見せない。関係の無い directory も消さない
    assert run().returncode != 0
    assert not production_db.exists()
    assert not list(seen.iterdir())
    assert mine.is_dir()

    make_db(production_db, all_migrations[:-1], tmp_path / "prod" / "migrations")
    conn = connect(production_db)
    conn.execute("INSERT INTO telegram_state (key, value) VALUES ('from', 'production')")
    conn.close()
    result = run()
    assert result.returncode == 0, result.stderr
    assert ledger(seen / "intel.db") == len(all_migrations)
    assert ledger(production_db) == len(all_migrations) - 1
    conn = connect(seen / "intel.db")
    row = conn.execute("SELECT value FROM telegram_state WHERE key = 'from'").fetchone()
    conn.close()
    assert row["value"] == "production"
    # 本番のデータが入ったコピーを残さない(macOS の mktemp は TMPDIR を見ないので、場所を受け取る)
    work = Path((seen / "work").read_text(encoding="utf-8").strip())
    assert work.is_absolute() and not work.exists()
    assert mine.is_dir()


def test_runbook_undoes_migration_that_only_added_table(tmp_path: Path) -> None:
    if shutil.which("sqlite3") is None:
        pytest.skip("sqlite3 CLI が必要")
    runbook = RUNBOOK.read_text(encoding="utf-8")
    section = runbook.split("### 台帳がコードより先に進んだとき", 1)[1].split("\n## ", 1)[0]
    blocks = code_blocks(section)
    find = next(block for block in blocks if "今のコードに無い" in block and ".bak" not in block)
    copy = next(block for block in blocks if "UNDO_READY=1" in block)
    drop = next(block for block in blocks if "DROP TABLE" in block)
    check_bak = next(block for block in blocks if ".bak?" in block)

    # 個人の .sqliterc で、接続先(.open)や照合の出力(.headers on)が変わらないようにする
    everything = "".join(blocks)
    assert everything.count("sqlite3 ") == everything.count("sqlite3 -init /dev/null ")
    for block in (find, check_bak):
        assert block.count("sqlite3 ") == block.count("sqlite3 -init /dev/null -noheader -list ")

    all_migrations = sorted(MIGRATIONS_DIR.glob("*.sql"))
    last = len(all_migrations)
    extras = [tmp_path / f"{last + 1:03d}_one.sql", tmp_path / f"{last + 2:03d}_two.sql"]
    for extra in extras:
        table = extra.stem.split("_")[1]
        extra.write_text(f"CREATE TABLE {table} (id INTEGER) STRICT;", encoding="utf-8")
    db_path = tmp_path / "intel.db"
    backup = Path(f"{db_path}.before-undo")
    make_db(db_path, all_migrations, tmp_path / "code" / "migrations")
    make_db(db_path, [*all_migrations, *extras], tmp_path / "ahead" / "migrations")
    conn = connect(db_path)
    conn.execute("INSERT INTO telegram_state (key, value) VALUES ('after', 'kept')")
    conn.close()

    def run(script: str, **env: str) -> str:
        return subprocess.run(
            ["sh"],
            input=script,
            text=True,
            capture_output=True,
            env={**os.environ, "DB_PATH": str(db_path), **env},
            cwd=MIGRATIONS_DIR.parent,
            check=False,
        ).stdout

    def drop_table(table: str, version: int) -> str:
        return drop.replace("<足した表>", table).replace("<番号>", str(version))

    assert run(find).split() == [
        word for extra in extras for word in ("今のコードに無い:", extra.name)
    ]
    assert run(check_bak).split() == ["ok"]  # .bak は適用前なので、今のコードと合う

    # コピーを取れないとき、前のコピーがあるとき、書き換え忘れたまま貼ったときは、何も消さない
    write_tool(
        tmp_path / "bin" / "sqlite3",
        f'case "$*" in *.backup*) exit 1 ;; esac\nexec "{shutil.which("sqlite3")}" "$@"',
    )
    path = f"{tmp_path / 'bin'}:{os.environ['PATH']}"
    assert "コピーを取れません" in run(copy + drop_table("two", last + 2), PATH=path)
    assert ledger(db_path) == last + 2
    run(copy + drop)
    assert ledger(db_path) == last + 2
    assert ledger(backup) == last + 2
    assert "前に取ったコピー" in run(copy + drop_table("two", last + 2))
    assert ledger(db_path) == last + 2
    backup.unlink()

    # 2 本を、番号の大きい方から消す。コピーは最初の 1 回だけ
    run(copy + drop_table("two", last + 2) + drop_table("one", last + 1))
    assert ledger(db_path) == last
    assert ledger(backup) == last + 2
    assert run(find) == ""
    conn = connect(db_path)
    try:
        assert apply_migrations(conn, db_path) == []  # 今のコードで起動できる
        row = conn.execute("SELECT value FROM telegram_state WHERE key = 'after'").fetchone()
        assert row["value"] == "kept"  # 適用した後に書いたデータは残る
        tables = {r["name"] for r in conn.execute("SELECT name FROM sqlite_master")}
        assert not tables & {"one", "two"}
    finally:
        conn.close()
