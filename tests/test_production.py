"""本番の DB の migration を、本番の checkout からだけ適用する(GH#745)。

HOME を一時 directory に差し替えて、本番の設定・DB・launchd の plist をその下に作る。checkout は
migration の置き場(migrations/)と .git だけを持つ directory で表す。
"""

import plistlib
import shutil
from pathlib import Path

import pytest
from typer.testing import CliRunner

from app import db, production
from app.cli import app
from app.db import (
    MIGRATIONS_DIR,
    MigrationError,
    MigrationRefusedError,
    apply_migrations,
    connect,
)
from app.production import LAUNCHD_JOBS


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    return home


def make_checkout(path: Path, *, linked: bool = False, extra: bool = False) -> Path:
    """migration を 1 本だけ持つ checkout。extra なら、未 merge の 2 本目も持つ。"""
    migrations = path / "migrations"
    migrations.mkdir(parents=True)
    (migrations / "001_first.sql").write_text("CREATE TABLE first (id INTEGER);", encoding="utf-8")
    if extra:
        (migrations / "002_not_merged.sql").write_text(
            "CREATE TABLE not_merged (id INTEGER);", encoding="utf-8"
        )
    if linked:
        (path / ".git").write_text("gitdir: /elsewhere/.git/worktrees/x\n", encoding="utf-8")
    else:
        (path / ".git").mkdir()
    return path


def install_plists(home: Path, working_dir: object, jobs: tuple[str, ...] = LAUNCHD_JOBS) -> None:
    agents = home / "Library" / "LaunchAgents"
    agents.mkdir(parents=True, exist_ok=True)
    for job in jobs:
        with (agents / f"{job}.plist").open("wb") as f:
            plistlib.dump({"Label": job, "WorkingDirectory": working_dir}, f)


def write_default_config(home: Path, text: str) -> None:
    config_dir = home / ".config" / "intel"
    config_dir.mkdir(parents=True, exist_ok=True)
    (config_dir / "config.toml").write_text(text, encoding="utf-8")


def default_db(home: Path) -> Path:
    return home / ".local" / "share" / "intel" / "intel.db"


def migrate(checkout: Path, db_path: Path) -> list[str]:
    conn = connect(db_path)
    try:
        return apply_migrations(conn, db_path, checkout / "migrations")
    finally:
        conn.close()


def state(db_path: Path) -> tuple[list[int], set[str]]:
    conn = connect(db_path)
    try:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        versions = []
        if "schema_migrations" in tables:
            rows = conn.execute("SELECT version FROM schema_migrations ORDER BY 1")
            versions = [r[0] for r in rows]
        return versions, tables
    finally:
        conn.close()


@pytest.mark.parametrize("linked", [True, False], ids=["worktree", "clone"])
def test_other_checkout_does_not_migrate_production_db(
    tmp_path: Path, home: Path, linked: bool
) -> None:
    prod = make_checkout(tmp_path / "prod")
    dev = make_checkout(tmp_path / "dev", linked=linked, extra=True)
    install_plists(home, str(prod))
    assert migrate(prod, default_db(home)) == ["001_first.sql"]  # 本番は今までどおり自動で適用する
    before = state(default_db(home))
    backup = default_db(home).with_name("intel.db.bak")
    backup.unlink()

    with pytest.raises(MigrationError, match="002_not_merged.sql") as e:
        migrate(dev, default_db(home))
    assert str(prod) in str(e.value)  # どの checkout から適用するかを示す

    assert state(default_db(home)) == before
    assert not backup.exists()  # 戻す先になる .bak を、止めた起動で作り直さない
    assert not default_db(home).with_name("intel.db.migrate.incomplete").exists()
    assert migrate(prod, default_db(home)) == []  # 本番の起動は通り続ける


def test_without_plist_only_linked_worktree_is_refused(tmp_path: Path, home: Path) -> None:
    # 初回のセットアップでは、launchd に登録する前に DB を作る(README の手順 5)
    assert migrate(make_checkout(tmp_path / "prod"), default_db(home)) == ["001_first.sql"]
    dev = make_checkout(tmp_path / "dev", linked=True, extra=True)
    with pytest.raises(MigrationError, match="worktree"):
        migrate(dev, default_db(home))
    assert state(default_db(home))[0] == [1]


def test_production_checkout_can_be_a_linked_worktree_or_a_symlink(
    tmp_path: Path, home: Path
) -> None:
    # 本番かどうかは plist が決める。path の書き方の違いでは止めない
    prod = make_checkout(tmp_path / "prod", linked=True)
    link = tmp_path / "link"
    link.symlink_to(prod)
    install_plists(home, str(link))
    assert migrate(prod, default_db(home)) == ["001_first.sql"]


