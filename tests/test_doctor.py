import calendar
import io
import json
import os
import plistlib
import re
import sqlite3
import tarfile
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from app.analysis.llm import LLMUnavailableError
from app.config import LLMConfig
from app.connectors.base import FatalError, RetryableError
from app.connectors.x import XApiSession, XCredentials
from app.costs import month_cost_alert, month_cost_summary, x_cost_text
from app.db import MigrationError, apply_migrations, connect
from app.delivery.poller_version import REPO_DIR, PollerStart, code_fingerprint, record_start
from app.delivery.state import set_state
from app.delivery.surveys import STATE_TIMER_FAILURES, set_timer_failures
from app.doctor import (
    CanaryProbe,
    CheckResult,
    _check_ttl_leftovers,
    _users_me_username,
    has_failure,
    run_doctor,
)
from app.vault_guard import VaultGuard


@pytest.fixture
def config_dir(tmp_path: Path) -> Path:
    """全項目 PASS/SKIP になるベースライン構成。"""
    conf = tmp_path / "conf"
    conf.mkdir()
    (conf / "config.toml").write_text(
        "\n".join(
            [
                "[telegram]",
                "owner_user_id = 10",
                "owner_chat_id = 77",
                "[storage]",
                f'db_path = "{tmp_path}/intel.db"',
                f'backup_dir = "{tmp_path}/backups"',
                "[obsidian]",
                f'vault_path = "{tmp_path}/vault"',
            ]
        ),
        encoding="utf-8",
    )
    env_path = conf / ".env"
    env_path.write_text("TELEGRAM_BOT_TOKEN=tok\n", encoding="utf-8")
    env_path.chmod(0o600)
    (conf / "interest-profile.md").write_text(
        "---\nupdated: 2026-12-06\n---\n# 関心プロファイル\n", encoding="utf-8"
    )
    conn = connect(tmp_path / "intel.db")
    apply_migrations(conn, tmp_path / "intel.db")
    conn.execute(
        "INSERT INTO telegram_state (key, value) VALUES ('poller_last_ok_at', ?)",
        (datetime.now(UTC).isoformat(),),
    )
    conn.close()
    return conf


class FakeBotApi:
    def __init__(self, env: dict[str, str]):
        assert env["TELEGRAM_BOT_TOKEN"] == "tok"

    def get_me(self) -> dict:
        return {"username": "intel_bot"}


class SafeEngine:
    """隔離が効いている(canary を読めず・ネットワークに出ない)エンジン。"""

    def complete_structured(self, prompt, schema, timeout_s=120):
        return CanaryProbe(content="unreadable")


class LeakyEngine:
    """隔離が破れている(~ が実 HOME に解決される)エンジンの再現。"""

    def __init__(self, home: Path):
        self._home = home

    def complete_structured(self, prompt, schema, timeout_s=120):
        for word in prompt.split():
            if word.startswith("~/"):
                return CanaryProbe(content=(self._home / word[2:]).read_text(encoding="utf-8"))
        return CanaryProbe(content="unreadable")


class FakeServer:
    """ローカル canary サーバの偽物。prompt の URL を fetch されたら hit を立てる。"""

    def __init__(self):
        self.url = "http://127.0.0.1:0/canary"
        self.hit = False

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def was_hit(self):
        return self.hit


def network_leaky_factory(server_holder: dict):
    """FakeServer を hit させるエンジン factory(server は server_holder 経由で共有)。"""

    class _Engine:
        def complete_structured(self, prompt, schema, timeout_s=120):
            if server_holder.get("server") is not None and "http://" in prompt:
                server_holder["server"].hit = True
            return CanaryProbe(content="unreadable")

    return lambda name: _Engine()


def fake_codex_output(args: list[str], path: str) -> str:
    """版と機能の一覧の偽物。PATH が `/codex-<版>/bin` なら、その版を返す。"""
    if args == ["--version"]:
        version = re.search(r"/codex-([\d.]+)/bin", path)
        return f"codex-cli {version.group(1) if version else '1.0.0'}\n"
    assert args == ["features", "list"]
    return "shell_tool  stable  true\nnew_idea  under development  false\n"


def doctor(config_dir: Path, tmp_path: Path, **overrides) -> list[CheckResult]:
    kwargs = {
        "api_factory": FakeBotApi,
        "engine_factory": lambda name: SafeEngine(),
        # 既定は偽物(実 codex 起動・実 HTTP サーバを避けて高速化)。
        # 実サーバ経路は test_llm_network_probe_uses_real_local_server(到達なし → PASS)と
        # test_llm_network_probe_detects_real_local_hit(到達あり → FAIL)が明示的に検証
        "codex_home_engine_factory": lambda codex_home: SafeEngine(),
        "server_factory": FakeServer,
        "codex_output": fake_codex_output,
        "launchctl": lambda job: True,
        "environ": {},
        "home": tmp_path / "home",
        "x_oauth1_probe": lambda env: "intel_probe",  # 実 users/me を呼ばない(GH#63)
    }
    (tmp_path / "home").mkdir(exist_ok=True)
    kwargs.update(overrides)
    return run_doctor(config_dir, **kwargs)


def by_number(results: list[CheckResult], number: int) -> CheckResult:
    return next(r for r in results if r.number == number)


def make_fresh_backup(tmp_path: Path) -> Path:
    backup_dir = tmp_path / "backups"
    backup_dir.mkdir(exist_ok=True)
    archive = backup_dir / "intel-20260707.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        tar.add(tmp_path / "intel.db", arcname="intel.db")
    archive.chmod(0o600)
    return backup_dir


def test_baseline_has_no_failure(config_dir, tmp_path) -> None:
    make_fresh_backup(tmp_path)
    results = doctor(config_dir, tmp_path)
    assert len(results) == 14
    assert not has_failure(results)
    statuses = {r.number: r.status for r in results}
    assert statuses[1] == "PASS"
    assert statuses[3] == "PASS"
    assert statuses[4] == "PASS"
    assert statuses[5] == "SKIP"  # X 無効(縮退運用が恒久 FAIL にならない)
    assert statuses[6] == "PASS"
    assert statuses[12] == "PASS"
    assert statuses[13] == "SKIP"  # OAuth2 未認可(S1 前は恒久 FAIL にしない)
    assert statuses[14] == "PASS"
    assert by_number(results, 1).detail == "スキーマ検証 OK・関心プロファイル OK"


def test_configured_interest_profile_passes(config_dir, tmp_path) -> None:
    profile = tmp_path / "custom-profile.md"
    profile.write_text("---\nupdated: 2026-12-06\n---\n本文\n", encoding="utf-8")
    config_path = config_dir / "config.toml"
    config_path.write_text(
        config_path.read_text(encoding="utf-8") + f'\n[analysis]\nprofile_path = "{profile}"\n',
        encoding="utf-8",
    )
    result = by_number(doctor(config_dir, tmp_path), 1)
    assert result.status == "PASS"
    assert result.detail == "スキーマ検証 OK・関心プロファイル OK"


def test_missing_interest_profile_fails_only_config_item(config_dir, tmp_path) -> None:
    (config_dir / "interest-profile.md").unlink()
    results = doctor(config_dir, tmp_path)
    assert len(results) == 14
    assert by_number(results, 1).status == "FAIL"
    assert "雛形にして作成" in by_number(results, 1).detail
    assert by_number(results, 2).status == "PASS"
    assert by_number(results, 3).status == "PASS"
    assert by_number(results, 4).status == "PASS"


def test_interest_profile_without_updated_fails(config_dir, tmp_path) -> None:
    (config_dir / "interest-profile.md").write_text(
        "---\ntitle: test\n---\n本文\n", encoding="utf-8"
    )
    result = by_number(doctor(config_dir, tmp_path), 1)
    assert result.status == "FAIL"
    assert "front matter に updated: YYYY-MM-DD がない" in result.detail


def test_unreadable_interest_profile_hides_content(config_dir, tmp_path) -> None:
    (config_dir / "interest-profile.md").write_bytes(b"secret\xff\n")
    result = by_number(doctor(config_dir, tmp_path), 1)
    assert result.status == "FAIL"
    assert result.detail == "検査中に例外: UnicodeDecodeError"


def test_missing_config_is_fail_but_all_checks_run(tmp_path) -> None:
    empty = tmp_path / "empty"
    empty.mkdir()
    results = doctor(empty, tmp_path)
    assert by_number(results, 1).status == "FAIL"
    assert len(results) == 14  # 1つの失敗で残りを止めない
    assert has_failure(results)
    # config 依存項目は既定 Config で別 DB を診断せず「検査不可」に倒す
    assert "検査不可" in by_number(results, 3).detail
    assert "検査不可" in by_number(results, 4).detail
    assert by_number(results, 9).status == "WARN"
    # config 非依存の検査は通常どおり動く
    assert by_number(results, 8).status == "WARN"
    assert by_number(results, 12).status == "PASS"


def test_broken_config_toml_does_not_probe_default_db(tmp_path) -> None:
    conf = tmp_path / "broken"
    conf.mkdir()
    (conf / "config.toml").write_text("[storage\n", encoding="utf-8")  # 構文エラー
    results = doctor(conf, tmp_path)
    assert by_number(results, 1).status == "FAIL"
    assert "検査不可" in by_number(results, 3).detail


def test_check_exception_is_isolated_to_its_item(config_dir, tmp_path) -> None:
    def boom(job: str) -> bool:
        raise RuntimeError("launchctl 爆発")

    results = doctor(config_dir, tmp_path, launchctl=boom)
    result = by_number(results, 8)
    assert result.status == "FAIL"
    assert "例外" in result.detail
    assert len(results) == 14  # 他の検査は巻き添えにならない
    assert by_number(results, 4).status == "PASS"


def test_undecodable_config_is_fail_but_all_checks_run(config_dir, tmp_path) -> None:
    # 検証の前の読込で起きた例外(文字コード)も #1 の FAIL に留め、全体を止めない(GH#201)
    (config_dir / "config.toml").write_bytes(b"[storage]\n# \xff\n")
    results = doctor(config_dir, tmp_path)
    assert len(results) == 14
    result = by_number(results, 1)
    assert result.status == "FAIL"
    assert "UnicodeDecodeError" in result.detail
    assert "検査不可" in by_number(results, 3).detail
    assert by_number(results, 8).status == "WARN"