def test_each_job_alone_identifies_production_checkout(tmp_path: Path, home: Path) -> None:
    prod = make_checkout(tmp_path / "prod")
    dev = make_checkout(tmp_path / "dev", extra=True)
    for job in LAUNCHD_JOBS:
        shutil.rmtree(home / "Library", ignore_errors=True)
        install_plists(home, str(prod), (job,))
        with pytest.raises(MigrationError):
            migrate(dev, default_db(home))
    assert migrate(prod, default_db(home)) == ["001_first.sql"]


@pytest.mark.parametrize(
    "broken",
    ["not a plist", "missing key", "wrong type", "list", "moved", "unreadable", "relative"],
)
def test_unusable_plist_does_not_stop_production(
    tmp_path: Path, home: Path, monkeypatch: pytest.MonkeyPatch, broken: str
) -> None:
    # 本番の場所が分からないときに止めると、朝の配信が止まる。通常の checkout は通す
    agents = home / "Library" / "LaunchAgents"
    working_dirs = {"wrong type": 1, "relative": "."}  # 相対 path は、実行中の場所を指してしまう
    install_plists(home, working_dirs.get(broken, str(tmp_path / "moved-away")))
    for job in LAUNCHD_JOBS:
        plist = agents / f"{job}.plist"
        if broken == "not a plist":
            plist.write_text("<plist><dict>", encoding="utf-8")
        elif broken == "missing key":
            plist.write_bytes(plistlib.dumps({"Label": job}))
        elif broken == "list":
            plist.write_bytes(plistlib.dumps([job]))
        elif broken == "unreadable":
            plist.unlink()
            plist.mkdir()
    assert migrate(make_checkout(tmp_path / "prod"), default_db(home)) == ["001_first.sql"]
    dev = make_checkout(tmp_path / "dev", linked=True, extra=True)
    monkeypatch.chdir(dev)
    with pytest.raises(MigrationError):
        migrate(dev, default_db(home))


def test_relative_plist_does_not_hide_the_other_job(
    tmp_path: Path, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_plists(home, ".", LAUNCHD_JOBS[:1])
    install_plists(home, str(make_checkout(tmp_path / "prod")), LAUNCHD_JOBS[1:])
    dev = make_checkout(tmp_path / "dev")
    monkeypatch.chdir(dev)
    with pytest.raises(MigrationError):
        migrate(dev, default_db(home))


def test_refused_start_leaves_db_without_ledger(tmp_path: Path, home: Path) -> None:
    # 台帳がまだ無い DB でも、止めた起動で台帳の表を作らない
    install_plists(home, str(make_checkout(tmp_path / "prod")))
    with pytest.raises(MigrationError):
        migrate(make_checkout(tmp_path / "dev"), default_db(home))
    assert state(default_db(home)) == ([], set())


def test_relative_db_path_starts_from_production_checkout(
    tmp_path: Path, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # launchd は WorkingDirectory でジョブを動かすので、設定の相対 path は本番の checkout の下を指す
    prod = make_checkout(tmp_path / "prod")
    dev = make_checkout(tmp_path / "dev", linked=True, extra=True)
    install_plists(home, str(prod))
    write_default_config(home, '[storage]\ndb_path = "data/intel.db"\n')
    assert migrate(prod, prod / "data" / "intel.db") == ["001_first.sql"]
    monkeypatch.chdir(dev)
    with pytest.raises(MigrationError):
        migrate(dev, prod / "data" / "intel.db")
    # 開発用の checkout で同じ設定を使うと、その checkout の下の別の DB を開く
    assert migrate(dev, Path("data/intel.db")) == ["001_first.sql", "002_not_merged.sql"]


def test_other_db_is_migrated_from_any_checkout(tmp_path: Path, home: Path) -> None:
    install_plists(home, str(make_checkout(tmp_path / "prod")))
    dev = make_checkout(tmp_path / "dev", linked=True, extra=True)
    migrate(tmp_path / "prod", default_db(home))
    assert migrate(dev, tmp_path / "copy.db") == ["001_first.sql", "002_not_merged.sql"]


def test_production_db_is_the_one_in_default_config(tmp_path: Path, home: Path) -> None:
    # launchd の 2 ジョブは --config-dir を渡さないので、既定の設定が指す DB が本番になる
    install_plists(home, str(make_checkout(tmp_path / "prod")))
    dev = make_checkout(tmp_path / "dev", linked=True, extra=True)
    write_default_config(home, '[storage]\ndb_path = "~/data/prod.db"\n')
    with pytest.raises(MigrationError):
        migrate(dev, home / "data" / "prod.db")
    link = tmp_path / "link.db"
    link.symlink_to(home / "data" / "prod.db")
    with pytest.raises(MigrationError):
        migrate(dev, link)  # 別の名前で開いても同じ DB
    assert migrate(dev, default_db(home)) == ["001_first.sql", "002_not_merged.sql"]


@pytest.mark.parametrize(
    "text",
    [
        "[storage",
        "",
        "storage = 1\n",
        "[storage]\ndb_path = 1\n",
        '[storage]\ndb_path = "~no-such-user-745/intel.db"\n',
        '[unknown]\nkey = "x"\n',
    ],
)
def test_default_db_is_production_when_config_does_not_name_one(
    tmp_path: Path, home: Path, text: str
) -> None:
    install_plists(home, str(make_checkout(tmp_path / "prod")))
    write_default_config(home, text)
    with pytest.raises(MigrationError):
        migrate(make_checkout(tmp_path / "dev"), default_db(home))


def test_nothing_is_read_without_pending_migrations(
    tmp_path: Path, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prod = make_checkout(tmp_path / "prod")
    install_plists(home, str(prod))
    migrate(prod, default_db(home))

    def unexpected(*args: object) -> None:
        raise AssertionError("未適用が無いのに、本番の checkout かを調べた")

    monkeypatch.setattr(db, "migration_refusal", unexpected)
    assert migrate(make_checkout(tmp_path / "dev", linked=True), default_db(home)) == []


def test_cli_from_other_checkout_does_not_touch_production_ledger(
    tmp_path: Path, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 本物の migration の置き場(この checkout)から、既定の設定の CLI を動かす
    install_plists(home, str(make_checkout(tmp_path / "prod")))
    write_default_config(home, "")
    config_dir = str(home / ".config" / "intel")
    result = CliRunner().invoke(app, ["doctor", "--cost", "--config-dir", config_dir])
    assert result.exit_code == 1
    assert isinstance(result.exception, MigrationError)
    assert state(default_db(home)) == ([], set())

    install_plists(home, str(MIGRATIONS_DIR.parent))
    result = CliRunner().invoke(app, ["doctor", "--cost", "--config-dir", config_dir])
    assert result.exit_code == 0, result.output
    assert state(default_db(home))[0]


def test_run_from_other_checkout_is_not_told_as_production_failure(
    tmp_path: Path, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 開発用の checkout からの起動を止めたことは、本番の異常ではない(GH#751)
    from app import logs, run

    install_plists(home, str(make_checkout(tmp_path / "prod")))
    write_default_config(home, "[telegram]\nowner_user_id = 1\nowner_chat_id = 10\n")
    config_dir = home / ".config" / "intel"
    (config_dir / ".env").write_text("TELEGRAM_BOT_TOKEN=test-token\n", encoding="utf-8")
    (config_dir / ".env").chmod(0o600)
    monkeypatch.setattr(logs, "DEFAULT_LOG_DIR", tmp_path / "logs")
    monkeypatch.setattr(run, "create_api", lambda env: pytest.fail("知らせない"))
    result = CliRunner().invoke(app, ["run", "--config-dir", str(config_dir)])
    assert result.exit_code == 1
    assert isinstance(result.exception, MigrationRefusedError)


def test_refusal_is_none_for_production_checkout(tmp_path: Path, home: Path) -> None:
    prod = make_checkout(tmp_path / "prod")
    install_plists(home, str(prod))
    connect(default_db(home)).close()
    assert production.migration_refusal(prod, default_db(home)) is None
    assert production.migration_refusal(make_checkout(tmp_path / "dev"), default_db(home))


@pytest.mark.parametrize(
    "spelling", ["same", "symlink", "link to missing", "case", "other name", "other place"]
)
def test_production_db_is_recognized_before_it_exists(
    tmp_path: Path, home: Path, spelling: str
) -> None:
    # DB を作る前の doctor も、作れない checkout で「作る」と案内しない
    install_plists(home, str(make_checkout(tmp_path / "prod")))
    dev = make_checkout(tmp_path / "dev")
    (tmp_path / "link").symlink_to(home)
    (tmp_path / "link.db").symlink_to(default_db(home))
    if spelling == "case" and not (tmp_path / "HOME").exists():
        pytest.skip("大文字小文字を区別するファイルシステム")
    path = {
        "same": default_db(home),
        "symlink": default_db(tmp_path / "link"),
        "link to missing": tmp_path / "link.db",
        "case": default_db(tmp_path / "HOME"),
        "other name": default_db(home).with_name("copy.db"),
        "other place": tmp_path / "copy" / "intel.db",
    }[spelling]
    assert not default_db(home).parent.exists()
    refused = production.migration_refusal(dev, path) is not None
    assert refused is (not spelling.startswith("other"))