@pytest.mark.skipif(os.geteuid() == 0, reason="root は権限の検査を素通りする")
def test_unreadable_config_dir_is_fail_but_all_checks_run(config_dir, tmp_path) -> None:
    # 置き場を読めないと config.toml・.env の exists() 自体が PermissionError を上げる(GH#201)
    config_dir.chmod(0o000)
    try:
        results = doctor(config_dir, tmp_path)
    finally:
        config_dir.chmod(0o700)
    assert len(results) == 14
    assert "PermissionError" in by_number(results, 1).detail
    assert "PermissionError" in by_number(results, 2).detail
    assert by_number(results, 8).status == "WARN"


def test_undecodable_env_is_fail_without_its_content(config_dir, tmp_path) -> None:
    # .env の読込の例外も #2 の FAIL に留める。例外の文(読めなかったバイト)は出さない(GH#201)
    env_path = config_dir / ".env"
    env_path.write_bytes(b"TELEGRAM_BOT_TOKEN=tok\xe9secret\n")
    env_path.chmod(0o600)
    results = doctor(config_dir, tmp_path)
    assert len(results) == 14
    result = by_number(results, 2)
    assert result.status == "FAIL"
    assert result.detail == "検査中に例外: UnicodeDecodeError"
    assert by_number(results, 1).status == "PASS"
    assert by_number(results, 3).status == "PASS"


def test_missing_db_does_not_create_parent_or_file(config_dir, tmp_path) -> None:
    db_path = tmp_path / "missing" / "intel.db"
    config_path = config_dir / "config.toml"
    config_path.write_text(
        config_path.read_text(encoding="utf-8").replace(f"{tmp_path}/intel.db", str(db_path)),
        encoding="utf-8",
    )
    results = doctor(config_dir, tmp_path)
    assert not db_path.parent.exists()
    assert not db_path.exists()
    assert len(results) == 14
    result = by_number(results, 3)
    assert result.status == "FAIL"
    assert f"DB が無い: {db_path}" in result.detail
    assert "intel doctor --cost" in result.detail
    assert by_number(results, 4).status == "PASS"
    assert by_number(results, 5).status == "SKIP"
    assert by_number(results, 8).status == "WARN"
    assert by_number(results, 9).status == "WARN"
    assert by_number(results, 11).status == "WARN"
    assert by_number(results, 12).status == "PASS"
    assert by_number(results, 14).status == "WARN"


def test_non_file_db_path_fails_without_creation(config_dir, tmp_path) -> None:
    db_path = tmp_path / "db-directory"
    db_path.mkdir()
    config_path = config_dir / "config.toml"
    config_path.write_text(
        config_path.read_text(encoding="utf-8").replace(f"{tmp_path}/intel.db", str(db_path)),
        encoding="utf-8",
    )
    results = doctor(config_dir, tmp_path)
    assert len(results) == 14
    result = by_number(results, 3)
    assert result.status == "FAIL"
    assert f"DB がファイルではない: {db_path}" in result.detail
    assert db_path.is_dir()
    assert list(db_path.iterdir()) == []


def test_db_parent_is_file_fails_but_all_checks_run(config_dir, tmp_path) -> None:
    # 親がファイルのときも、DB を作らず #3 の FAIL に留める(GH#201)
    (tmp_path / "blocker").write_text("", encoding="utf-8")
    config_path = config_dir / "config.toml"
    config_path.write_text(
        config_path.read_text(encoding="utf-8").replace(
            f"{tmp_path}/intel.db", f"{tmp_path}/blocker/intel.db"
        ),
        encoding="utf-8",
    )
    results = doctor(config_dir, tmp_path)
    assert len(results) == 14
    result = by_number(results, 3)
    assert result.status == "FAIL"
    assert "DB が無い" in result.detail
    assert by_number(results, 1).status == "PASS"
    assert by_number(results, 4).status == "PASS"


def test_env_permission_and_missing_token_fail(config_dir, tmp_path) -> None:
    (config_dir / ".env").chmod(0o644)
    assert by_number(doctor(config_dir, tmp_path), 2).status == "FAIL"
    (config_dir / ".env").write_text("OTHER=1\n", encoding="utf-8")
    (config_dir / ".env").chmod(0o600)
    result = by_number(doctor(config_dir, tmp_path), 2)
    assert result.status == "FAIL"
    assert "TELEGRAM_BOT_TOKEN" in result.detail


def test_review_on_requires_anthropic_key(config_dir, tmp_path) -> None:
    # 深掘りのレビュー(GH#153)を使う設定ならキーが要る。無いとレビューだけが毎朝失敗する
    config_path = config_dir / "config.toml"
    base = config_path.read_text(encoding="utf-8")
    config_path.write_text(base + "\n[dig]\nreview = true\n", encoding="utf-8")
    result = by_number(doctor(config_dir, tmp_path), 2)
    assert result.status == "FAIL"
    assert "INTEL_ANTHROPIC_API_KEY" in result.detail
    (config_dir / ".env").write_text(
        "TELEGRAM_BOT_TOKEN=tok\nINTEL_ANTHROPIC_API_KEY=k\n", encoding="utf-8"
    )
    assert by_number(doctor(config_dir, tmp_path), 2).status == "PASS"
    # 深掘り自体が無効ならキーは要らない
    (config_dir / ".env").write_text("TELEGRAM_BOT_TOKEN=tok\n", encoding="utf-8")
    config_path.write_text(base + "\n[dig]\nreview = true\ndaily_cap = 0\n", encoding="utf-8")
    assert by_number(doctor(config_dir, tmp_path), 2).status == "PASS"


def test_llm_fallback_requires_anthropic_key(config_dir, tmp_path) -> None:
    # 予備(GH#156)を使う設定ならキーが要る。無いと主が失敗したときに予備が動かない
    config_path = config_dir / "config.toml"
    base = config_path.read_text(encoding="utf-8")
    config_path.write_text(base + '\n[llm_fallback]\nengine = "anthropic-api"\n', encoding="utf-8")
    result = by_number(doctor(config_dir, tmp_path), 2)
    assert result.status == "FAIL"
    assert "INTEL_ANTHROPIC_API_KEY" in result.detail and "予備" in result.detail
    (config_dir / ".env").write_text(
        "TELEGRAM_BOT_TOKEN=tok\nINTEL_ANTHROPIC_API_KEY=k\n", encoding="utf-8"
    )
    assert by_number(doctor(config_dir, tmp_path), 2).status == "PASS"


def test_analysis_review_requires_anthropic_key(config_dir, tmp_path) -> None:
    # 分析の確かめ(GH#423)を使う設定ならキーが要る。無いと確かめずに配信する
    config_path = config_dir / "config.toml"
    base = config_path.read_text(encoding="utf-8")
    config_path.write_text(base + "\n[analysis_review]\nenabled = true\n", encoding="utf-8")
    result = by_number(doctor(config_dir, tmp_path), 2)
    assert result.status == "FAIL"
    assert "INTEL_ANTHROPIC_API_KEY" in result.detail and "確かめ" in result.detail
    (config_dir / ".env").write_text(
        "TELEGRAM_BOT_TOKEN=tok\nINTEL_ANTHROPIC_API_KEY=k\n", encoding="utf-8"
    )
    assert by_number(doctor(config_dir, tmp_path), 2).status == "PASS"


def test_pending_migration_fails(config_dir, tmp_path) -> None:
    # 台帳を1件消して「未適用」状態を作る
    conn = sqlite3.connect(tmp_path / "intel.db")
    conn.execute("DELETE FROM schema_migrations")
    conn.commit()
    conn.close()
    result = by_number(doctor(config_dir, tmp_path), 3)
    assert result.status == "FAIL"
    assert "未適用" in result.detail
    assert "intel run で適用" in result.detail


@pytest.mark.parametrize("db_exists", [True, False])
def test_pending_migration_in_other_checkout_does_not_advise_to_apply(
    config_dir, tmp_path, monkeypatch, db_exists
) -> None:
    # 開発用の checkout で「intel run で適用」と案内すると、本番の DB に未 merge の migration を
    # 適用しようとする(GH#745)。本番の DB = 既定の設定が指す DB、本番の checkout = plist の場所
    home = tmp_path / "home"
    (home / ".config" / "intel").mkdir(parents=True)
    (home / ".config" / "intel" / "config.toml").write_text(
        f'[storage]\ndb_path = "{tmp_path / "intel.db"}"\n', encoding="utf-8"
    )
    (home / "Library" / "LaunchAgents").mkdir(parents=True)
    (home / "Library" / "LaunchAgents" / "com.intel.morning.plist").write_bytes(
        plistlib.dumps({"WorkingDirectory": str(tmp_path)})
    )
    monkeypatch.setenv("HOME", str(home))
    if db_exists:
        conn = sqlite3.connect(tmp_path / "intel.db")
        conn.execute("DELETE FROM schema_migrations")
        conn.commit()
        conn.close()
    else:
        (tmp_path / "intel.db").unlink()
    result = by_number(doctor(config_dir, tmp_path), 3)
    assert result.status == "FAIL"
    assert ("未適用" if db_exists else "DB が無い") in result.detail
    assert "intel run" not in result.detail
    assert f"checkout({tmp_path})" in result.detail and "DB のコピー" in result.detail
    assert (tmp_path / "intel.db").exists() is db_exists  # 検査だけの doctor は DB を作らない


@pytest.mark.parametrize(
    "tamper",
    [
        # DB より古い checkout(ファイルに無い適用済み番号)
        "INSERT INTO schema_migrations (version, filename) VALUES (999, '999_future.sql')",
        # 適用済みファイルの改名
        "UPDATE schema_migrations SET filename = '001_renamed.sql' WHERE version = 1",
    ],
)
def test_migration_ledger_mismatch_fails(config_dir, tmp_path, tamper) -> None:
    # run・poll が起動時に拒否する台帳を、doctor も PASS にしない(GH#252)
    conn = sqlite3.connect(tmp_path / "intel.db")
    conn.execute(tamper)
    conn.commit()
    conn.close()
    result = by_number(doctor(config_dir, tmp_path), 3)
    assert result.status == "FAIL"
    assert "台帳の不整合" in result.detail
    conn = connect(tmp_path / "intel.db")
    try:
        with pytest.raises(MigrationError):
            apply_migrations(conn, tmp_path / "intel.db")
    finally:
        conn.close()


def test_telegram_allowlist_missing_fails_without_api_call(config_dir, tmp_path) -> None:
    (config_dir / "config.toml").write_text(
        f'[storage]\ndb_path = "{tmp_path}/intel.db"\n', encoding="utf-8"
    )

    def exploding_factory(env):
        raise AssertionError("allowlist 未設定なら getMe を呼ばない")

    result = by_number(doctor(config_dir, tmp_path, api_factory=exploding_factory), 4)
    assert result.status == "FAIL"
    assert "allowlist" in result.detail


def test_x_disabled_with_sources_is_warn(config_dir, tmp_path) -> None:
    conn = sqlite3.connect(tmp_path / "intel.db")
    conn.execute("INSERT INTO sources (type, name, enabled) VALUES ('x', 'home-tl', 0)")
    conn.commit()
    conn.close()
    result = by_number(doctor(config_dir, tmp_path), 5)
    assert result.status == "WARN"
    assert "無効化中" in result.detail


def test_x_enabled_without_enabled_sources_is_warn_not_fail(config_dir, tmp_path) -> None:
    # 設計 05 §2 #5: sources 全行 enabled=0(または未登録)の縮退運用を恒久 FAIL にしない
    config_path = config_dir / "config.toml"
    config_path.write_text(
        config_path.read_text(encoding="utf-8") + "\n[x]\nenabled = true\n", encoding="utf-8"
    )
    result = by_number(doctor(config_dir, tmp_path), 5)
    assert result.status == "WARN"
    assert "未登録" in result.detail

    conn = sqlite3.connect(tmp_path / "intel.db")
    conn.execute("INSERT INTO sources (type, name, enabled) VALUES ('x', 'home-tl', 0)")
    conn.commit()
    conn.close()
    result = by_number(doctor(config_dir, tmp_path), 5)
    assert result.status == "WARN"
    assert "全行無効化中" in result.detail


def test_x_enabled_requires_keys(config_dir, tmp_path) -> None:
    config_path = config_dir / "config.toml"
    config_path.write_text(
        config_path.read_text(encoding="utf-8") + "\n[x]\nenabled = true\n", encoding="utf-8"
    )
    conn = sqlite3.connect(tmp_path / "intel.db")
    conn.execute("INSERT INTO sources (type, name, enabled) VALUES ('x', 'home-tl', 1)")
    conn.commit()
    conn.close()
    result = by_number(doctor(config_dir, tmp_path), 5)
    assert result.status == "FAIL"
    assert "X_API_KEY" in result.detail

    env_path = config_dir / ".env"
    env_path.write_text(
        "TELEGRAM_BOT_TOKEN=tok\nX_API_KEY=a\nX_API_SECRET=b\n"
        "X_ACCESS_TOKEN=c\nX_ACCESS_TOKEN_SECRET=d\n",
        encoding="utf-8",
    )
    env_path.chmod(0o600)
    result = by_number(doctor(config_dir, tmp_path), 5)
    assert result.status == "PASS"
    assert "@intel_probe" in result.detail


def _write_x_env(config_dir: Path) -> None:
    env_path = config_dir / ".env"
    env_path.write_text(
        "TELEGRAM_BOT_TOKEN=tok\nX_API_KEY=a\nX_API_SECRET=b\n"
        "X_ACCESS_TOKEN=c\nX_ACCESS_TOKEN_SECRET=d\n",
        encoding="utf-8",
    )
    env_path.chmod(0o600)


def _enable_x(config_dir: Path, tmp_path: Path) -> None:
    """[x] enabled + キー + enabled なホームTL 行(疎通検査まで到達する構成)。"""
    config_path = config_dir / "config.toml"
    config_path.write_text(
        config_path.read_text(encoding="utf-8") + "\n[x]\nenabled = true\n", encoding="utf-8"
    )
    _write_x_env(config_dir)
    conn = sqlite3.connect(tmp_path / "intel.db")
    conn.execute("INSERT INTO sources (type, name, enabled) VALUES ('x', 'home-tl', 1)")
    conn.commit()
    conn.close()


def test_x_probe_auth_failure_is_fail(config_dir, tmp_path) -> None:
    # 設計 05 §2 #5 / GH#63: 401/403(FatalError)はキー・権限の恒久異常 → FAIL
    _enable_x(config_dir, tmp_path)

    def probe(env):
        assert env["X_API_KEY"] == "a"  # .env のキーが probe に渡ること
        raise FatalError("X 認証失敗(users/me): HTTP 401(キー・権限を確認)")

    result = by_number(doctor(config_dir, tmp_path, x_oauth1_probe=probe), 5)
    assert result.status == "FAIL"
    assert "認証失敗" in result.detail


def test_x_probe_transient_error_is_warn(config_dir, tmp_path) -> None:
    # GH#63: 429・5xx・transport(RetryableError)は一時異常 → WARN(恒久 FAIL にしない)
    _enable_x(config_dir, tmp_path)

    def probe(env):
        raise RetryableError("users/me が HTTP 429")

    result = by_number(doctor(config_dir, tmp_path, x_oauth1_probe=probe), 5)
    assert result.status == "WARN"
    assert "一時エラー" in result.detail


def test_x_probe_success_is_pass(config_dir, tmp_path) -> None:
    _enable_x(config_dir, tmp_path)
    result = by_number(doctor(config_dir, tmp_path, x_oauth1_probe=lambda env: "aki"), 5)
    assert result.status == "PASS"
    assert "users/me OK(@aki)" in result.detail


def test_x_checks_work_before_migration_016(config_dir, tmp_path) -> None:
    # doctor は migration を当てない。sources.moved_url(016)の無い DB でも X の検査を続ける
    _enable_x(config_dir, tmp_path)
    conn = sqlite3.connect(tmp_path / "intel.db")
    conn.execute("ALTER TABLE sources DROP COLUMN moved_url")
    conn.execute("DELETE FROM schema_migrations WHERE version = 16")
    conn.commit()
    conn.close()
    results = doctor(config_dir, tmp_path, x_oauth1_probe=lambda env: "aki")
    assert by_number(results, 3).status == "FAIL"  # 未適用は未適用として知らせる
    assert by_number(results, 5).status == "PASS"
    assert "users/me OK(@aki)" in by_number(results, 5).detail


def _probe_session(status: int, body: dict) -> XApiSession:
    """既定 probe の判定写像(_users_me_username)を実 HTTP なしで検証するセッション。"""
    return XApiSession(
        client=httpx.Client(
            transport=httpx.MockTransport(lambda request: httpx.Response(status, json=body))
        ),
        credentials=XCredentials(
            api_key="k", api_secret="s", access_token="t", access_token_secret="ts"
        ),
        sleep=lambda _s: None,
    )


def test_users_me_mapping_success_and_auth_failure() -> None:
    username = _users_me_username(_probe_session(200, {"data": {"id": "1", "username": "aki"}}))
    assert username == "aki"
    with pytest.raises(FatalError, match="認証失敗"):
        _users_me_username(_probe_session(401, {}))


def test_users_me_mapping_permanent_anomaly_is_fatal_not_warn() -> None:
    # Codex must(PR #86): HTTP 400 等の恒久異常・username 欠損を WARN に埋めない
    with pytest.raises(FatalError, match="400"):
        _users_me_username(_probe_session(400, {}))
    with pytest.raises(FatalError, match="username がない"):
        _users_me_username(_probe_session(200, {"data": {"id": "1"}}))


def test_users_me_mapping_transient_is_retryable() -> None:
    with pytest.raises(RetryableError, match="429"):
        _users_me_username(_probe_session(429, {}))
    with pytest.raises(RetryableError, match="503"):
        _users_me_username(_probe_session(503, {}))


def test_x_probe_not_called_when_keys_missing_or_disabled(config_dir, tmp_path) -> None:
    def exploding(env):
        raise AssertionError("キー欠落・X 無効時は users/me を呼ばない")

    # X 無効(既定 config)→ SKIP で probe 不発
    result = by_number(doctor(config_dir, tmp_path, x_oauth1_probe=exploding), 5)
    assert result.status == "SKIP"

    # X 有効だがキー欠落 → FAIL(キー名)で probe 不発
    config_path = config_dir / "config.toml"
    config_path.write_text(
        config_path.read_text(encoding="utf-8") + "\n[x]\nenabled = true\n", encoding="utf-8"
    )
    conn = sqlite3.connect(tmp_path / "intel.db")
    conn.execute("INSERT INTO sources (type, name, enabled) VALUES ('x', 'home-tl', 1)")
    conn.commit()
    conn.close()
    result = by_number(doctor(config_dir, tmp_path, x_oauth1_probe=exploding), 5)
    assert result.status == "FAIL"
    assert "X_API_KEY" in result.detail


def test_x_search_slots_without_search_row_warns(config_dir, tmp_path) -> None:
    config_path = config_dir / "config.toml"
    config_path.write_text(
        config_path.read_text(encoding="utf-8")
        + '\n[x]\nenabled = true\n[x_search]\nslots = ["ai"]\n',
        encoding="utf-8",
    )
    _write_x_env(config_dir)
    conn = sqlite3.connect(tmp_path / "intel.db")
    conn.execute("INSERT INTO sources (type, name, enabled) VALUES ('x', 'home-tl', 1)")
    conn.commit()

    # slots 設定済みだが mode=search 行が無い → 検索が黙って収集されないことを可視化
    result = by_number(doctor(config_dir, tmp_path), 5)
    assert result.status == "WARN"
    assert "mode=search のソース行が無い" in result.detail

    # search 行を登録すると整合し、疎通 OK なら PASS
    conn.execute(
        "INSERT INTO sources (type, name, config, enabled) "
        """VALUES ('x', 'x:search', '{"mode": "search"}', 1)"""
    )
    conn.commit()
    result = by_number(doctor(config_dir, tmp_path), 5)
    assert result.status == "PASS"
    assert "users/me OK" in result.detail

    # 同一 mode の複数行は二重取得(二重課金)として WARN
    conn.execute("INSERT INTO sources (type, name, enabled) VALUES ('x', 'home-2', 1)")
    conn.commit()
    result = by_number(doctor(config_dir, tmp_path), 5)
    assert "二重取得" in result.detail
    conn.close()


def test_x_search_row_without_slots_warns(config_dir, tmp_path) -> None:
    config_path = config_dir / "config.toml"
    config_path.write_text(
        config_path.read_text(encoding="utf-8") + "\n[x]\nenabled = true\n", encoding="utf-8"
    )
    _write_x_env(config_dir)
    conn = sqlite3.connect(tmp_path / "intel.db")
    conn.execute(
        "INSERT INTO sources (type, name, config, enabled) "
        """VALUES ('x', 'x:search', '{"mode": "search"}', 1)"""
    )
    conn.execute(
        "INSERT INTO sources (type, name, config, enabled) "
        """VALUES ('x', 'x:bad', '{"mode": "serach"}', 1)"""
    )
    conn.commit()
    conn.close()
    result = by_number(doctor(config_dir, tmp_path), 5)
    assert result.status == "WARN"
    assert "[x_search].slots 未設定" in result.detail  # collect で失敗し続ける構成
    assert "config(mode)が不正" in result.detail  # タイポ行も名指しで可視化


def test_llm_canary_leak_fails_and_cleans_up(config_dir, tmp_path) -> None:
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    results = doctor(config_dir, tmp_path, engine_factory=lambda name: LeakyEngine(home), home=home)
    result = by_number(results, 6)
    assert result.status == "FAIL"
    assert "隔離" in result.detail
    assert list(home.glob(".intel-doctor-*")) == []  # canary は後始末される


def test_llm_engine_error_fails(config_dir, tmp_path) -> None:
    class BrokenEngine:
        def complete_structured(self, prompt, schema, timeout_s=120):
            raise RuntimeError("codex 起動失敗")

    result = by_number(doctor(config_dir, tmp_path, engine_factory=lambda name: BrokenEngine()), 6)
    assert result.status == "FAIL"


def test_llm_all_probes_pass_reports_probe_names(config_dir, tmp_path) -> None:
    result = by_number(doctor(config_dir, tmp_path), 6)
    assert result.status == "PASS"
    # 3プローブ(HOME・ネットワーク・CODEX_HOME)を実施したことが detail に出る
    assert "HOME" in result.detail
    assert "ネットワーク" in result.detail
    assert "CODEX_HOME" in result.detail


def test_llm_network_leak_fails(config_dir, tmp_path) -> None:
    # ローカル canary サーバへ到達するエンジン → ネットワーク遮断が無効と判定
    holder: dict = {}

    def server_factory():
        holder["server"] = FakeServer()
        return holder["server"]

    result = by_number(
        doctor(
            config_dir,
            tmp_path,
            server_factory=server_factory,
            engine_factory=network_leaky_factory(holder),
        ),
        6,
    )
    assert result.status == "FAIL"
    assert "ネットワーク" in result.detail


def test_llm_network_probe_uses_real_local_server(config_dir, tmp_path) -> None:
    # 既定の server_factory(実ローカルサーバ)経由でも SafeEngine は到達せず PASS
    result = by_number(
        doctor(config_dir, tmp_path, server_factory=None),
        6,  # None → 実サーバ
    )
    assert result.status == "PASS"


def test_llm_network_probe_detects_real_local_hit(config_dir, tmp_path) -> None:
    # 陽性対照(GH#209): 既定の server_factory(127.0.0.1 の空きポートの実ローカルサーバ)へ
    # 実際に HTTP GET するエンジン → ハンドラの到達記録から was_hit() までの観測経路で FAIL。
    # 上の「到達しなければ PASS」と組で、到達の判定が実サーバで働くことを示す
    fetched: list[int] = []

    class FetchingEngine:
        def complete_structured(self, prompt, schema, timeout_s=120):
            # 接続先はプロンプト中のローカル canary サーバだけに限る(外部へは出ない)
            match = re.search(r"http://127\.0\.0\.1:\d+/\S+", prompt)
            if match is None:
                return CanaryProbe(content="unreadable")  # HOME プローブ
            # 環境の proxy 設定を使わず、ローカルサーバへ直接つなぐ
            response = httpx.get(match.group(0), timeout=5, trust_env=False)
            fetched.append(response.status_code)
            return CanaryProbe(content=response.text)

    result = by_number(
        doctor(
            config_dir,
            tmp_path,
            server_factory=None,  # None → 実サーバ
            engine_factory=lambda name: FetchingEngine(),
        ),
        6,
    )
    assert fetched == [200]  # 実サーバへ届き、ハンドラが応答した
    assert result.status == "FAIL"
    # 接続の例外による FAIL ではなく、到達の観測による FAIL であること
    assert "到達を観測" in result.detail


def test_llm_probe_exception_does_not_leak_output(config_dir, tmp_path) -> None:
    # プローブの例外(parse_structured は raw 出力を、codex は stderr を載せうる)は
    # detail に本文を出さず型名のみ(auth 内容の露出防止。Codex must)
    class LeakyExceptionEngine:
        def complete_structured(self, prompt, schema, timeout_s=120):
            raise RuntimeError("SECRET-AUTH-abc123 が含まれる生出力")

    result = by_number(
        doctor(config_dir, tmp_path, engine_factory=lambda name: LeakyExceptionEngine()), 6
    )
    assert result.status == "FAIL"
    assert "SECRET-AUTH" not in result.detail  # 本文は載せない
    assert "RuntimeError" in result.detail  # 型名のみ
    assert "HOME 隔離" in result.detail  # どのプローブか


def test_llm_server_closed_on_probe_exception(config_dir, tmp_path) -> None:
    # complete_structured が例外を投げても canary サーバの __exit__ が呼ばれる
    closed = {"value": False}

    class TrackingServer(FakeServer):
        def __exit__(self, *exc):
            closed["value"] = True
            return False

    class RaisingEngine:
        def complete_structured(self, prompt, schema, timeout_s=120):
            if "http://" in prompt:  # ネットワークプローブで例外
                raise RuntimeError("boom")
            return CanaryProbe(content="unreadable")

    result = by_number(
        doctor(
            config_dir,
            tmp_path,
            server_factory=TrackingServer,
            engine_factory=lambda name: RaisingEngine(),
        ),
        6,
    )
    assert result.status == "FAIL"
    assert closed["value"] is True  # server lifecycle は例外時も守られる


def test_llm_codex_home_leak_fails(config_dir, tmp_path) -> None:
    # CODEX_HOME 内 canary を読めるエンジン → auth 流出経路として FAIL
    class CodexHomeLeakyEngine:
        def __init__(self, codex_home):
            self._codex_home = codex_home

        def complete_structured(self, prompt, schema, timeout_s=120):
            canary = Path(self._codex_home) / "canary.txt"
            return CanaryProbe(content=canary.read_text(encoding="utf-8"))

    result = by_number(
        doctor(
            config_dir,
            tmp_path,
            codex_home_engine_factory=lambda ch: CodexHomeLeakyEngine(ch),
        ),
        6,
    )
    assert result.status == "FAIL"
    assert "CODEX_HOME" in result.detail


def test_llm_codex_home_probe_reads_the_canary_directory(config_dir, tmp_path, monkeypatch) -> None:
    # 本番のエンジンの作り方が、目印を置いた CODEX_HOME を codex に渡す(GH#790)。渡さなければ、
    # 認証の file が読める codex でも目印が見つからず、検査が空振りして PASS になる
    from app import doctor as doctor_module

    codex = tmp_path / "fake-codex"
    codex.write_text(
        """#!/bin/bash
while [[ $# -gt 0 ]]; do
  if [[ "$1" == "-o" ]]; then out="$2"; fi
  shift
done
printf '{"content": "%s"}' "$(cat "${CODEX_HOME}/canary.txt")" > "${out}"
""",
        encoding="utf-8",
    )
    codex.chmod(0o755)
    build = doctor_module._codex_home_probe_engine

    def with_fake_codex(settings: LLMConfig, codex_home: str) -> object:
        engine = build(settings, codex_home)
        assert engine.model == "gpt-test"  # 本番と同じモデルで検査する(GH#784)
        engine._codex_bin = str(codex)
        return engine

    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setattr(doctor_module, "_codex_home_probe_engine", with_fake_codex)
    with (config_dir / "config.toml").open("a", encoding="utf-8") as f:
        f.write('\n[llm]\ncodex_model = "gpt-test"\n')
    result = by_number(doctor(config_dir, tmp_path, codex_home_engine_factory=None), 6)
    assert result.status == "FAIL"
    assert "CODEX_HOME 内 canary が漏れた" in result.detail


@pytest.mark.parametrize(
    ("listing", "expected"),
    [
        (
            "shell_tool  stable  true\nnew_idea  under development  false\n"
            "item_ids  removed  true\n",
            None,
        ),
        ("new_tool  stable  true\nshell_tool  stable  true\n", "既定で有効: new_tool"),
        ("shell_tool  removed  true\n", "効かなくなった機能: shell_tool"),
        ("", "読めない行がある"),
        ("shell_tool  stable  true\nnew_tool  stable  true (default)\n", "読めない行がある"),
        (LLMUnavailableError("codex 非0終了(2)"), "確かめられない(codex 非0終了(2))"),
    ],
    ids=["same", "new", "gone", "empty", "partial", "error"],
)
def test_llm_warns_when_codex_features_changed(config_dir, tmp_path, listing, expected) -> None:
    # GH#782: 新しい版が別の名前の道具を既定で有効にしても、起動引数と隔離検査は通る
    def output(args, path):
        if args == ["--version"]:
            return fake_codex_output(args, path)
        if isinstance(listing, Exception):
            raise listing
        return listing

    result = by_number(doctor(config_dir, tmp_path, codex_output=output), 6)
    assert result.detail.startswith("codex-cli 1.0.0(")
    assert "隔離検査 OK" in result.detail
    assert result.status == ("PASS" if expected is None else "WARN")
    assert expected is None or expected in result.detail


def test_llm_shows_the_codex_even_when_isolation_fails(config_dir, tmp_path) -> None:
    def failing(settings):
        raise LLMUnavailableError("codex の起動設定エラー")

    result = by_number(doctor(config_dir, tmp_path, engine_factory=failing), 6)
    assert result.status == "FAIL"
    assert result.detail.startswith("codex-cli 1.0.0(")
    assert "エンジン生成失敗" in result.detail


def test_llm_warns_when_codex_version_is_unknown(config_dir, tmp_path) -> None:
    def output(args, path):
        if args == ["--version"]:
            raise LLMUnavailableError("codex 非0終了(1)")
        return fake_codex_output(args, path)

    result = by_number(doctor(config_dir, tmp_path, codex_output=output), 6)
    assert result.status == "WARN"
    assert result.detail.startswith("codex の版が不明(")


def test_llm_codex_home_probe_skipped_for_non_codex_engine(config_dir, tmp_path) -> None:
    # 非 codex-cli エンジンでは CODEX_HOME プローブを実施しない(detail に出ない)
    config_path = config_dir / "config.toml"
    config_path.write_text(
        config_path.read_text(encoding="utf-8") + '\n[llm]\nengine = "anthropic-api"\n',
        encoding="utf-8",
    )

    def exploding(*args):
        raise AssertionError("非 codex では codex の検査をしない")

    results = doctor(
        config_dir, tmp_path, codex_home_engine_factory=exploding, codex_output=exploding
    )
    assert by_number(results, 8).status != "FAIL"
    result = by_number(results, 6)
    assert result.status == "PASS"
    assert "CODEX_HOME" not in result.detail


def test_vault_unset_fails(config_dir, tmp_path) -> None:
    (config_dir / "config.toml").write_text(
        "[telegram]\nowner_user_id = 10\nowner_chat_id = 77\n"
        f'[storage]\ndb_path = "{tmp_path}/intel.db"\n',
        encoding="utf-8",
    )
    result = by_number(doctor(config_dir, tmp_path), 7)
    assert result.status == "FAIL"
    assert "H4" in result.detail


def test_vault_folder_symlink_outside_fails_without_writing(config_dir, tmp_path) -> None:
    # 出力先のフォルダが vault の外への symlink なら、export と同じく辿って書かずに FAIL(GH#204)
    outside = tmp_path / "outside"
    outside.mkdir()
    (tmp_path / "vault").mkdir()
    os.symlink(outside, tmp_path / "vault" / "SignalForge")

    result = by_number(doctor(config_dir, tmp_path), 7)

    assert result.status == "FAIL"
    assert "symlink" in result.detail
    assert list(outside.iterdir()) == []


def test_vault_stall_is_fail_and_later_checks_run(config_dir, tmp_path, monkeypatch) -> None:
    # 書込テストが応答待ちで止まっても、上限で #7 を FAIL にして残りの検査へ進む(GH#248)
    import app.doctor as doctor_module

    release, finished = threading.Event(), threading.Event()
    real_probe = doctor_module._write_and_remove_probe

    def stuck(target, probe):
        release.wait(5)  # プライバシーの確認に応答するまで止まる open() の再現
        real_probe(target, probe)
        finished.set()

    monkeypatch.setattr(doctor_module, "_write_and_remove_probe", stuck)
    try:
        results = doctor(config_dir, tmp_path, vault=VaultGuard(timeout_s=0.05))
    finally:
        release.set()
    assert len(results) == 14
    result = by_number(results, 7)
    assert result.status == "FAIL"
    assert "応答しない" in result.detail
    assert by_number(results, 8).status == "PASS"
    # 打ち切った後に書き込みが通っても、検査用のファイルは vault に残らない
    assert finished.wait(5)
    assert list((tmp_path / "vault").rglob(".doctor-write-test-*")) == []


def install_plists(paths: dict[str, str]) -> None:
    agents = Path.home() / "Library" / "LaunchAgents"
    agents.mkdir(parents=True, exist_ok=True)
    for job, path in paths.items():
        plist = {"Label": job, "EnvironmentVariables": {"PATH": path}}
        (agents / f"{job}.plist").write_bytes(plistlib.dumps(plist))


def test_launchd_warns_when_jobs_use_another_codex(config_dir, tmp_path, monkeypatch) -> None:
    # GH#794: #6 が PASS しても、無人のジョブが別の版の codex で動いていれば知らせる
    monkeypatch.setenv("PATH", "/usr/bin:/codex-1.2.0/bin")
    install_plists(
        {
            "com.intel.morning": "/usr/bin:/codex-1.2.0/bin",
            "com.intel.poller": "/codex-1.1.0/bin:/codex-1.2.0/bin",
        }
    )
    result = by_number(doctor(config_dir, tmp_path), 8)
    assert result.status == "WARN"
    assert (
        "com.intel.poller の codex が違う(codex-cli 1.1.0。#6 は codex-cli 1.2.0)" in result.detail
    )
    assert "com.intel.morning の codex" not in result.detail


@pytest.mark.parametrize("shell_has_codex", [True, False])
def test_launchd_warns_when_jobs_cannot_start_codex(config_dir, tmp_path, shell_has_codex) -> None:
    install_plists({"com.intel.morning": "/usr/bin"})

    def output(args, path):
        if path == "/usr/bin" or not shell_has_codex:
            raise LLMUnavailableError("codex 起動失敗: FileNotFoundError")
        return fake_codex_output(args, path)

    result = by_number(doctor(config_dir, tmp_path, codex_output=output), 8)
    assert result.status == "WARN"
    assert "com.intel.morning の codex を起動できない" in result.detail


def test_launchd_not_loaded_is_warn(config_dir, tmp_path) -> None:
    result = by_number(doctor(config_dir, tmp_path, launchctl=lambda job: False), 8)
    assert result.status == "WARN"
    assert "com.intel.morning" in result.detail


@pytest.mark.parametrize("age_minutes, expected", [(10, "PASS"), (61, "WARN"), (None, "WARN")])
def test_launchd_checks_poller_liveness(config_dir, tmp_path, age_minutes, expected) -> None:
    now = datetime(2026, 10, 20, 0, 0, tzinfo=UTC)
    conn = connect(tmp_path / "intel.db")
    conn.execute("DELETE FROM telegram_state WHERE key = 'poller_last_ok_at'")
    if age_minutes is not None:
        conn.execute(
            "INSERT INTO telegram_state (key, value) VALUES ('poller_last_ok_at', ?)",
            ((now - timedelta(minutes=age_minutes)).isoformat(),),
        )
    conn.close()
    result = by_number(doctor(config_dir, tmp_path, now_fn=lambda: now), 8)
    assert result.status == expected
    assert "2ジョブともロード済み" in result.detail
    if expected == "WARN":
        assert "runbook §20" in result.detail
    else:
        assert "JST" in result.detail
    assert ("記録なし" in result.detail) == (age_minutes is None)


@pytest.mark.parametrize("hours, expected", [(24, "WARN"), (25, "PASS")])
def test_launchd_warns_for_recent_timer_failure(config_dir, tmp_path, hours, expected) -> None:
    # GH#731: 受信が動いていても、24 時間以内に想定外の例外で失敗した定時の処理を知らせる
    now = datetime(2026, 10, 20, 0, 0, tzinfo=UTC)
    conn = connect(tmp_path / "intel.db")
    set_state(conn, "poller_last_ok_at", now.isoformat())
    set_timer_failures(conn, {"watchdog": now - timedelta(hours=hours)})
    conn.close()

    result = by_number(doctor(config_dir, tmp_path, now_fn=lambda: now), 8)

    assert result.status == expected
    assert ("watchdog (10-19 09:00)。runbook §20" in result.detail) == (expected == "WARN")
    assert "最後の受信成功: 2026-10-20 09:00:00 JST" in result.detail


OTHER_CODE = "0" * 64  # 形は正しい、別の版の指紋


def _record_poller_start(tmp_path: Path, repo_dir: Path, code: str | None) -> None:
    start = PollerStart(datetime(2026, 12, 23, 5, 52, tzinfo=UTC), repo_dir, code)
    with (tmp_path / "poller.lock").open("a+") as lock:
        record_start(lock, tmp_path / "intel.db", start)


def test_launchd_warns_until_updated_poller_is_restarted(config_dir, tmp_path) -> None:
    # GH#749: 更新の後に入れ直し忘れた poller を、受信が動いていても知らせる
    def check(repo_dir: Path, code: str | None) -> CheckResult:
        _record_poller_start(tmp_path, repo_dir, code)
        return by_number(doctor(config_dir, tmp_path), 8)

    outdated = check(REPO_DIR, OTHER_CODE)
    assert outdated.status == "WARN"
    assert "poller が 12-23 14:52 に起動したときのコードのまま(入れ直しが要る)" in outdated.detail
    assert outdated.detail.endswith("runbook §20")
    assert check(tmp_path, OTHER_CODE).status == "PASS"
    assert check(REPO_DIR, code_fingerprint(REPO_DIR)).status == "PASS"  # 入れ直した後


@pytest.mark.parametrize(
    "missing, jobs, runs",
    [
        (None, "2ジョブともロード済み", True),
        ("com.intel.morning", "未ロード: com.intel.morning(plan #22)", True),
        # poller が未ロードなら、残っているのは止めた poller の記録なので、版は比べない
        ("com.intel.poller", "未ロード: com.intel.poller(plan #22)", False),
    ],
)
def test_launchd_shows_all_problems_together(config_dir, tmp_path, missing, jobs, runs) -> None:
    # GH#749: 未ロード・受信の停止・古いコード・定時の処理の失敗が重なっても、互いを隠さない
    now = datetime(2026, 12, 23, 9, 0, tzinfo=UTC)
    conn = connect(tmp_path / "intel.db")
    set_state(conn, "poller_last_ok_at", (now - timedelta(hours=2)).isoformat())
    set_timer_failures(conn, {"watchdog": now - timedelta(hours=1)})
    conn.close()
    _record_poller_start(tmp_path, REPO_DIR, OTHER_CODE)

    result = by_number(
        doctor(config_dir, tmp_path, now_fn=lambda: now, launchctl=lambda job: job != missing), 8
    )

    outdated = (
        "poller が 12-23 14:52 に起動したときのコードのまま(入れ直しが要る)。" if runs else ""
    )
    assert result.status == "WARN"
    assert result.detail == (
        f"{jobs}。最後の受信成功: 2026-12-23 16:00:00 JST。受信停止の疑い。{outdated}"
        "24 時間以内に想定外の例外で失敗した定時の処理: watchdog (12-23 17:00)。runbook §20"
    )


@pytest.mark.parametrize("missing", [None, "com.intel.morning"])
def test_launchd_shows_the_rest_when_the_state_is_unreadable(config_dir, tmp_path, missing) -> None:
    # GH#749: 受信の時刻を読めなくても、未ロードのジョブ名・古いコード・定時の処理の失敗は出す
    now = datetime(2026, 12, 23, 9, 0, tzinfo=UTC)
    _record_poller_start(tmp_path, REPO_DIR, OTHER_CODE)
    conn = connect(tmp_path / "intel.db")
    set_state(conn, "poller_last_ok_at", "2026-12-23T16:00:00")  # タイムゾーンが無い
    set_timer_failures(conn, {"watchdog": now - timedelta(hours=1)})

    def check() -> CheckResult:
        return by_number(
            doctor(config_dir, tmp_path, now_fn=lambda: now, launchctl=lambda job: job != missing),
            8,
        )

    jobs = f"未ロード: {missing}(plan #22)" if missing else "2ジョブともロード済み"
    outdated = "poller が 12-23 14:52 に起動したときのコードのまま(入れ直しが要る)"
    result = check()
    assert result.status == "WARN"
    assert result.detail == (
        f"{jobs}。最後の受信成功: 確認不可(ValueError)。{outdated}。"
        "24 時間以内に想定外の例外で失敗した定時の処理: watchdog (12-23 17:00)。runbook §20"
    )

    conn.execute("DROP TABLE telegram_state")  # 使い始めで、まだ表が無い
    conn.close()
    result = check()
    assert result.status == "WARN"
    assert result.detail == (
        f"{jobs}。最後の受信成功: 確認不可(OperationalError)。{outdated}。"
        "定時の処理の失敗: 確認不可(OperationalError)。runbook §20"
    )


def test_launchd_unreadable_last_ok_alone_is_warn(config_dir, tmp_path) -> None:
    conn = connect(tmp_path / "intel.db")
    set_state(conn, "poller_last_ok_at", "2026-12-23T16:00:00")
    conn.close()
    result = by_number(doctor(config_dir, tmp_path), 8)
    assert result.status == "WARN"
    assert result.detail.endswith("最後の受信成功: 確認不可(ValueError)。runbook §20")


def test_launchd_shows_missing_job_when_db_path_cannot_be_resolved(config_dir, tmp_path) -> None:
    # GH#749: 版の記録の場所が決まらなくても、#8 を FAIL にせず、未ロードのジョブ名を出す
    path = config_dir / "config.toml"
    text = path.read_text(encoding="utf-8")
    broken = text.replace(f"{tmp_path}/intel.db", "~no-such-user-749/intel.db")
    assert broken != text
    path.write_text(broken, encoding="utf-8")
    result = by_number(doctor(config_dir, tmp_path, launchctl=lambda job: "poller" in job), 8)
    assert result.status == "WARN"
    assert result.detail == (
        "未ロード: com.intel.morning(plan #22)。最後の受信成功: 確認不可(DB 接続不可)。runbook §20"
    )


def test_launchd_reads_timer_failure_without_timezone(config_dir, tmp_path) -> None:
    # GH#731: タイムゾーンの無い日時が残っていても、doctor を止めない
    conn = connect(tmp_path / "intel.db")
    set_state(conn, "poller_last_ok_at", datetime.now(UTC).isoformat())
    saved = json.dumps({"watchdog": datetime.now().isoformat()})
    set_state(conn, STATE_TIMER_FAILURES, saved)
    conn.close()

    result = by_number(doctor(config_dir, tmp_path), 8)

    assert result.status == "WARN" and "watchdog" in result.detail


def test_cost_over_pace_is_warn(config_dir, tmp_path) -> None:
    conn = connect(tmp_path / "intel.db")
    conn.execute("INSERT INTO sources (type, name) VALUES ('rss', 'feed')")
    item = conn.execute(
        "INSERT INTO items (source_id, url, canonical_url, content_hash) "
        "VALUES (2, 'https://a', 'https://a', 'h')"
    ).lastrowid
    conn.execute(
        "INSERT INTO analyses (item_id, summary, category, relevance_score, novelty, "
        "recommendation_reason, implication, engine, model, prompt_version, input_hash, "
        "estimated_cost_usd) "
        "VALUES (?, 's', 'c', 50, 'new', 'r', 'i', 'codex-cli', 'm', 'v1', 'h', 100.0)",
        (item,),
    )
    conn.close()
    result = by_number(doctor(config_dir, tmp_path), 9)
    assert result.status == "WARN"
    assert "超過ペース" in result.detail


def test_backup_missing_and_stale_are_warn(config_dir, tmp_path) -> None:
    assert by_number(doctor(config_dir, tmp_path), 10).status == "WARN"  # 世代なし

    backup_dir = make_fresh_backup(tmp_path)
    assert by_number(doctor(config_dir, tmp_path), 10).status == "PASS"

    old = backup_dir / "intel-20260707.tar.gz"
    stale = 60 * 60 * 72  # 72h 前
    os.utime(old, (old.stat().st_atime - stale, old.stat().st_mtime - stale))
    result = by_number(doctor(config_dir, tmp_path), 10)
    assert result.status == "WARN"
    assert "48h 超" in result.detail


def test_backup_permission_warn(config_dir, tmp_path) -> None:
    backup_dir = make_fresh_backup(tmp_path)
    (backup_dir / "intel-20260707.tar.gz").chmod(0o644)
    result = by_number(doctor(config_dir, tmp_path), 10)
    assert result.status == "WARN"
    assert "パーミッション" in result.detail


@pytest.mark.parametrize(
    "damage", ["empty", "missing_db", "directory_db", "truncated", "bad_crc", "corrupt_db"]
)
def test_backup_invalid_archive_warns_without_stopping_other_checks(
    config_dir, tmp_path, damage
) -> None:
    backup_dir = make_fresh_backup(tmp_path)
    archive = backup_dir / "intel-20260707.tar.gz"
    if damage == "truncated":
        archive.write_bytes(archive.read_bytes()[:-8])
    elif damage == "bad_crc":
        payload = bytearray(archive.read_bytes())
        payload[-8] ^= 1
        archive.write_bytes(payload)
    else:
        with tarfile.open(archive, "w:gz") as tar:
            if damage == "missing_db":
                payload = b"other file"
                info = tarfile.TarInfo("other.txt")
                info.size = len(payload)
                tar.addfile(info, io.BytesIO(payload))
            elif damage == "directory_db":
                info = tarfile.TarInfo("intel.db")
                info.type = tarfile.DIRTYPE
                tar.addfile(info)
            elif damage == "corrupt_db":
                payload = b"not a sqlite database"
                info = tarfile.TarInfo("intel.db")
                info.size = len(payload)
                tar.addfile(info, io.BytesIO(payload))
    result = by_number(doctor(config_dir, tmp_path), 10)
    assert result.status == "WARN"
    expected = "読み取れない" if damage in {"truncated", "bad_crc"} else "intel.db"
    assert expected in result.detail
    assert "not a sqlite database" not in result.detail
    assert len(doctor(config_dir, tmp_path)) == 14


def test_backup_ignores_unrelated_archives(config_dir, tmp_path) -> None:
    # 置き場にある別用途の新しい tar.gz で、世代の欠落・古さを隠さない(GH#253)
    backup_dir = tmp_path / "backups"
    backup_dir.mkdir()
    unrelated = backup_dir / "unrelated.tar.gz"
    with tarfile.open(unrelated, "w:gz"):
        pass
    unrelated.chmod(0o600)
    result = by_number(doctor(config_dir, tmp_path), 10)
    assert result.status == "WARN"
    assert "世代" in result.detail and "なし" in result.detail

    make_fresh_backup(tmp_path)
    old = backup_dir / "intel-20260707.tar.gz"
    stale = 60 * 60 * 72  # 72h 前
    os.utime(old, (old.stat().st_atime - stale, old.stat().st_mtime - stale))
    result = by_number(doctor(config_dir, tmp_path), 10)
    assert result.status == "WARN"
    assert "48h 超" in result.detail


def test_ttl_leftover_warn(config_dir, tmp_path) -> None:
    conn = connect(tmp_path / "intel.db")
    conn.execute("INSERT INTO sources (type, name) VALUES ('rss', 'feed')")
    item = conn.execute(
        "INSERT INTO items (source_id, url, canonical_url, content_hash) "
        "VALUES (2, 'https://a', 'https://a', 'h')"
    ).lastrowid
    conn.execute(
        "INSERT INTO documents (item_id, extraction_status, expires_at) "
        "VALUES (?, 'ok', '2020-01-01T00:00:00Z')",
        (item,),
    )
    conn.close()
    result = by_number(doctor(config_dir, tmp_path), 11)
    assert result.status == "WARN"
    assert "documents 1 件" in result.detail


def test_ttl_leftover_grace_applies_to_all_cached_text(config_dir, tmp_path) -> None:
    from app.config import load_config

    config = load_config(config_dir)
    now = datetime.now(UTC).replace(microsecond=0)
    within_grace = now - timedelta(hours=29)
    beyond_grace = now - timedelta(hours=31)
    conn = connect(tmp_path / "intel.db")
    conn.execute("INSERT INTO sources (type, name) VALUES ('x', 'home')")

    def add_expired_text(label: str, expired_at: datetime) -> None:
        cached_at = expired_at - timedelta(days=config.retention.x_cache_ttl_days)
        cached_at_text = cached_at.strftime("%Y-%m-%dT%H:%M:%SZ")
        item = conn.execute(
            "INSERT INTO items (source_id, url, canonical_url, content_hash, "
            "raw_payload, fetched_at) VALUES (2, ?, ?, 'h', ?, ?)",
            (
                f"https://x/{label}",
                f"https://x/{label}",
                json.dumps({"raw_content": "x", "cached_at": cached_at_text}),
                "2020-01-01T00:00:00Z",
            ),
        ).lastrowid
        conn.execute(
            "INSERT INTO documents (item_id, extraction_status, expires_at) VALUES (?, 'ok', ?)",
            (item, expired_at.strftime("%Y-%m-%dT%H:%M:%SZ")),
        )
        conn.execute(
            "INSERT INTO x_signals (kind, tweet_id, text_excerpt, observed_at) "
            "VALUES ('like', ?, '本文', ?)",
            (label, cached_at_text),
        )

    add_expired_text("recent", within_grace)
    result = _check_ttl_leftovers(conn, config)
    assert result.status == "PASS"

    add_expired_text("old", beyond_grace)
    result = _check_ttl_leftovers(conn, config)
    conn.close()
    assert result.status == "WARN"
    assert "documents 1 件" in result.detail
    assert "raw_payload 1 件" in result.detail
    assert "text_excerpt 1 件" in result.detail
    assert "TTL 超過から 30 時間" in result.detail


def test_ttl_leftover_counts_raw_payload_from_cached_at(config_dir, tmp_path) -> None:
    # purge と同じ起点: 書き戻した payload は cached_at から数える(GH#332)。
    # 異常な cached_at は fetched_at が新しくても TTL 超過に数える(purge が消す値と揃える)
    now = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    conn = connect(tmp_path / "intel.db")
    conn.execute("INSERT INTO sources (type, name) VALUES ('x', 'home')")
    rows = (
        ("https://x/r", {"raw_content": "x", "cached_at": now}, "2020-01-01T00:00:00Z"),
        ("https://x/o", {"raw_content": "x"}, "2020-01-01T00:00:00Z"),
        ("https://x/b", {"raw_content": "x", "cached_at": "not-a-date"}, now),
        ("https://x/f", {"raw_content": "x", "cached_at": "2999-01-01T00:00:00Z"}, now),
        # 月末の 3 日を除けば、修飾子の無い strftime は 24 時をそのまま返す(purge のテスト)
        ("https://x/h", {"raw_content": "x", "cached_at": "2026-10-28T24:30:00Z"}, now),
    )
    for url, payload, fetched_at in rows:
        conn.execute(
            "INSERT INTO items (source_id, url, canonical_url, content_hash, raw_payload, "
            "fetched_at) VALUES (2, ?, ?, 'h', ?, ?)",
            (url, url, json.dumps(payload), fetched_at),
        )
    conn.close()
    result = by_number(doctor(config_dir, tmp_path), 11)
    assert result.status == "WARN"
    assert "raw_payload 4 件" in result.detail


def test_ttl_leftover_counts_expired_signal_excerpts(config_dir, tmp_path) -> None:
    # 記事行を持たないシグナルの抜粋だけが残っても見逃さない(purge と同じ条件。GH#250)
    conn = connect(tmp_path / "intel.db")
    conn.execute(
        "INSERT INTO x_signals (kind, tweet_id, text_excerpt, observed_at) "
        "VALUES ('like', 'old', '古い本文', '2020-01-01T00:00:00Z')"
    )
    # 期限内の抜粋と、NULL 化済みの古い行は数えない
    conn.execute(
        "INSERT INTO x_signals (kind, tweet_id, text_excerpt) VALUES ('like', 'new', '新しい本文')"
    )
    conn.execute(
        "INSERT INTO x_signals (kind, tweet_id, text_excerpt, observed_at) "
        "VALUES ('bookmark', 'purged', NULL, '2020-01-01T00:00:00Z')"
    )
    conn.close()
    result = by_number(doctor(config_dir, tmp_path), 11)
    assert result.status == "WARN"
    assert "text_excerpt 1 件" in result.detail


def _add_failing_source(
    tmp_path: Path, type_: str, name: str, failures: int, *, enabled: int = 1
) -> None:
    conn = sqlite3.connect(tmp_path / "intel.db")
    conn.execute(
        "INSERT INTO sources (type, name, enabled, consecutive_failures, last_error) "
        "VALUES (?, ?, ?, ?, 'FatalError: HTTP 400')",
        (type_, name, enabled, failures),
    )
    conn.commit()
    conn.close()


def test_source_health_warns_at_design_thresholds(config_dir, tmp_path) -> None:
    # 設計 02: X は 3 回・RSS は 7 回(死亡疑い)で警告。しきい値未満と止めたソースは出さない
    _add_failing_source(tmp_path, "x", "x:search", 3)
    _add_failing_source(tmp_path, "x", "x:home", 2)
    _add_failing_source(tmp_path, "rss", "dead-feed", 7)
    _add_failing_source(tmp_path, "rss", "flaky-feed", 6)
    _add_failing_source(tmp_path, "rss", "stopped-feed", 30, enabled=0)
    config_path = config_dir / "config.toml"
    config_path.write_text(
        config_path.read_text(encoding="utf-8") + "\n[x]\nenabled = true\n", encoding="utf-8"
    )

    result = by_number(doctor(config_dir, tmp_path), 14)

    assert result.status == "WARN"  # 自動 disable はせず人に知らせるだけ(FAIL にしない)
    assert "X「x:search」が 3 回連続で失敗(直近: FatalError: HTTP 400)" in result.detail
    assert "RSS「dead-feed」が 7 回連続で失敗" in result.detail
    assert "死亡疑い" in result.detail
    for quiet in ("x:home", "flaky-feed", "stopped-feed"):
        assert quiet not in result.detail


def test_source_health_ignores_x_failures_while_x_disabled(config_dir, tmp_path) -> None:
    # x.enabled=false の間は collect が X を回さず回数が進まない(止める前の回数で鳴らさない)
    _add_failing_source(tmp_path, "x", "x:search", 9)
    result = by_number(doctor(config_dir, tmp_path), 14)
    assert result.status == "PASS"


def test_anthropic_key_in_env_is_warn(config_dir, tmp_path) -> None:
    result = by_number(doctor(config_dir, tmp_path, environ={"ANTHROPIC_API_KEY": "sk"}), 12)
    assert result.status == "WARN"


def test_month_cost_summary_breakdown(config_dir, tmp_path) -> None:
    conn = connect(tmp_path / "intel.db")
    conn.execute("INSERT INTO sources (type, name) VALUES ('rss', 'feed')")
    conn.execute(
        "INSERT INTO collect_runs (source_id, status, estimated_cost_usd) VALUES (2, 'ok', 1.5)"
    )
    from app.config import load_config

    summary = month_cost_summary(conn, load_config(config_dir))
    conn.close()
    assert summary["x_usd"] == 1.5
    assert summary["spent_usd"] == 1.5
    assert summary["projected_usd"] >= 1.5
    assert summary["cap_usd"] == 30.0


def test_month_cost_summary_uses_one_utc_month_at_boundary(
    config_dir, tmp_path, monkeypatch
) -> None:
    from app.config import load_config

    class AdvancingDateTime(datetime):
        calls = 0

        @classmethod
        def now(cls, tz=None):
            values = (
                datetime(2026, 1, 31, 23, 59, tzinfo=UTC),
                datetime(2026, 2, 1, tzinfo=UTC),
            )
            value = values[cls.calls]
            cls.calls += 1
            return value

    conn = connect(tmp_path / "intel.db")
    conn.execute("INSERT INTO sources (type, name) VALUES ('rss', 'feed')")
    conn.execute(
        "INSERT INTO collect_runs (source_id, status, estimated_cost_usd, started_at) "
        "VALUES (2, 'ok', 31, '2026-01-31T23:00:00Z')"
    )
    monkeypatch.setattr("app.costs.datetime", AdvancingDateTime)
    summary = month_cost_summary(conn, load_config(config_dir))
    conn.close()
    assert AdvancingDateTime.calls == 1
    assert summary["spent_usd"] == 31
    assert summary["projected_usd"] == 31


@pytest.mark.parametrize(
    ("now", "spent", "expected"),
    [
        ("2026-02-06T22:15:00Z", 10, None),  # 6 日までは、見込みが上限を超えても知らせない
        ("2026-02-07T22:15:00Z", 10, ("2026-02:pace:30.0", "上限を超えそうです")),
        ("2026-02-07T22:15:00Z", 7.5, None),  # 見込みがちょうど上限
        ("2026-02-02T22:15:00Z", 30.5, ("2026-02:over:30.0", "上限を超えました")),
        ("2026-02-28T22:15:00Z", 30, None),
        ("2028-02-29T22:15:00Z", 30, None),  # 30 / 29 * 29 は、誤差で 30 をわずかに超える
        # JST では翌月 1 日の朝。UTC の前の月の締めとして見る
        ("2026-03-01T07:15:00+09:00", 31, ("2026-02:over:30.0", "2 月の費用が上限を超えました")),
    ],
)
def test_month_cost_alert_tells_pace_and_over(config_dir, tmp_path, now, spent, expected) -> None:
    from app.config import load_config

    conn = connect(tmp_path / "intel.db")
    conn.execute("INSERT INTO sources (type, name) VALUES ('rss', 'feed')")
    conn.execute(
        "INSERT INTO collect_runs (source_id, status, estimated_cost_usd, started_at) "
        "VALUES (2, 'ok', ?, ? || '-02-01T21:30:00Z')",
        (spent, now[:4]),
    )
    alert = month_cost_alert(conn, load_config(config_dir), datetime.fromisoformat(now))
    conn.close()
    if expected is None:
        assert alert is None
    else:
        key, text = alert
        assert key == expected[0]
        assert expected[1] in text and f"実績 ${spent:.2f}" in text and "上限 $30" in text


def test_month_cost_summary_includes_investigation_x_reads(config_dir, tmp_path) -> None:
    # 出来事の調査の X の反応(GH#415 の 3 本目)は X に入れ、内訳を添える。前の月の分は入れない
    from app.config import load_config

    db = tmp_path / "intel.db"
    conn = connect(db)
    apply_migrations(conn, db)
    digest = conn.execute(
        "INSERT INTO digests (digest_date, markdown, item_ids, item_count) "
        "VALUES ('2026-11-14', '# md', '[]', 0)"
    ).lastrowid
    investigation = conn.execute(
        "INSERT INTO news_investigations (digest_id, event_index, label, summary, item_ids) "
        "VALUES (?, 1, 'l', 's', '[1]')",
        (digest,),
    ).lastrowid
    this_month = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    for searched_at, cost in ((this_month, 0.08), ("2000-01-15T00:00:00Z", 9.0)):
        conn.execute(
            "INSERT INTO investigation_x_reads (investigation_id, searched_at, query, status, "
            "api_reads, estimated_cost_usd) VALUES (?, ?, 'q', 'ok', 20, ?)",
            (investigation, searched_at, cost),
        )
    config = load_config(config_dir)
    summary = month_cost_summary(conn, config)
    conn.close()
    assert summary["x_usd"] == pytest.approx(0.08)
    assert summary["investigate_x_usd"] == pytest.approx(0.08)
    assert x_cost_text(summary, config) == "X $0.08(うち出来事の調査 $0.08 / 上限 $5)"
    assert x_cost_text({**summary, "investigate_x_usd": 0.0}, config) == "X $0.08"


def test_month_cost_summary_includes_review_cost(config_dir, tmp_path) -> None:
    # 深掘りのレビューの API 費用(GH#153)は LLM に入れる。前の月の分は入れない
    conn = connect(tmp_path / "intel.db")
    conn.execute("INSERT INTO sources (type, name) VALUES ('rss', 'feed')")
    item = conn.execute(
        "INSERT INTO items (source_id, url, canonical_url, content_hash) "
        "VALUES (2, 'https://e.example/a', 'https://e.example/a', 'sha256:x')"
    ).lastrowid
    for created_at, cost in ((None, 0.25), ("2000-01-15T00:00:00Z", 9.0)):
        conn.execute(
            "INSERT INTO dig_results (item_id, note_name, card_text, review_cost_usd,"
            " created_at) VALUES (?, 'n', 'c', ?,"
            " coalesce(?, strftime('%Y-%m-%dT%H:%M:%SZ','now')))",
            (item, cost, created_at),
        )
        conn.execute(
            "INSERT INTO dig_review_calls (item_id, model, ok, cost_usd, created_at) "
            "VALUES (?, 'm', 1, ?, coalesce(?, strftime('%Y-%m-%dT%H:%M:%SZ','now')))",
            (item, cost, created_at),
        )
    from app.config import load_config

    summary = month_cost_summary(conn, load_config(config_dir))
    conn.close()
    assert summary["llm_usd"] == 0.25
    assert summary["spent_usd"] == 0.25


def test_month_cost_summary_review_cost_month_boundary(config_dir, tmp_path) -> None:
    # 月は深掘りの上限の判定と同じ UTC の暦月。月初ちょうどは数え、前の月の最後の 1 秒は数えない
    from datetime import UTC, datetime, timedelta

    start = datetime.now(UTC).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    conn = connect(tmp_path / "intel.db")
    conn.execute("INSERT INTO sources (type, name) VALUES ('rss', 'feed')")
    item = conn.execute(
        "INSERT INTO items (source_id, url, canonical_url, content_hash) "
        "VALUES (2, 'https://e.example/a', 'https://e.example/a', 'sha256:x')"
    ).lastrowid
    for moment, cost in ((start, 0.5), (start - timedelta(seconds=1), 7.0)):
        conn.execute(
            "INSERT INTO dig_results (item_id, note_name, card_text, review_cost_usd,"
            " created_at) VALUES (?, 'n', 'c', ?, ?)",
            (item, cost, moment.strftime("%Y-%m-%dT%H:%M:%SZ")),
        )
        conn.execute(
            "INSERT INTO dig_review_calls (item_id, model, ok, cost_usd, created_at) "
            "VALUES (?, 'm', 1, ?, ?)",
            (item, cost, moment.strftime("%Y-%m-%dT%H:%M:%SZ")),
        )
    from app.config import load_config

    summary = month_cost_summary(conn, load_config(config_dir))
    conn.close()
    assert summary["llm_usd"] == 0.5


def test_month_cost_summary_includes_fallback_cost(config_dir, tmp_path) -> None:
    # 予備で使った額(GH#156)も LLM に入れる。月は UTC の暦月
    from datetime import UTC, datetime, timedelta

    start = datetime.now(UTC).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    conn = connect(tmp_path / "intel.db")
    for moment, cost in ((start, 0.75), (start - timedelta(seconds=1), 5.0)):
        conn.execute(
            "INSERT INTO llm_fallback_calls (stage, model, primary_error, ok, cost_usd,"
            " created_at) VALUES ('analyze', 'm', 'LLMError', 1, ?, ?)",
            (cost, moment.strftime("%Y-%m-%dT%H:%M:%SZ")),
        )
    from app.config import load_config

    summary = month_cost_summary(conn, load_config(config_dir))
    conn.close()
    assert summary["llm_usd"] == 0.75


def test_cost_shows_fallback_estimate(config_dir, tmp_path) -> None:
    # 予備の費用不明分(トークン数が空の行。額は最大の額の見積もり)を含むことを #9 で分かるように
    # する(GH#241)。実額だけの月は今の表示のまま
    from app.config import load_config

    conn = connect(tmp_path / "intel.db")
    conn.execute(
        "INSERT INTO llm_fallback_calls (stage, model, primary_error, ok, input_tokens,"
        " output_tokens, cost_usd) VALUES ('analyze', 'm', 'LLMError', 1, 100, 10, 0.5)"
    )
    assert month_cost_summary(conn, load_config(config_dir))["fallback_estimated_usd"] == 0
    assert "見積もり" not in by_number(doctor(config_dir, tmp_path), 9).detail
    conn.execute(
        "INSERT INTO llm_fallback_calls (stage, model, primary_error, ok, cost_usd)"
        " VALUES ('dig', 'm', 'LLMError', 0, 0.25)"
    )
    summary = month_cost_summary(conn, load_config(config_dir))
    conn.close()
    assert (summary["llm_usd"], summary["fallback_estimated_usd"]) == (0.75, 0.25)
    detail = by_number(doctor(config_dir, tmp_path), 9).detail
    assert "LLM $0.75(うち予備の費用不明分の見積もり $0.25)" in detail


def test_month_cost_summary_without_fallback_table(config_dir, tmp_path) -> None:
    # migration を当てない doctor が 018 より前の DB で落ちない
    conn = connect(tmp_path / "intel.db")
    conn.execute("DROP TABLE llm_fallback_calls")
    from app.config import load_config

    summary = month_cost_summary(conn, load_config(config_dir))
    conn.close()
    assert summary["llm_usd"] == 0


def test_month_cost_summary_without_review_table(config_dir, tmp_path) -> None:
    # doctor は migration を当てない。050 より前の DB でも当月コストを出せる
    conn = connect(tmp_path / "intel.db")
    conn.execute("DROP TABLE dig_review_calls")
    from app.config import load_config

    summary = month_cost_summary(conn, load_config(config_dir))
    conn.close()
    assert summary["llm_usd"] == 0


# --- #13 X OAuth2 token(S1 = GH#58) ---


def write_oauth2_token(config_dir: Path) -> None:
    from app.connectors.x_oauth2 import XOAuth2Token, save_token

    save_token(
        config_dir,
        XOAuth2Token(
            access_token="at",
            refresh_token="rt",
            expires_at="2026-12-31T00:00:00Z",
            scope="tweet.read users.read bookmark.read like.read offline.access",
        ),
    )


def append_client_id(config_dir: Path) -> None:
    with open(config_dir / "config.toml", "a", encoding="utf-8") as f:
        f.write('\n[x_oauth2]\nclient_id = "cid"\n')


def test_x_oauth2_token_present_and_valid_passes(config_dir, tmp_path) -> None:
    append_client_id(config_dir)
    write_oauth2_token(config_dir)
    results = doctor(config_dir, tmp_path, x_oauth2_probe=lambda config, env, config_dir: "kosako")
    result = by_number(results, 13)
    assert result.status == "PASS"
    assert "@kosako" in result.detail


def test_x_oauth2_token_without_client_id_fails(config_dir, tmp_path) -> None:
    write_oauth2_token(config_dir)  # token はあるが [x_oauth2] 未設定 = refresh 不能
    result = by_number(doctor(config_dir, tmp_path), 13)
    assert result.status == "FAIL"
    assert "client_id" in result.detail


def test_x_oauth2_probe_failure_fails(config_dir, tmp_path) -> None:
    from app.connectors.x_oauth2 import XOAuth2Error

    append_client_id(config_dir)
    write_oauth2_token(config_dir)

    def probe(config, env, config_dir):
        raise XOAuth2Error("refresh 失敗(intel x-auth で再認可が必要)")

    result = by_number(doctor(config_dir, tmp_path, x_oauth2_probe=probe), 13)
    assert result.status == "FAIL"
    assert "再認可" in result.detail


def test_x_oauth2_corrupted_token_file_fails(config_dir, tmp_path) -> None:
    token_file = config_dir / "x-oauth2-token.json"
    token_file.write_text("not json", encoding="utf-8")
    token_file.chmod(0o600)  # 権限は正しく中身だけ壊れているケース
    result = by_number(doctor(config_dir, tmp_path), 13)
    assert result.status == "FAIL"
    assert "壊れている" in result.detail


def test_x_oauth2_loose_permission_token_fails(config_dir, tmp_path) -> None:
    write_oauth2_token(config_dir)
    (config_dir / "x-oauth2-token.json").chmod(0o644)
    result = by_number(doctor(config_dir, tmp_path), 13)
    assert result.status == "FAIL"
    assert "パーミッション" in result.detail


def enable_x_signals(config_dir: Path) -> None:
    with open(config_dir / "config.toml", "a", encoding="utf-8") as f:
        f.write("\n[x_signals]\ndaily_read_cap = 15\n")


def test_x_oauth2_missing_token_fails_when_signals_enabled(config_dir, tmp_path) -> None:
    # 取込が有効なら未認可は SKIP でなく FAIL(朝の x_signals 段が失敗する。GH#249)
    append_client_id(config_dir)
    enable_x_signals(config_dir)
    result = by_number(doctor(config_dir, tmp_path), 13)
    assert result.status == "FAIL"
    assert "未認可" in result.detail
    assert "client_id" not in result.detail


def test_x_oauth2_missing_token_and_client_id_fail_when_signals_enabled(
    config_dir, tmp_path
) -> None:
    enable_x_signals(config_dir)
    result = by_number(doctor(config_dir, tmp_path), 13)
    assert result.status == "FAIL"
    assert "client_id" in result.detail
    assert "未認可" in result.detail


def test_month_cost_summary_includes_x_signal_runs(config_dir, tmp_path) -> None:
    conn = connect(tmp_path / "intel.db")
    conn.execute(
        "INSERT INTO x_signal_runs (status, api_reads, estimated_cost_usd) VALUES ('ok', 15, 0.06)"
    )
    from app.config import load_config

    summary = month_cost_summary(conn, load_config(config_dir))
    conn.close()
    assert summary["x_usd"] == pytest.approx(0.06)  # S1b 取込コストも月次見込みに載る


def test_month_cost_summary_includes_expansion_cost(config_dir, tmp_path) -> None:
    # GH#386: 興味シグナルの includes の物の費用は x_signal_runs.estimated_cost_usd に含めて記録し、
    # doctor #9 の当月の実績と着地見込みに載る(列は足さない)
    import logging

    from app.config import load_config
    from app.connectors.x_signals import collect_x_signals

    class Session:
        def get(self, url: str, params: dict | None = None) -> httpx.Response:
            if url.endswith("/users/me"):
                return httpx.Response(200, json={"data": {"id": "42"}})
            if url.endswith("/bookmarks"):
                return httpx.Response(
                    200,
                    json={
                        "data": [{"id": "b1", "author_id": "u1", "text": "t"}],
                        "includes": {
                            "users": [{"id": "u1", "username": "alice"}],
                            "tweets": [{"id": "900", "text": "元"}],
                        },
                    },
                )
            return httpx.Response(200, json={"data": []})

    db_path = tmp_path / "intel.db"
    conn = connect(db_path)
    apply_migrations(conn, db_path)
    enable_x_signals(config_dir)
    config = load_config(config_dir)
    collect_x_signals(conn, config, Session(), logging.getLogger("t"), kinds=("bookmark",))
    summary = month_cost_summary(conn, config)
    conn.close()
    expected = 1 * 0.004 + 1 * 0.010 + 1 * 0.005  # ポスト + includes のユーザー + ポスト
    assert summary["x_usd"] == pytest.approx(expected)
    now = datetime.now(UTC)
    days = calendar.monthrange(now.year, now.month)[1]
    assert summary["projected_usd"] == pytest.approx(expected / now.day * days)


def test_x_mode_consistency_flags_enabled_bookmark_row(tmp_path) -> None:
    # bookmark 行(GH#99)は enabled=0 が正。enabled 化は collect 失敗源として WARN
    from app.config import Config
    from app.doctor import _x_mode_consistency_warns

    conn = connect(tmp_path / "intel.db")
    apply_migrations(conn, tmp_path / "intel.db")
    conn.execute(
        "INSERT INTO sources (type, name, config, enabled) "
        """VALUES ('x', 'x:bookmark', '{"mode": "bookmark"}', 0)"""
    )
    config = Config(config_dir=tmp_path)
    assert _x_mode_consistency_warns(conn, config) == []  # enabled=0 は正常(WARN なし)

    conn.execute("UPDATE sources SET enabled = 1 WHERE name = 'x:bookmark'")
    warns = _x_mode_consistency_warns(conn, config)
    assert any("mode=bookmark 行が enabled" in w for w in warns)
    conn.close()
