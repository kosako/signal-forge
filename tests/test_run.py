import fcntl
import json
import logging
import os
import re
import sqlite3
import tarfile
import threading
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from app.analysis.analyzer import AnalysisBatch, ItemAnalysis
from app.config import AnalysisConfig, Config, ObsidianConfig, StorageConfig
from app.connectors.base import FetchResult, FetchStats, RawItem
from app.db import apply_migrations, connect
from app.http import HttpClient
from app.jst import JST, today_jst
from app.run import run_pipeline

logger = logging.getLogger("test-run")

LONG_BODY = "分析対象の本文。" * 60


@pytest.fixture
def conn(tmp_path: Path) -> sqlite3.Connection:
    db_path = tmp_path / "intel.db"
    conn = connect(db_path)
    apply_migrations(conn, db_path)
    conn.execute(
        "INSERT INTO sources (type, name, config) VALUES ('rss', 'feed-a', '{\"url\": \"https://a\"}')"
    )
    yield conn
    conn.close()


class StaticConnector:
    source_type = "rss"

    def fetch(self, source_row, cursor):
        item = RawItem(
            external_id="guid-1",
            url="https://example.com/article",
            title="十分に長い記事タイトルのサンプルです",
            author=None,
            published_at=datetime.now(UTC),
            raw_content=f"<p>{LONG_BODY}</p>",
            meta={},
        )
        return FetchResult(
            items=[item],
            next_cursor={"etag": None, "last_modified": None},
            stats=FetchStats(
                items_fetched=1,
                api_reads=0,
                estimated_cost_usd=0.0,
                http_status=200,
                duration_ms=1,
            ),
        )


class ScriptedEngine:
    name = "codex-cli"
    model = "fake"

    def __init__(self, conn):
        self._conn = conn

    def complete_structured(self, prompt, schema, timeout_s=120):
        ids = [r["id"] for r in self._conn.execute("SELECT id FROM items WHERE status='new'")]
        return AnalysisBatch(
            results=[
                ItemAnalysis(
                    item_id=i,
                    title_ja="日本語見出し",
                    summary="要約",
                    relevance=90,
                    category="課題直結",
                    negative=[],
                    novelty="new",
                    topic=f"t{i}",
                    reason="理由",
                    implication="示唆",
                )
                for i in ids
            ]
        )


def make_config(tmp_path: Path) -> Config:
    profile = tmp_path / "interest-profile.md"
    profile.write_text("---\nupdated: 2026-07-06\n---\n# 関心\n")
    return Config(
        config_dir=tmp_path,
        obsidian=ObsidianConfig(vault_path=str(tmp_path / "vault")),
        analysis=AnalysisConfig(profile_path=str(profile)),
        storage=StorageConfig(
            db_path=str(tmp_path / "intel.db"), backup_dir=str(tmp_path / "backups")
        ),
    )


def make_http() -> HttpClient:
    return HttpClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(404)),
        resolve_host=lambda host: ["93.184.216.34"],
        sleep=lambda _s: None,
    )


# 前の段が失敗した日も purge・backup が実際に走ったことを、結果で確かめる(GH#257)。
# 失敗の一覧に名前が無いことだけでは、段を飛ばしても通ってしまう。
# purge は SQLite の現在時刻と比べるので、期限は実時計に左右されない遠い過去・未来に固定する
EXPIRED_AT = "2000-01-01T00:00:00Z"
LIVE_UNTIL = "2999-12-31T00:00:00Z"
BACKUP_DAY = "2026-07-06"  # backup の世代名(JST の日付)も固定する


@pytest.fixture
def ttl_documents(conn, monkeypatch) -> tuple[int, int]:
    """期限切れと期限内の本文(documents)を 1 件ずつ用意し、(期限切れ, 期限内) の item_id を返す。

    item は配信済み(digested)にして、collect から dig までの段の対象にしない。
    """
    monkeypatch.setattr("app.backup.today_jst", lambda: BACKUP_DAY)
    ids = []
    for key, expires_at in (("expired", EXPIRED_AT), ("live", LIVE_UNTIL)):
        url = f"https://ttl.example/{key}"
        item_id = conn.execute(
            "INSERT INTO items (source_id, url, canonical_url, content_hash, status) "
            "VALUES (1, ?, ?, ?, 'digested')",
            (url, url, f"sha256:{key}"),
        ).lastrowid
        conn.execute(
            "INSERT INTO documents (item_id, extracted_text, extraction_status, expires_at) "
            "VALUES (?, '本文', 'ok', ?)",
            (item_id, expires_at),
        )
        ids.append(item_id)
    return ids[0], ids[1]


def assert_purged_then_backed_up(conn, tmp_path, ttl_documents) -> None:
    """purge 段が期限切れだけを消し、同じ実行の backup 段がその結果を写したことを確かめる。"""
    expired_id, live_id = ttl_documents

    def seeded_documents(db) -> set[int]:
        rows = db.execute(
            "SELECT item_id FROM documents WHERE item_id IN (?, ?)", (expired_id, live_id)
        )
        return {row[0] for row in rows}

    assert seeded_documents(conn) == {live_id}  # purge: 期限切れは消え、期限内は残る
    archive = tmp_path / "backups" / f"intel-{BACKUP_DAY.replace('-', '')}.tar.gz"
    with tarfile.open(archive) as tar:
        tar.extract("intel.db", path=tmp_path / "restore", filter="data")
    restored = sqlite3.connect(tmp_path / "restore" / "intel.db")
    try:
        assert seeded_documents(restored) == {live_id}  # backup: purge の後のスナップショット
    finally:
        restored.close()


def test_full_pipeline_end_to_end(conn, tmp_path) -> None:
    config = make_config(tmp_path)
    failures = run_pipeline(
        conn,
        config,
        {},
        {"rss": StaticConnector()},
        make_http(),
        lambda: ScriptedEngine(conn),
        logger,
        "01RUNID",
    )
    assert failures == []
    assert failures.review_missing == 0

    digest = conn.execute("SELECT * FROM digests").fetchone()
    assert digest["run_id"] == "01RUNID"  # run_id が digests を貫通
    assert digest["item_count"] == 1
    analysis = conn.execute("SELECT run_id FROM analyses").fetchone()
    assert analysis["run_id"] == "01RUNID"  # analyses も貫通
    item = conn.execute("SELECT status FROM items").fetchone()
    assert item["status"] == "digested"
    daily = tmp_path / "vault" / "SignalForge" / "Daily" / f"{today_jst()}.md"
    assert daily.exists()
    assert list((tmp_path / "vault" / "SignalForge" / "Items").glob("*.md"))
    assert list((tmp_path / "backups").glob("intel-*.tar.gz"))  # backup 段(設計 05 §5)


def test_run_pipeline_returns_review_missing_for_notice(conn, tmp_path, monkeypatch) -> None:
    from app import run as run_module
    from app.config import AnalysisReviewConfig

    config = replace(make_config(tmp_path), analysis_review=AnalysisReviewConfig(enabled=True))
    monkeypatch.setattr(run_module, "_review_stage", lambda *args: (2, args[-1]))

    failures = run_pipeline(
        conn,
        config,
        {},
        {"rss": StaticConnector()},
        make_http(),
        lambda: ScriptedEngine(conn),
        logger,
        "01RUNID",
    )

    assert failures == []
    assert failures.review_missing == 2
    assert failures.review_day_start == failures.review_day_end


def test_pipeline_notice_uses_analyze_start_day_after_midnight(conn, tmp_path, monkeypatch) -> None:
    from app import run as run_module
    from app.analysis import review as review_module
    from app.config import AnalysisReviewConfig

    config = replace(make_config(tmp_path), analysis_review=AnalysisReviewConfig(enabled=True))
    day = {"value": "2026-07-06"}
    monkeypatch.setattr(run_module, "today_jst", lambda: day["value"])

    def analyze_spy(*args, **kwargs):
        day["value"] = "2026-07-07"
        return {
            "analyzed": 0,
            "review_missing": 0,
            "review_day_start": kwargs["review_day_start"],
            "review_day_end": day["value"],
        }

    monkeypatch.setattr(run_module, "analyze_stage", analyze_spy)
    failures = run_pipeline(
        conn,
        config,
        {},
        {},
        make_http(),
        lambda: ScriptedEngine(conn),
        logger,
        "01RUNID",
    )
    received = []
    monkeypatch.setattr(
        review_module,
        "run_review_notice",
        lambda *args, **kwargs: received.append((args[4], kwargs["end_day"])) or None,
    )
    run_module.notify_analysis_review(
        conn,
        config,
        {},
        "01RUNID",
        logger,
        missing=failures.review_missing,
        review_day_start=failures.review_day_start,
        review_day_end=failures.review_day_end,
    )

    assert failures.review_day_start == "2026-07-06"
    assert failures.review_day_end == "2026-07-07"
    assert received == [("2026-07-06", "2026-07-07")]


def test_pipeline_notice_keeps_review_end_day_when_later_stages_cross_midnight(
    conn, tmp_path, monkeypatch
) -> None:
    from app import run as run_module
    from app.analysis import review as review_module
    from app.config import AnalysisReviewConfig

    config = replace(make_config(tmp_path), analysis_review=AnalysisReviewConfig(enabled=True))
    day = {"value": "2026-07-06"}
    monkeypatch.setattr(run_module, "today_jst", lambda: day["value"])

    def analyze_spy(*args, **kwargs):
        review_day_end = day["value"]
        day["value"] = "2026-07-07"
        return {
            "analyzed": 0,
            "review_missing": 0,
            "review_day_start": kwargs["review_day_start"],
            "review_day_end": review_day_end,
        }

    monkeypatch.setattr(run_module, "analyze_stage", analyze_spy)
    failures = run_pipeline(
        conn, config, {}, {}, make_http(), lambda: ScriptedEngine(conn), logger, "01RUNID"
    )
    received = []
    monkeypatch.setattr(
        review_module,
        "run_review_notice",
        lambda *args, **kwargs: received.append((args[4], kwargs["end_day"])) or None,
    )
    run_module.notify_analysis_review(
        conn,
        config,
        {},
        "01RUNID",
        logger,
        review_day_start=failures.review_day_start,
        review_day_end=failures.review_day_end,
    )

    assert received == [("2026-07-06", "2026-07-06")]


@pytest.mark.parametrize(
    ("missing", "review_days"),
    [(0, (None, None)), (2, ("2026-07-06", "2026-07-07"))],
)
def test_cli_run_passes_review_result_to_notice(
    tmp_path, monkeypatch, missing, review_days
) -> None:
    from typer.testing import CliRunner

    from app import run as run_module
    from app.cli import app

    (tmp_path / "config.toml").write_text(
        f'[storage]\ndb_path = "{tmp_path}/intel.db"\n', encoding="utf-8"
    )
    failures = run_module.RunFailures()
    failures.review_missing = missing
    failures.review_day_start, failures.review_day_end = review_days
    monkeypatch.setattr(run_module, "run_pipeline", lambda *args, **kwargs: failures)
    monkeypatch.setattr(run_module, "notify_llm_fallback", lambda *args: None)
    monkeypatch.setattr(run_module, "notify_poller_liveness", lambda *args: None)
    passed = []
    monkeypatch.setattr(
        run_module,
        "notify_analysis_review",
        lambda *args, **kwargs: passed.append(kwargs),
    )

    result = CliRunner().invoke(app, ["run", "--config-dir", str(tmp_path)])

    assert result.exit_code == 0, result.output
    assert passed == [
        {
            "missing": missing,
            "review_day_start": review_days[0],
            "review_day_end": review_days[1],
        }
    ]


def test_rerun_is_idempotent(conn, tmp_path) -> None:
    config = make_config(tmp_path)
    args = (conn, config, {}, {"rss": StaticConnector()}, make_http())
    assert run_pipeline(*args, lambda: ScriptedEngine(conn), logger, "01RUN1") == []
    assert run_pipeline(*args, lambda: ScriptedEngine(conn), logger, "01RUN2") == []
    assert conn.execute("SELECT count(*) FROM items").fetchone()[0] == 1
    assert conn.execute("SELECT count(*) FROM digests").fetchone()[0] == 1


def test_expired_run_deadline_skips_optional_pre_delivery_stages(
    conn, tmp_path, monkeypatch, caplog
) -> None:
    from dataclasses import replace

    from app import run as run_module
    from app.config import FocusConfig, RunConfig, XSignalsConfig

    now = {"t": 0.0}
    called: list[str] = []

    def collect_spy(*args, **kwargs):
        now["t"] = 6.0

    def must_skip(name):
        def action(*args, **kwargs):
            called.append(name)

        return action

    monkeypatch.setattr(run_module, "collect_all", collect_spy)
    monkeypatch.setattr(run_module, "_collect_x_signals", must_skip("x_signals"))
    monkeypatch.setattr(run_module, "focus_stage", must_skip("focus"))
    monkeypatch.setattr(run_module, "focus_collect_stage", must_skip("focus_collect"))
    config = replace(
        make_config(tmp_path),
        run=RunConfig(pre_delivery_budget_s=5),
        x_signals=XSignalsConfig(daily_read_cap=5),
        focus=FocusConfig(enabled=True, hn_items=1),
    )
    with caplog.at_level(logging.WARNING):
        failures = run_pipeline(
            conn,
            config,
            {},
            {},
            make_http(),
            lambda: ScriptedEngine(conn),
            logger,
            "01RUNID",
            clock=lambda: now["t"],
        )
    assert called == []
    assert not set(failures) & {"x_signals", "focus", "focus_collect"}
    for name in ("x_signals", "focus", "focus_collect"):
        assert f"{name} 段は通算期限" in caplog.text


def test_stage_failure_is_isolated_and_reported(conn, tmp_path, ttl_documents) -> None:
    # プロファイル欠落 → analyze 段は失敗するが、digest・purge まで進む
    config = Config(
        config_dir=tmp_path,
        obsidian=ObsidianConfig(vault_path=str(tmp_path / "vault")),
        storage=StorageConfig(backup_dir=str(tmp_path / "backups")),
    )
    failures = run_pipeline(
        conn,
        config,
        {},
        {"rss": StaticConnector()},
        make_http(),
        lambda: ScriptedEngine(conn),
        logger,
        "01RUNID",
    )
    assert "analyze" in failures
    assert "purge" not in failures
    collected = conn.execute(
        "SELECT count(*) FROM items WHERE url = 'https://example.com/article'"
    ).fetchone()[0]
    assert collected == 1  # collect は成功(ttl_documents が用意した 2 件は数えない)
    # 分析なしの空は障害の空。digest 段は確定せずに完走し、export も当日分を書かずに通る(GH#191)
    assert "digest" not in failures and "export" not in failures
    assert conn.execute("SELECT count(*) FROM digests").fetchone()[0] == 0
    assert_purged_then_backed_up(conn, tmp_path, ttl_documents)


def run_backup_stage(conn, tmp_path) -> list[str]:
    return run_pipeline(
        conn,
        make_config(tmp_path),
        {},
        {"rss": StaticConnector()},
        make_http(),
        lambda: ScriptedEngine(conn),
        logger,
        "01RUNID",
    )


def test_backup_stage_records_time_only_when_it_succeeds(conn, tmp_path, monkeypatch) -> None:
    # watchdog は、この時刻でバックアップの停止を知らせる(GH#751)
    from app import run
    from app.backup import STATE_LAST_OK_AT
    from app.delivery.state import get_state

    def broken(*args: object, **kwargs: object) -> None:
        raise OSError("空き容量が無い")

    with monkeypatch.context() as patch:
        patch.setattr(run, "backup_daily", broken)
        assert run_backup_stage(conn, tmp_path) == ["backup"]
    assert get_state(conn, STATE_LAST_OK_AT) is None

    before = datetime.now(UTC)
    assert run_backup_stage(conn, tmp_path) == []
    assert before <= datetime.fromisoformat(get_state(conn, STATE_LAST_OK_AT)) <= datetime.now(UTC)


def test_backup_stage_succeeds_when_time_cannot_be_recorded(conn, tmp_path) -> None:
    conn.execute(
        "CREATE TRIGGER no_record BEFORE INSERT ON telegram_state "
        "WHEN NEW.key = 'backup_last_ok_at' BEGIN SELECT RAISE(ABORT, 'x'); END"
    )
    assert run_backup_stage(conn, tmp_path) == []
    assert list((tmp_path / "backups").glob("intel-*.tar.gz"))


def test_analyze_unavailable_fails_stage_without_degraded(conn, tmp_path, ttl_documents) -> None:
    # 環境障害(codex 不在 = #72)は silent full-degradation でなく analyze 段の失敗になる
    # (failures 非空は CLI の非0終了・失敗通知の入口 = app/run.py docstring。GH#74)。
    # 後続の段は継続する
    from app.analysis.llm import LLMUnavailableError

    class UnavailableEngine:
        name = "codex-cli"
        model = "fake"

        def complete_structured(self, prompt, schema, timeout_s=120):
            raise LLMUnavailableError("codex 起動失敗: [Errno 2] No such file or directory")

    failures = run_pipeline(
        conn,
        make_config(tmp_path),
        {},
        {"rss": StaticConnector()},
        make_http(),
        lambda: UnavailableEngine(),
        logger,
        "01RUNID",
    )
    assert "analyze" in failures
    assert "purge" not in failures and "backup" not in failures  # 後続の段は継続
    # degraded を1件も書かない(修復後の再実行がそのまま再分析になる)
    assert conn.execute("SELECT count(*) FROM analyses").fetchone()[0] == 0
    # 空の digest は確定しない(修復後の同じ日の再実行で作る。GH#191)。トレンドは付加機能として
    # 節省略・本体は止めない
    assert "digest" not in failures
    assert conn.execute("SELECT count(*) FROM digests").fetchone()[0] == 0
    assert_purged_then_backed_up(conn, tmp_path, ttl_documents)


def use_fake_telegram(monkeypatch) -> list[httpx.Request]:
    """朝バッチの Telegram を MockTransport に差し替え、送った request の一覧を返す。"""
    from app import run as run_module
    from app.delivery.telegram import TelegramApi

    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, json={"ok": True, "result": {"message_id": len(sent)}})

    monkeypatch.setattr(
        run_module,
        "create_api",
        lambda env: TelegramApi("tok", transport=httpx.MockTransport(handler)),
    )
    return sent


def with_telegram(config: Config) -> Config:
    from dataclasses import replace

    from app.config import TelegramConfig

    return replace(config, telegram=TelegramConfig(owner_user_id=1, owner_chat_id=42))


def test_empty_digest_after_analyze_failure_is_delivered_on_same_day_rerun(
    conn, tmp_path, monkeypatch
) -> None:
    # 分析の障害で載せる記事が無い日は、空の digest を確定せず送らない。復旧後の同じ日の
    # 再実行で、回復した分析の結果を作って配信する(GH#191)
    from dataclasses import replace

    from app.analysis.llm import LLMUnavailableError
    from app.config import DigConfig

    class UnavailableEngine:
        name = "codex-cli"
        model = "fake"

        def complete_structured(self, prompt, schema, timeout_s=120):
            raise LLMUnavailableError("codex 起動失敗")

    sent = use_fake_telegram(monkeypatch)
    # 調査段はこのテストの対象外。止めないと、配信した digest の上位を config のエンジン
    # (本物の codex)で掘ろうとする(GH#349)
    config = replace(with_telegram(make_config(tmp_path)), dig=DigConfig(daily_cap=0))
    args = (
        conn,
        config,
        {"TELEGRAM_BOT_TOKEN": "tok"},
        {"rss": StaticConnector()},
        make_http(),
    )
    failures = run_pipeline(*args, lambda: UnavailableEngine(), logger, "01RUN1")
    assert failures == ["analyze"]  # export・deliver は当日分を扱わず、失敗にしない
    assert conn.execute("SELECT count(*) FROM digests").fetchone()[0] == 0
    assert sent == []  # 空のダイジェストを送らない
    assert failures.digest_held  # 失敗通知は同じ日の再走を案内する
    assert failures.digest_held_date == today_jst()

    assert run_pipeline(*args, lambda: ScriptedEngine(conn), logger, "01RUN2") == []
    digest = conn.execute("SELECT run_id, item_count, delivery_status FROM digests").fetchone()
    assert tuple(digest) == ("01RUN2", 1, "sent")
    assert sent  # 回復した分析の結果が同じ日に届く


def test_date_change_during_digest_exports_and_delivers_saved_digest(
    conn, tmp_path, monkeypatch
) -> None:
    # analyze 段が失敗しても載せる記事があれば digest を作る。保存直後に JST の日付が
    # 変わっても、同じ実行の export・deliver は保存した digest を使う。
    from dataclasses import replace

    from app import run as run_module
    from app.analysis.llm import LLMUnavailableError
    from app.config import DigConfig
    from tests.test_ranking import add_analyzed

    class UnavailableEngine:
        name = "codex-cli"
        model = "fake"

        def complete_structured(self, prompt, schema, timeout_s=120):
            raise LLMUnavailableError("codex 起動失敗")

    carried = add_analyzed(conn, "https://carried.example/1", source_id=1, relevance=90)
    day = {"today": "2026-07-06"}
    monkeypatch.setattr("app.digest.builder.today_jst", lambda: "2026-07-06")
    monkeypatch.setattr(run_module, "today_jst", lambda: day["today"])
    generate_digest = run_module.generate_digest

    def generate_then_cross_midnight(*args, **kwargs):
        digest_id = generate_digest(*args, **kwargs)
        day["today"] = "2026-07-07"  # digest 段の直後に JST の 0 時を越える
        return digest_id

    monkeypatch.setattr(run_module, "generate_digest", generate_then_cross_midnight)
    sent = use_fake_telegram(monkeypatch)
    # 調査段はこのテストの対象外。止めないと、候補の無い朝の知らせ(GH#349)が届く
    config = replace(with_telegram(make_config(tmp_path)), dig=DigConfig(daily_cap=0))
    failures = run_pipeline(
        conn,
        config,
        {"TELEGRAM_BOT_TOKEN": "tok"},
        {"rss": StaticConnector()},
        make_http(),
        lambda: UnavailableEngine(),
        logger,
        "01RUN",
    )
    digest = conn.execute("SELECT digest_date, item_ids, delivery_status FROM digests").fetchone()
    assert tuple(digest) == ("2026-07-06", f"[{carried}]", "sent")
    assert not failures.digest_held
    assert failures == ["analyze"]
    assert failures.deliver_date == "2026-07-06"
    assert (tmp_path / "vault" / "SignalForge" / "Daily" / "2026-07-06.md").exists()
    assert sent


def test_date_change_during_digest_skip_uses_existing_digest(conn, tmp_path, monkeypatch) -> None:
    from dataclasses import replace

    from app import run as run_module
    from app.config import DigConfig

    day = {"today": "2026-07-06"}
    monkeypatch.setattr(run_module, "today_jst", lambda: day["today"])
    config = replace(make_config(tmp_path), dig=DigConfig(daily_cap=0))
    args = (conn, config, {}, {"rss": StaticConnector()}, make_http())
    assert run_pipeline(*args, lambda: ScriptedEngine(conn), logger, "01RUN1") == []
    digest_id = conn.execute("SELECT id FROM digests").fetchone()["id"]
    daily = tmp_path / "vault" / "SignalForge" / "Daily" / "2026-07-06.md"
    daily.unlink()

    generate_digest = run_module.generate_digest

    def skip_then_cross_midnight(*args, **kwargs):
        result = generate_digest(*args, **kwargs)
        assert result is None
        day["today"] = "2026-07-07"
        return result

    monkeypatch.setattr(run_module, "generate_digest", skip_then_cross_midnight)
    sent = use_fake_telegram(monkeypatch)
    failures = run_pipeline(
        conn,
        with_telegram(config),
        {"TELEGRAM_BOT_TOKEN": "tok"},
        {"rss": StaticConnector()},
        make_http(),
        lambda: ScriptedEngine(conn),
        logger,
        "01RUN2",
    )
    assert failures == []
    assert failures.deliver_date == "2026-07-06"
    assert daily.exists()
    assert (
        conn.execute("SELECT delivery_status FROM digests WHERE id = ?", (digest_id,)).fetchone()[
            "delivery_status"
        ]
        == "sent"
    )
    assert sent


def test_no_candidate_notice_is_sent_once_and_is_not_a_stage_failure(
    conn, tmp_path, monkeypatch
) -> None:
    # 分析の障害で digest を作れなかった朝、キューも空なら、dig 段が理由を 1 通で知らせる。
    # 段の失敗にはせず、同じ日の再走では送らない(設計 06 §3。GH#349)
    from app.analysis.llm import LLMUnavailableError

    class UnavailableEngine:
        name = "codex-cli"
        model = "fake"

        def complete_structured(self, prompt, schema, timeout_s=120):
            raise LLMUnavailableError("codex 起動失敗")

    sent = use_fake_telegram(monkeypatch)
    args = (
        conn,
        with_telegram(make_config(tmp_path)),
        {"TELEGRAM_BOT_TOKEN": "tok"},
        {"rss": StaticConnector()},
        make_http(),
    )
    failures = run_pipeline(*args, lambda: UnavailableEngine(), logger, "01RUN1")
    assert failures == ["analyze"]  # dig は失敗にしない
    texts = [dict(httpx.QueryParams(r.content.decode()))["text"] for r in sent]
    assert texts == [
        "🔎 今朝の深掘りはありません。今日のダイジェストが配信されていないため、"
        "上位から選べませんでした。\n朝のダイジェストの ⚡ で今すぐ深掘りできます。"
        "🔖 を付けた記事は夜の一覧に載り、リプライで指定できます"
    ]

    assert run_pipeline(*args, lambda: UnavailableEngine(), logger, "01RUN2") == ["analyze"]
    assert len(sent) == 1  # 同じ日の再走では送らない


def test_failed_delivery_keeps_digest_date_across_midnight(conn, tmp_path, monkeypatch) -> None:
    # deliver 段の失敗の後、失敗通知まで(dig・purge・backup)に JST の 0 時を越えても、
    # 送り直し方の日付は送ろうとした digest の日付のまま(GH#247)
    from app import run as run_module
    from app.delivery.telegram import DeliveryError

    day = {"today": "2026-07-06"}
    monkeypatch.setattr("app.digest.builder.today_jst", lambda: "2026-07-06")
    monkeypatch.setattr(run_module, "today_jst", lambda: day["today"])

    def fail_then_cross_midnight(*args, **kwargs):
        day["today"] = "2026-07-07"  # 配信の失敗の後に JST の 0 時を越える
        raise DeliveryError("Telegram sendMessage が失敗: HTTP 400")

    monkeypatch.setattr(run_module, "deliver_digest", fail_then_cross_midnight)
    use_fake_telegram(monkeypatch)
    failures = run_pipeline(
        conn,
        with_telegram(make_config(tmp_path)),
        {"TELEGRAM_BOT_TOKEN": "tok"},
        {"rss": StaticConnector()},
        make_http(),
        lambda: ScriptedEngine(conn),
        logger,
        "01RUN",
    )
    assert "deliver" in failures
    assert failures.deliver_date == "2026-07-06"


def test_no_qualified_items_digest_is_finalized_as_before(conn, tmp_path, monkeypatch) -> None:
    # 分析が通って載せる記事が無い日は、今までどおり「該当なし」で確定して配信し、
    # 同じ日の再実行でも作り直さない(障害の空とは区別する。GH#191)
    class LowRelevanceEngine(ScriptedEngine):
        def complete_structured(self, prompt, schema, timeout_s=120):
            batch = super().complete_structured(prompt, schema, timeout_s)
            return AnalysisBatch(
                results=[result.model_copy(update={"relevance": 0}) for result in batch.results]
            )

    sent = use_fake_telegram(monkeypatch)
    args = (
        conn,
        with_telegram(make_config(tmp_path)),
        {"TELEGRAM_BOT_TOKEN": "tok"},
        {"rss": StaticConnector()},
        make_http(),
    )
    failures = run_pipeline(*args, lambda: LowRelevanceEngine(conn), logger, "01RUN1")
    assert failures == []
    assert not failures.digest_held
    digest = conn.execute(
        "SELECT run_id, status, item_count, delivery_status, markdown FROM digests"
    ).fetchone()
    assert tuple(digest)[:4] == ("01RUN1", "ok", 0, "sent")
    assert "基準(min_score)を満たすアイテムがありませんでした" in digest["markdown"]
    delivered = len(sent)

    assert run_pipeline(*args, lambda: ScriptedEngine(conn), logger, "01RUN2") == []
    rows = conn.execute("SELECT run_id, item_count FROM digests").fetchall()
    assert [tuple(row) for row in rows] == [("01RUN1", 0)]  # 作り直さない
    assert len(sent) == delivered  # 送り直さない


def test_analyze_full_degradation_fails_stage_but_keeps_degraded_digest(
    conn, tmp_path, monkeypatch
) -> None:
    # transient 由来の全滅(FullDegradationError)も analyze 段の失敗になるが、
    # degraded 行は書き込み済みで digest は劣化配信のまま完走する(GH#74 案2の二重ガード)
    from app import run as run_module
    from app.analysis.llm import LLMError

    class AlwaysFailEngine:
        name = "codex-cli"
        model = "fake"

        def complete_structured(self, prompt, schema, timeout_s=120):
            raise LLMError("常に失敗")

    # 全滅の判定は当日(JST)に分析された候補を見る(GH#175)。analyze 段は分析の時刻を既定の
    # 「今」で書くので、digest 段の直前に当日の時刻へ置き換え、当日も固定する(段の間で JST の
    # 0 時をまたいでも食い違わないように)
    today = "2026-07-06"
    monkeypatch.setattr("app.digest.builder.today_jst", lambda: today)
    monkeypatch.setattr(run_module, "today_jst", lambda: today)  # 生成済みの確認・export の当日
    generate_digest = run_module.generate_digest

    def generate_digest_analyzed_today(db, *args, **kwargs):
        db.execute("UPDATE analyses SET analyzed_at = '2026-07-06T00:00:00Z'")  # today の JST 9:00
        return generate_digest(db, *args, **kwargs)

    monkeypatch.setattr(run_module, "generate_digest", generate_digest_analyzed_today)

    failures = run_pipeline(
        conn,
        make_config(tmp_path),
        {},
        {"rss": StaticConnector()},
        make_http(),
        lambda: AlwaysFailEngine(),
        logger,
        "01RUNID",
    )
    assert "analyze" in failures
    assert conn.execute("SELECT count(*) FROM analyses WHERE degraded=1").fetchone()[0] == 1
    digest = conn.execute("SELECT item_count, status FROM digests").fetchone()
    assert digest["status"] == "degraded" and digest["item_count"] == 1  # 劣化配信は維持


def test_export_failure_reported_but_purge_runs(conn, tmp_path, ttl_documents) -> None:
    profile = tmp_path / "interest-profile.md"
    profile.write_text("---\nupdated: 2026-07-06\n---\n# 関心\n")
    config = Config(  # vault 未設定 → export 失敗
        config_dir=tmp_path,
        analysis=AnalysisConfig(profile_path=str(profile)),
        storage=StorageConfig(backup_dir=str(tmp_path / "backups")),
    )
    failures = run_pipeline(
        conn,
        config,
        {},
        {"rss": StaticConnector()},
        make_http(),
        lambda: ScriptedEngine(conn),
        logger,
        "01RUNID",
    )
    assert failures == ["export"]
    assert_purged_then_backed_up(conn, tmp_path, ttl_documents)


def test_export_vault_stall_is_bounded_and_later_stages_run(
    conn, tmp_path, monkeypatch, ttl_documents
) -> None:
    # vault が応答しない(macOS のプライバシーの確認待ちなど)ときは、export 段が見切って
    # 段の失敗にし、配信・purge・backup へ進む(GH#341)。見切るのは上限の時間でなく、止める
    # 位置に着いたのを見てから(順序を時間に頼らない)
    from dataclasses import replace

    from app.config import DigConfig
    from app.export import obsidian as obsidian_module
    from tests.test_vault_guard import (
        HANG_GUARD_S,
        gate_vault_threads,
        join_vault_threads,
        mark_blocked,
    )

    reached = threading.Event()
    release = threading.Event()
    timed_out: list[bool] = []

    def stuck_listing(items_dir):  # Items の一覧(フォルダの準備の後)で止まる
        reached.set()
        mark_blocked()
        if not release.wait(HANG_GUARD_S):
            timed_out.append(True)
        return {}

    gate_vault_threads(monkeypatch)
    monkeypatch.setattr(obsidian_module, "_existing_item_notes", stuck_listing)
    sent = use_fake_telegram(monkeypatch)
    # 調査段はこのテストの対象外。止めないと、配信した digest の上位を config のエンジン
    # (本物の codex)で掘ろうとする(GH#349)
    config = replace(with_telegram(make_config(tmp_path)), dig=DigConfig(daily_cap=0))
    try:
        failures = run_pipeline(
            conn,
            config,
            {"TELEGRAM_BOT_TOKEN": "tok"},
            {"rss": StaticConnector()},
            make_http(),
            lambda: ScriptedEngine(conn),
            logger,
            "01RUNID",
        )
        assert reached.is_set()
        assert failures == ["export"]
        assert conn.execute("SELECT delivery_status FROM digests").fetchone()[0] == "sent"
        assert sent
        assert_purged_then_backed_up(conn, tmp_path, ttl_documents)
    finally:
        release.set()
        alive = join_vault_threads()
    assert alive == [] and timed_out == []


def test_deliver_skipped_when_telegram_unconfigured(conn, tmp_path) -> None:
    config = make_config(tmp_path)
    failures = run_pipeline(
        conn,
        config,
        {},
        {"rss": StaticConnector()},
        make_http(),
        lambda: ScriptedEngine(conn),
        logger,
        "01RUNID",
    )
    assert failures == []
    # deliver 段は skip され、digest は未配信のまま(検知は doctor #4 の責務)
    assert conn.execute("SELECT delivery_status FROM digests").fetchone()[0] == "pending"


def test_deliver_runs_when_telegram_configured(conn, tmp_path, monkeypatch) -> None:
    import httpx

    from app import run as run_module
    from app.config import DigConfig, TelegramConfig
    from app.delivery.telegram import TelegramApi

    def fake_create_api(env):
        assert env["TELEGRAM_BOT_TOKEN"] == "tok"
        return TelegramApi(
            "tok",
            transport=httpx.MockTransport(
                lambda _r: httpx.Response(200, json={"ok": True, "result": {"message_id": 1}})
            ),
        )

    monkeypatch.setattr(run_module, "create_api", fake_create_api)
    base = make_config(tmp_path)
    config = Config(
        config_dir=base.config_dir,
        obsidian=base.obsidian,
        analysis=base.analysis,
        storage=base.storage,
        telegram=TelegramConfig(owner_user_id=1, owner_chat_id=42),
        # 調査段はこのテストの対象外。止めないと、配信した digest の上位を config のエンジン
        # (本物の codex)で掘ろうとする(GH#349)
        dig=DigConfig(daily_cap=0),
    )
    failures = run_pipeline(
        conn,
        config,
        {"TELEGRAM_BOT_TOKEN": "tok"},
        {"rss": StaticConnector()},
        make_http(),
        lambda: ScriptedEngine(conn),
        logger,
        "01RUNID",
    )
    assert failures == []
    row = conn.execute("SELECT delivery_status, sent_at FROM digests").fetchone()
    assert row["delivery_status"] == "sent"
    assert row["sent_at"] is not None


def test_run_id_in_json_log_lines(conn, tmp_path) -> None:
    from app.logs import setup_logging

    log = setup_logging(tmp_path / "logs", "morning.log")
    config = make_config(tmp_path)
    run_pipeline(
        conn,
        config,
        {},
        {"rss": StaticConnector()},
        make_http(),
        lambda: ScriptedEngine(conn),
        log,
        "01RUNID",
    )
    logging.shutdown()
    lines = [
        json.loads(line) for line in (tmp_path / "logs" / "morning.log").read_text().splitlines()
    ]
    stages = {line["stage"] for line in lines if line["run_id"] == "01RUNID"}
    # 主要ステージのログに run_id が貫通している
    assert {"collect", "extract", "analyze", "digest", "export", "purge", "run"} <= stages


def test_x_signals_stage_absent_when_cap_zero(conn, tmp_path) -> None:
    # 既定(cap 0 = 無効)では x_signals 段を配線しない(挙動不変)
    failures = run_pipeline(
        conn,
        make_config(tmp_path),
        {},
        {"rss": StaticConnector()},
        make_http(),
        lambda: ScriptedEngine(conn),
        logger,
        "01RUNID",
    )
    assert failures == []
    assert conn.execute("SELECT count(*) FROM x_signal_runs").fetchone()[0] == 0


def test_x_signals_stage_fails_loud_when_enabled_but_unconfigured(conn, tmp_path) -> None:
    # cap > 0(取込を意図)なのに client_id / token 未設定は段の失敗(黙って skip しない)
    from dataclasses import replace

    from app.config import XSignalsConfig

    config = replace(make_config(tmp_path), x_signals=XSignalsConfig(daily_read_cap=15))
    failures = run_pipeline(
        conn,
        config,
        {},
        {"rss": StaticConnector()},
        make_http(),
        lambda: ScriptedEngine(conn),
        logger,
        "01RUNID",
    )
    assert "x_signals" in failures
    assert "digest" not in failures  # 後続の段は継続


def test_dig_stage_failure_is_isolated(conn, tmp_path, ttl_documents) -> None:
    # 材料不足のリプライ指定は dig 段の失敗になる(GH#105)が、後続の段は継続する
    item_id = conn.execute(
        "INSERT INTO items (source_id, url, canonical_url, content_hash) "
        "VALUES (1, 'https://q/1', 'https://q/1', 'sha256:q')"
    ).lastrowid
    conn.execute(
        "INSERT INTO dig_queue (item_id, status, source, requested_at) "
        "VALUES (?, 'queued', 'request', '2026-07-21T00:00:00Z')",
        (item_id,),
    )
    failures = run_pipeline(
        conn,
        make_config(tmp_path),
        {},
        {"rss": StaticConnector()},
        make_http(),
        lambda: ScriptedEngine(conn),
        logger,
        "01RUNID",
    )
    assert "dig" in failures
    assert "purge" not in failures and "backup" not in failures
    assert_purged_then_backed_up(conn, tmp_path, ttl_documents)
    # 指定は段の中で外さず、失敗の通知を送れた後に外す候補として返す(GH#337)
    assert [c.item_id for c in failures.material_requests] == [item_id]
    assert (
        conn.execute("SELECT requested_at FROM dig_queue WHERE item_id = ?", (item_id,)).fetchone()[
            "requested_at"
        ]
        == "2026-07-21T00:00:00Z"
    )


def test_dig_stage_yields_without_failure_while_another_dig_runs(conn, tmp_path) -> None:
    # 手動の intel dig が調査段を進めている間は、朝バッチの dig 段は待たずに何もしないで後続の段へ
    # 進み、段の失敗にもしない(GH#196)。走れば失敗になる材料不足のリプライ指定で確かめる
    import fcntl

    item_id = conn.execute(
        "INSERT INTO items (source_id, url, canonical_url, content_hash) "
        "VALUES (1, 'https://q/1', 'https://q/1', 'sha256:q')"
    ).lastrowid
    conn.execute(
        "INSERT INTO dig_queue (item_id, status, source, requested_at) "
        "VALUES (?, 'queued', 'request', '2026-07-21T00:00:00Z')",
        (item_id,),
    )
    with (tmp_path / "intel.db.dig.lock").open("w") as held:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        failures = run_pipeline(
            conn,
            make_config(tmp_path),
            {},
            {"rss": StaticConnector()},
            make_http(),
            lambda: ScriptedEngine(conn),
            logger,
            "01RUNID",
        )
    assert failures == []
    assert (
        conn.execute("SELECT status FROM dig_queue WHERE item_id = ?", (item_id,)).fetchone()[
            "status"
        ]
        == "queued"
    )  # 先の実行に任せ、キューに触れない


def test_dig_stage_absent_when_cap_zero(conn, tmp_path) -> None:
    from dataclasses import replace

    from app.config import DigConfig

    item_id = conn.execute(
        "INSERT INTO items (source_id, url, canonical_url, content_hash) "
        "VALUES (1, 'https://q/1', 'https://q/1', 'sha256:q')"
    ).lastrowid
    conn.execute(
        "INSERT INTO dig_queue (item_id, status, source, requested_at) "
        "VALUES (?, 'queued', 'request', '2026-07-21T00:00:00Z')",
        (item_id,),
    )
    config = replace(make_config(tmp_path), dig=DigConfig(daily_cap=0))
    failures = run_pipeline(
        conn,
        config,
        {},
        {"rss": StaticConnector()},
        make_http(),
        lambda: ScriptedEngine(conn),
        logger,
        "01RUNID",
    )
    assert failures == []  # 段ごと省かれ、材料不足でも失敗しない


def test_pipeline_runs_same_stages_as_cli(conn, tmp_path, monkeypatch) -> None:
    # 朝バッチの analyze・digest・dig 段は、単独の CLI と同じ段の組み立てと実行の口を呼ぶ
    # (GH#206)。朝バッチは run_id と、run_pipeline に渡された主の作り方を渡す
    from app import run as run_module

    calls: dict[str, dict] = {}

    def spy(name, returned):
        def stage(db, config, env, stage_logger, **kwargs):
            calls[name] = kwargs
            return returned

        return stage

    monkeypatch.setattr(
        run_module,
        "analyze_stage",
        spy(
            "analyze",
            {
                "analyzed": 0,
                "degraded": 0,
                "review_missing": 0,
                "review_day_start": None,
                "review_day_end": None,
            },
        ),
    )
    monkeypatch.setattr(run_module, "digest_stage", spy("digest", None))
    monkeypatch.setattr(run_module, "dig_stage", spy("dig", True))
    primary = ScriptedEngine(conn)
    run_pipeline(
        conn,
        make_config(tmp_path),
        {},
        {"rss": StaticConnector()},
        make_http(),
        lambda: primary,
        logger,
        "01RUNID",
        force_digest=True,
    )
    assert list(calls) == ["analyze", "digest", "dig"]
    assert all(kwargs["run_id"] == "01RUNID" for kwargs in calls.values())
    assert calls["analyze"]["primary"]("low") is primary
    assert calls["digest"]["primary"]("low") is primary
    assert (calls["digest"]["force"], calls["digest"]["hold_if_empty"]) == (True, False)
    assert set(calls["dig"]) == {"run_id"}  # dig の主は config から effort 可変で作る


def test_items_not_yet_extracted_are_not_analyzed(conn, tmp_path, monkeypatch) -> None:
    # 本文抽出が時間の上限で回した(documents を作らなかった)記事は、朝バッチの analyze 段も、
    # 後で手で流す単独の intel analyze も本文なしで分析せず、new のまま残す(GH#340)
    from app import run as run_module

    def extract_deferring_all(db, config, http, stage_logger, *, run_id=None, **kwargs):
        return {"ok": 0, "partial": 0, "failed": 0}  # 上限で 1 件も処理しなかった

    monkeypatch.setattr(run_module, "extract_pending", extract_deferring_all)
    config = make_config(tmp_path)
    assert (
        run_pipeline(
            conn,
            config,
            {},
            {"rss": StaticConnector()},
            make_http(),
            lambda: ScriptedEngine(conn),
            logger,
            "01RUNID",
        )
        == []
    )
    assert conn.execute("SELECT status FROM items").fetchone()[0] == "new"
    assert conn.execute("SELECT count(*) FROM analyses").fetchone()[0] == 0

    # 単独の intel analyze と同じ呼び方でも同じ規則
    counts = run_module.analyze_stage(
        conn, config, {}, logger, primary=lambda _effort: ScriptedEngine(conn)
    )
    assert counts["analyzed"] == 0
    assert conn.execute("SELECT status FROM items").fetchone()[0] == "new"

    # 次の実行で抽出できれば、今までどおり分析して配信に載る
    monkeypatch.undo()
    assert (
        run_pipeline(
            conn,
            config,
            {},
            {"rss": StaticConnector()},
            make_http(),
            lambda: ScriptedEngine(conn),
            logger,
            "01RUN2",
            force_digest=True,
        )
        == []
    )
    assert conn.execute("SELECT status FROM items").fetchone()[0] == "digested"


def test_extract_failure_holds_empty_digest_until_same_day_rerun(
    conn, tmp_path, monkeypatch
) -> None:
    # 抽出の段が落ちた日は、記事が本文なしで分析されず次の実行を待つ。載せる記事が無い空は
    # 障害の空として digest を確定しない(GH#191 と同じ扱い)。同じ日の再走で作って届く(GH#340)
    from app import run as run_module

    def extract_crashing(*args, **kwargs):
        raise RuntimeError("抽出の段の障害")

    monkeypatch.setattr(run_module, "extract_pending", extract_crashing)
    config = make_config(tmp_path)
    failures = run_pipeline(
        conn,
        config,
        {},
        {"rss": StaticConnector()},
        make_http(),
        lambda: ScriptedEngine(conn),
        logger,
        "01RUNID",
    )
    assert list(failures) == ["extract"]
    assert failures.digest_held is True
    assert conn.execute("SELECT count(*) FROM digests").fetchone()[0] == 0
    assert conn.execute("SELECT status FROM items").fetchone()[0] == "new"

    monkeypatch.undo()
    assert (
        run_pipeline(
            conn,
            config,
            {},
            {"rss": StaticConnector()},
            make_http(),
            lambda: ScriptedEngine(conn),
            logger,
            "01RUN2",
        )
        == []
    )
    assert conn.execute("SELECT item_count FROM digests").fetchone()[0] == 1
    assert conn.execute("SELECT status FROM items").fetchone()[0] == "digested"


@pytest.mark.parametrize("review", [True, False])
def test_dig_stage_wires_review_engine_from_config(conn, tmp_path, monkeypatch, review) -> None:
    # 深掘りのレビュー(GH#153)は [dig].review のときだけ。キーは .env の dict から読む
    from app import deepdive
    from app.analysis.llm import AnthropicApiEngine, LLMUnavailableError
    from app.config import DigConfig
    from app.run import dig_stage

    captured: dict = {}
    monkeypatch.setattr(deepdive, "run_dig_stage", lambda *args, **kwargs: captured.update(kwargs))
    config = Config(config_dir=tmp_path, dig=DigConfig(review=review))
    dig_stage(conn, config, {"INTEL_ANTHROPIC_API_KEY": "k"}, logger, run_id="run-1")
    factory = captured["review_engine_factory"]
    if not review:
        assert factory is None
        return
    engine = factory()
    assert isinstance(engine, AnthropicApiEngine) and engine.model == "claude-opus-5-5"
    dig_stage(conn, config, {}, logger, run_id="run-2")
    with pytest.raises(LLMUnavailableError):
        captured["review_engine_factory"]()


def test_fallback_answers_when_codex_fails_and_is_noticed(conn, tmp_path, monkeypatch) -> None:
    # 主(Codex)が起動できなくても、予備(GH#156)が判定する。記録は答えたエンジンで、
    # 朝バッチの後に 1 通知らせる
    from dataclasses import replace

    from app import run as run_module
    from app.analysis.llm import LLMUnavailableError, LLMUsage
    from app.config import LLMFallbackConfig, TelegramConfig

    class Down:
        name = "codex-cli"
        model = "fake"

        def complete_structured(self, prompt, schema, timeout_s=120):
            raise LLMUnavailableError("codex 起動失敗")

    class Claude(ScriptedEngine):
        name = "anthropic-api"
        model = "claude-sonnet-5-5"
        last_usage = LLMUsage(1000, 100, 0.01)

    monkeypatch.setattr(
        "app.analysis.fallback.create_anthropic_engine", lambda settings, env: Claude(conn)
    )
    config = replace(make_config(tmp_path), llm_fallback=LLMFallbackConfig(engine="anthropic-api"))
    failures = run_pipeline(
        conn,
        config,
        {},
        {"rss": StaticConnector()},
        make_http(),
        lambda: Down(),
        logger,
        "01RUNFB",
    )
    assert "analyze" not in failures
    analysis = conn.execute("SELECT engine, model, degraded FROM analyses").fetchone()
    assert tuple(analysis) == ("anthropic-api", "claude-sonnet-5-5", 0)
    # 記事が 1 件なのでトレンドは LLM を呼ばない(配線は下の digest_stage のテスト)
    ledger = conn.execute("SELECT stage, run_id FROM llm_fallback_calls").fetchall()
    assert [(row["stage"], row["run_id"]) for row in ledger] == [("analyze", "01RUNFB")]

    sent: list[tuple[int, str]] = []

    class Api:
        def send_message(self, chat_id, text, **kwargs):
            sent.append((chat_id, text))
            return 1

    monkeypatch.setattr(run_module, "create_api", lambda env: Api())
    with_telegram = replace(config, telegram=TelegramConfig(owner_user_id=1, owner_chat_id=10))
    run_module.notify_llm_fallback(
        conn, with_telegram, {"TELEGRAM_BOT_TOKEN": "t"}, "01RUNFB", logger
    )
    ((chat_id, text),) = sent
    assert chat_id == 10
    assert "Claude API で代行" in text and "記事の判定: 1 回" in text


def test_fallback_notice_is_quiet_when_unused_or_off(conn, tmp_path, monkeypatch) -> None:
    from dataclasses import replace

    from app import run as run_module
    from app.config import LLMFallbackConfig, TelegramConfig

    sent: list[str] = []  # 送信の失敗は握られるので、例外でなく記録で確かめる

    class Api:
        def send_message(self, chat_id, text, **kwargs):
            sent.append(text)
            return 1

    monkeypatch.setattr(run_module, "create_api", lambda env: Api())
    conn.execute(
        "INSERT INTO llm_fallback_calls (run_id, stage, model, primary_error, ok)"
        " VALUES ('01USED', 'analyze', 'm', 'LLMError', 1)"
    )
    config = replace(
        make_config(tmp_path), telegram=TelegramConfig(owner_user_id=1, owner_chat_id=10)
    )
    env = {"TELEGRAM_BOT_TOKEN": "t"}
    run_module.notify_llm_fallback(conn, config, env, "01USED", logger)  # 予備は無効
    enabled = replace(config, llm_fallback=LLMFallbackConfig(engine="anthropic-api"))
    run_module.notify_llm_fallback(conn, enabled, env, "01OTHER", logger)  # この回は使っていない
    assert sent == []
    run_module.notify_llm_fallback(conn, enabled, env, "01USED", logger)  # 対照: 送る
    assert len(sent) == 1


def test_fallback_notice_send_failure_is_only_logged(conn, tmp_path, monkeypatch, caplog) -> None:
    from dataclasses import replace

    from app import run as run_module
    from app.config import LLMFallbackConfig, TelegramConfig

    conn.execute(
        "INSERT INTO llm_fallback_calls (run_id, stage, model, primary_error, ok)"
        " VALUES ('01RUN', 'dig', 'm', 'LLMError', 1)"
    )

    class Api:
        def send_message(self, chat_id, text, **kwargs):
            raise RuntimeError("送れない")

    monkeypatch.setattr(run_module, "create_api", lambda env: Api())
    config = replace(
        make_config(tmp_path),
        telegram=TelegramConfig(owner_user_id=1, owner_chat_id=10),
        llm_fallback=LLMFallbackConfig(engine="anthropic-api"),
    )
    run_module.notify_llm_fallback(conn, config, {"TELEGRAM_BOT_TOKEN": "t"}, "01RUN", logger)
    assert "予備の利用の知らせを送れない" in caplog.text


@pytest.mark.parametrize("age_minutes", [61, None, 10])
def test_poller_liveness_notice_is_daily_and_only_when_stale(
    conn, tmp_path, monkeypatch, age_minutes
) -> None:
    from dataclasses import replace

    from app import run as run_module
    from app.config import TelegramConfig
    from app.delivery.state import get_state, set_state

    now = datetime(2026, 10, 20, 0, 0, tzinfo=UTC)
    if age_minutes is not None:
        set_state(conn, "poller_last_ok_at", (now - timedelta(minutes=age_minutes)).isoformat())
    sent: list[str] = []

    class Api:
        def send_message(self, chat_id, text):
            sent.append(text)

    monkeypatch.setattr(run_module, "create_api", lambda env: Api())
    config = replace(
        make_config(tmp_path), telegram=TelegramConfig(owner_user_id=1, owner_chat_id=10)
    )
    for _ in range(2):
        run_module.notify_poller_liveness(
            conn,
            config,
            {"TELEGRAM_BOT_TOKEN": "t"},
            "01RUN",
            logger,
            now_fn=lambda: now,
        )
    assert len(sent) == (0 if age_minutes == 10 else 1)
    if sent:
        assert "ボタン、URL、夜の一覧、watchdog" in sent[0]
        assert "runbook §20" in sent[0]
        assert ("記録なし" in sent[0]) == (age_minutes is None)
        assert get_state(conn, run_module.POLLER_LIVENESS_NOTIFIED_DATE_KEY) == "2026-10-20"


def test_unexpected_timer_failure_is_told_once_next_morning(conn, tmp_path, monkeypatch) -> None:
    # GH#731: 受信が動いていても、想定外の例外で失敗したタイマーの名前を翌朝に 1 通だけ知らせる
    from app import run as run_module
    from app.config import TelegramConfig
    from app.delivery import surveys
    from app.delivery.state import set_state

    sent: list[str] = []

    class Api:
        def send_message(self, chat_id, text):
            sent.append(text)

    def broken(*args):
        raise KeyError("title")

    monkeypatch.setattr(run_module, "create_api", lambda env: Api())
    monkeypatch.setattr(surveys, "_notify_failed_updates", broken)
    config = replace(
        make_config(tmp_path), telegram=TelegramConfig(owner_user_id=1, owner_chat_id=10)
    )

    def fail_timer(now: datetime) -> None:
        with pytest.raises(KeyError):
            surveys.run_due_timers(conn, config, Api(), logger, now)

    def morning(day: int, *, receiving: bool = True) -> None:
        now = datetime(2026, 10, day, 6, 40, tzinfo=JST)
        last_ok = now - (timedelta(minutes=1) if receiving else timedelta(hours=2))
        set_state(conn, "poller_last_ok_at", last_ok.isoformat())
        run_module.notify_poller_liveness(
            conn, config, {"TELEGRAM_BOT_TOKEN": "t"}, "01RUN", logger, now_fn=lambda: now
        )

    fail_timer(datetime(2026, 10, 20, 1, 0, tzinfo=JST))
    fail_timer(datetime(2026, 10, 20, 1, 5, tzinfo=JST))
    morning(20)
    morning(20)  # 同じ日の再走
    morning(21)  # 新しい失敗が無い
    assert sent == [
        "受信デーモンの定時の処理が、想定外の例外で失敗しました (最後に失敗した日時): "
        "処理できなかった操作の通知 (10-20 01:05)\n確認と復旧: runbook §20"
    ]

    fail_timer(datetime(2026, 10, 22, 1, 0, tzinfo=JST))
    morning(22, receiving=False)  # 受信も止まっていれば、同じ 1 通に載せる
    assert len(sent) == 2
    assert "ボタン、URL、夜の一覧、watchdog" in sent[1]
    assert "処理できなかった操作の通知 (10-22 01:00)" in sent[1]


def test_outdated_poller_is_told_once_every_morning_until_restart(
    conn, tmp_path, monkeypatch
) -> None:
    # GH#749: 更新の後に入れ直し忘れた poller を、受信が動いていても 1 日 1 通だけ知らせる
    from app import run as run_module
    from app.config import TelegramConfig
    from app.delivery import poller_version
    from app.delivery.state import set_state
    from app.delivery.surveys import set_timer_failures

    checkout = tmp_path / "repo"
    (checkout / "app").mkdir(parents=True)
    (checkout / "migrations").mkdir()
    (checkout / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    code = checkout / "app" / "a.py"
    code.write_text("A = 1\n", encoding="utf-8")
    monkeypatch.setattr(poller_version, "REPO_DIR", checkout)
    sent: list[str] = []

    class Api:
        def send_message(self, chat_id, text):
            sent.append(text)

    monkeypatch.setattr(run_module, "create_api", lambda env: Api())
    config = replace(
        make_config(tmp_path), telegram=TelegramConfig(owner_user_id=1, owner_chat_id=10)
    )

    def start_poller() -> None:
        at = datetime(2026, 10, 19, 21, 0, tzinfo=JST)
        fingerprint = poller_version.code_fingerprint(checkout)
        start = poller_version.PollerStart(at, checkout, fingerprint)
        with (tmp_path / "poller.lock").open("a+") as lock:
            poller_version.record_start(lock, tmp_path / "intel.db", start)

    def morning(day: int, *, receiving: bool = True) -> None:
        now = datetime(2026, 10, day, 6, 40, tzinfo=JST)
        last_ok = now - (timedelta(minutes=1) if receiving else timedelta(hours=2))
        set_state(conn, "poller_last_ok_at", last_ok.isoformat())
        run_module.notify_poller_liveness(
            conn, config, {"TELEGRAM_BOT_TOKEN": "t"}, "01RUN", logger, now_fn=lambda: now
        )

    start_poller()
    morning(20)
    assert sent == []

    code.write_text("A = 2\n", encoding="utf-8")  # 更新したが、入れ直していない
    morning(21)
    morning(21)  # 同じ日の再走
    assert sent == [
        "受信デーモン (poller) が、10-19 21:00 に起動したときのコードのままです。"
        "入れ直すまで、更新した内容がボタンや通知に反映されません。\n確認と復旧: runbook §20"
    ]
    set_timer_failures(conn, {"watchdog": datetime(2026, 10, 22, 1, 0, tzinfo=JST)})
    morning(22, receiving=False)  # ほかの問題と重なれば、同じ 1 通に並べる
    assert len(sent) == 2
    assert "受信できていません" in sent[1]
    assert "10-19 21:00 に起動したときのコードのまま" in sent[1]
    assert "watchdog (10-22 01:00)" in sent[1]

    start_poller()
    morning(23)
    assert len(sent) == 2


def test_told_timer_failure_is_not_repeated_when_date_cannot_be_saved(
    conn, tmp_path, monkeypatch
) -> None:
    # GH#731: 送った後に日付を残せなくても、知らせた失敗は残っていて、翌朝に同じ内容を送らない
    from app import run as run_module
    from app.config import TelegramConfig
    from app.delivery import state
    from app.delivery.surveys import set_timer_failures

    now = datetime(2026, 10, 20, 6, 40, tzinfo=JST)
    sent: list[str] = []

    class Api:
        def send_message(self, chat_id, text):
            sent.append(text)

    def locked(*args):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(run_module, "create_api", lambda env: Api())
    config = replace(
        make_config(tmp_path), telegram=TelegramConfig(owner_user_id=1, owner_chat_id=10)
    )
    state.set_state(conn, "poller_last_ok_at", (now + timedelta(days=1)).isoformat())
    set_timer_failures(conn, {"watchdog": now})

    def morning(at: datetime) -> None:
        run_module.notify_poller_liveness(
            conn, config, {"TELEGRAM_BOT_TOKEN": "t"}, "01RUN", logger, now_fn=lambda: at
        )

    with monkeypatch.context() as m:
        m.setattr(state, "set_state", locked)
        morning(now)
    morning(now + timedelta(days=1))

    assert len(sent) == 1


def test_unreadable_timer_failures_do_not_hide_stopped_poller(conn, tmp_path, monkeypatch) -> None:
    # GH#731: タイマーの失敗の記録が読めなくても、受信停止は知らせる
    from app import run as run_module
    from app.config import TelegramConfig
    from app.delivery.state import set_state
    from app.delivery.surveys import STATE_TIMER_FAILURES, STATE_TIMER_FAILURES_NOTIFIED

    sent: list[str] = []

    class Api:
        def send_message(self, chat_id, text):
            sent.append(text)

    monkeypatch.setattr(run_module, "create_api", lambda env: Api())
    config = replace(
        make_config(tmp_path), telegram=TelegramConfig(owner_user_id=1, owner_chat_id=10)
    )
    set_state(conn, STATE_TIMER_FAILURES, "[1]")
    set_state(conn, STATE_TIMER_FAILURES_NOTIFIED, "{")

    run_module.notify_poller_liveness(conn, config, {"TELEGRAM_BOT_TOKEN": "t"}, "01RUN", logger)

    assert len(sent) == 1 and "ボタン、URL、夜の一覧、watchdog" in sent[0]


def test_poller_liveness_send_failure_is_logged_and_retryable(
    conn, tmp_path, monkeypatch, caplog
) -> None:
    from dataclasses import replace

    from app import run as run_module
    from app.config import TelegramConfig
    from app.delivery.state import get_state

    class Api:
        def send_message(self, chat_id, text):
            raise RuntimeError("送れない")

    monkeypatch.setattr(run_module, "create_api", lambda env: Api())
    config = replace(
        make_config(tmp_path), telegram=TelegramConfig(owner_user_id=1, owner_chat_id=10)
    )
    run_module.notify_poller_liveness(
        conn,
        config,
        {"TELEGRAM_BOT_TOKEN": "t"},
        "01RUN",
        logger,
        now_fn=lambda: datetime(2026, 10, 20, 0, 0, tzinfo=UTC),
    )
    assert "受信デーモンの知らせを送れない" in caplog.text
    assert get_state(conn, run_module.POLLER_LIVENESS_NOTIFIED_DATE_KEY) is None


def test_dig_stage_engine_falls_back_when_enabled(conn, tmp_path, monkeypatch) -> None:
    from app import deepdive
    from app.analysis.fallback import FallbackEngine
    from app.analysis.llm import CodexCliEngine
    from app.config import LLMFallbackConfig
    from app.run import dig_stage

    captured: dict = {}
    monkeypatch.setattr(
        deepdive, "run_dig_stage", lambda *args, **kwargs: captured.update(args=args)
    )
    off = Config(config_dir=tmp_path)
    dig_stage(conn, off, {}, logger, run_id="run-1")
    assert isinstance(captured["args"][2]("medium"), CodexCliEngine)
    on = Config(config_dir=tmp_path, llm_fallback=LLMFallbackConfig(engine="anthropic-api"))
    dig_stage(conn, on, {}, logger, run_id="run-2")
    assert isinstance(captured["args"][2]("medium"), FallbackEngine)


def test_trend_engine_falls_back_when_enabled(conn, tmp_path, monkeypatch) -> None:
    from app.analysis import trend
    from app.analysis.fallback import FallbackEngine
    from app.config import LLMFallbackConfig
    from app.run import digest_stage

    engines: list = []

    def capture(
        conn,
        engine,
        logger,
        run_id=None,
        digest_date=None,
        optional_llm_budget=None,
        fallback_enabled=False,
    ):
        engines.append(engine)
        return None

    monkeypatch.setattr(trend, "synthesize_trend", capture)
    primary = ScriptedEngine(conn)
    for config in (
        make_config(tmp_path),
        Config(
            config_dir=tmp_path,
            obsidian=ObsidianConfig(vault_path=str(tmp_path / "vault")),
            llm_fallback=LLMFallbackConfig(engine="anthropic-api"),
        ),
    ):
        digest_stage(
            conn,
            config,
            {},
            logger,
            run_id="run-1",
            primary=lambda _effort: primary,
            force=True,
        )
    assert engines[0] is primary  # 予備が無効なら主のまま
    assert isinstance(engines[1], FallbackEngine) and engines[1]._primary is primary


@pytest.mark.parametrize(
    ("fallback_engine", "expected_timeout"),
    [("", 120), ("anthropic-api", 75)],
)
def test_digest_stage_passes_fallback_budget_to_trend_timeout(
    conn, tmp_path, monkeypatch, fallback_engine, expected_timeout
) -> None:
    from dataclasses import replace

    from app.analysis.llm import OptionalLLMBudget
    from app.analysis.trend import TrendSummary
    from app.config import LLMFallbackConfig
    from app.run import digest_stage
    from tests.test_ranking import add_analyzed

    item_ids = [add_analyzed(conn, f"https://trend.example/{i}", source_id=1) for i in range(5)]
    conn.executemany(
        "UPDATE analyses SET analyzed_at = ? WHERE item_id = ?",
        [("2026-07-06T00:00:00Z", item_id) for item_id in item_ids],
    )
    timeouts: list[int] = []

    class RecordingEngine:
        name = "codex-cli"
        model = "fake"

        def complete_structured(self, prompt, schema, timeout_s=120):
            timeouts.append(timeout_s)
            assert schema is TrendSummary
            return TrendSummary(themes=[])

    monkeypatch.setattr("app.run.generate_digest", lambda *args, **kwargs: 1)
    config = replace(make_config(tmp_path), llm_fallback=LLMFallbackConfig(engine=fallback_engine))
    digest_stage(
        conn,
        config,
        {},
        logger,
        primary=lambda _effort: RecordingEngine(),
        digest_date="2026-07-06",
        optional_llm_budget=OptionalLLMBudget(300, clock=lambda: 0.0),
    )
    assert timeouts == [expected_timeout]


def test_half_an_emoji_in_the_news_does_not_stop_the_digest(conn, tmp_path) -> None:
    # 片方だけのサロゲートは UTF-8 にできず、保存で落ちる。応答の失敗にして、節だけを省く(GH#887)
    from app.analysis.llm import parse_structured
    from app.run import digest_stage
    from tests.test_ranking import add_analyzed

    ids = [add_analyzed(conn, f"https://trend.example/{i}", source_id=1) for i in range(5)]
    conn.execute("UPDATE analyses SET analyzed_at = '2026-07-06T00:00:00Z'")
    event = {"label": "出来事", "summary": "要約\ud83d。", "item_ids": ids[:1]}

    class HalfEmojiEngine:
        name, model = "codex-cli", "fake"

        def complete_structured(self, prompt, schema, timeout_s=120):
            return parse_structured(json.dumps({"themes": [event]}), schema)

    digest_stage(
        conn,
        make_config(tmp_path),
        {},
        logger,
        primary=lambda _effort: HalfEmojiEngine(),
        digest_date="2026-07-06",
    )
    [row] = conn.execute("SELECT trend_json, item_ids FROM digests").fetchall()
    assert row["trend_json"] is None and json.loads(row["item_ids"])


def test_digest_stage_keeps_one_date_when_jst_day_changes(conn, tmp_path, monkeypatch) -> None:
    from dataclasses import replace

    from app import run as run_module
    from app.analysis.trend import TrendSummary, TrendTheme
    from app.config import FocusConfig
    from app.focus_match import FocusMatch, FocusMatches
    from app.models import FocusEntry
    from tests.test_ranking import add_analyzed

    first_day, next_day = "2026-07-06", "2026-07-07"
    # manual の記事は分析した時刻で期限を見るので、公開の時刻で見る RSS にする
    rss = conn.execute("INSERT INTO sources (type, name) VALUES ('rss', 'day-feed')").lastrowid
    old_items = [
        add_analyzed(conn, f"https://old.example/{i}", source_id=rss, relevance=95)
        for i in range(5)
    ]
    next_item = add_analyzed(conn, "https://next.example/1", source_id=rss, relevance=95)
    conn.executemany(
        "UPDATE analyses SET analyzed_at = ? WHERE item_id = ?",
        [("2026-07-06T00:00:00Z", item_id) for item_id in old_items],
    )
    conn.execute(
        "UPDATE analyses SET analyzed_at = ? WHERE item_id = ?",
        ("2026-07-07T00:00:00Z", next_item),
    )
    # first_day の候補の期限ちょうど。翌日の期限で選ぶと落ちる(GH#777)
    conn.execute("UPDATE items SET published_at = '2026-07-02T15:00:00Z'")
    topic_id = conn.execute("INSERT INTO focus_topics (name) VALUES ('重点')").lastrowid
    monkeypatch.setattr(
        "app.focus.active_focus", lambda db, config: [FocusEntry(topic_id, "重点", 1)]
    )

    clock = {"day": first_day}
    reads: list[str] = []

    def today() -> str:
        reads.append(clock["day"])
        return clock["day"]

    monkeypatch.setattr(run_module, "today_jst", today)
    monkeypatch.setattr("app.analysis.trend.today_jst", today)
    monkeypatch.setattr("app.digest.builder.today_jst", today)
    monkeypatch.setattr("app.ranking.ranker.today_jst", today)

    class AdvancingEngine:
        name = "codex-cli"
        model = "fake"

        def complete_structured(self, prompt, schema, timeout_s=120):
            if schema is TrendSummary:
                assert f"[id={old_items[0]}]" in prompt
                assert f"[id={next_item}]" not in prompt
                clock["day"] = next_day
                return TrendSummary(
                    themes=[TrendTheme(label="出来事", summary="要約", item_ids=[old_items[0]])]
                )
            assert schema is FocusMatches
            return FocusMatches(
                matches=[FocusMatch(item_id=old_items[0], topic_id=topic_id, reason="重点")]
            )

    config = replace(make_config(tmp_path), focus=FocusConfig(enabled=True))
    digest_id = run_module.digest_stage(
        conn, config, {}, logger, primary=lambda _effort: AdvancingEngine()
    )

    digest = conn.execute(
        "SELECT digest_date, trend_json, item_ids FROM digests WHERE id = ?", (digest_id,)
    ).fetchone()
    assert digest["digest_date"] == first_day
    assert old_items[0] in json.loads(digest["item_ids"])
    assert json.loads(digest["trend_json"])["events"][0]["item_ids"] == [old_items[0]]
    assert [
        tuple(row)
        for row in conn.execute("SELECT digest_date, item_id, topic_id FROM focus_matches")
    ] == [(first_day, old_items[0], topic_id)]
    assert clock["day"] == next_day
    assert reads == [first_day]


_HANG_GUARD_SECONDS = 30  # 並行のテストが止まったときだけ効く上限(正否の判定には使わない)


def test_overlapping_analyze_waits_and_keeps_daily_limit(tmp_path, caplog) -> None:
    # GH#334: 朝バッチと intel analyze が重なっても、後の実行は先の実行を待ち、先が分析した
    # 件数を引いた残りの枠だけを分析する(日次の上限を超えず、同じ item を 2 回 LLM に渡さない)。
    # 先の実行を LLM の応答待ちで止め、その間に後の実行を走らせる。後の実行がロックで待ち始めた
    # (修正前は事前選別を済ませて LLM を呼ぶ)のを合図に先の実行を進める。正否は時間に頼らない
    from app.analysis.analyzer import ANALYZE_LOCK_SUFFIX
    from app.run import analyze_stage

    db_path = tmp_path / "intel.db"
    setup = connect(db_path)
    apply_migrations(setup, db_path)
    setup.execute("INSERT INTO sources (type, name) VALUES ('rss', 'feed-a')")
    source_id = setup.execute("SELECT id FROM sources WHERE name = 'feed-a'").fetchone()["id"]

    def add_item(n: int) -> int:
        url = f"https://a.example/{n}"
        item_id = setup.execute(
            "INSERT INTO items (source_id, url, canonical_url, title, content_hash) "
            "VALUES (?, ?, ?, '十分に長い記事タイトルのサンプル', ?)",
            (source_id, url, url, f"sha256:{n}"),
        ).lastrowid
        setup.execute(  # 本文抽出は済ませた(事前選別は抽出を待つ記事を選ばない。GH#340)
            "INSERT INTO documents (item_id, extracted_text, extraction_status, expires_at) "
            "VALUES (?, '本文', 'ok', '2999-01-01T00:00:00Z')",
            (item_id,),
        )
        return item_id

    first_items = [add_item(n) for n in range(2)]
    base = make_config(tmp_path)
    config = Config(
        config_dir=tmp_path,
        analysis=AnalysisConfig(profile_path=base.analysis.profile_path, daily_llm_limit=3),
    )
    first_in_llm = threading.Event()
    release_first = threading.Event()
    lock_wait = threading.Event()  # 後の実行がロックで待ち始めた
    llm_while_held = threading.Event()  # 先の実行が止まっている間に後の実行が LLM を呼んだ
    second_reached = threading.Event()  # 上の 2 つのどちらか(後の実行が判断の所まで来た)
    sent: dict[str, list[int]] = {"first": [], "second": []}

    class PausingEngine:
        name = "codex-cli"
        model = "fake"

        def complete_structured(self, prompt, schema, timeout_s=120):
            ids = [int(i) for i in re.findall(r'<item id="(\d+)">', prompt)]
            name = threading.current_thread().name
            sent[name] += ids
            if name == "first":
                first_in_llm.set()
                assert release_first.wait(_HANG_GUARD_SECONDS)
            elif not release_first.is_set():
                llm_while_held.set()
                second_reached.set()
            return AnalysisBatch(
                results=[
                    ItemAnalysis(
                        item_id=i,
                        title_ja="見出し",
                        summary="要約",
                        relevance=90,
                        category="課題直結",
                        negative=[],
                        novelty="new",
                        topic=f"t{i}",
                        reason="理由",
                        implication="示唆",
                    )
                    for i in ids
                ]
            )

    class LockWaitSignal(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            if record.getMessage() == "別の分析が実行中のため、終わるのを待つ":
                lock_wait.set()
                second_reached.set()

    results: dict[str, object] = {}

    def run() -> None:
        name = threading.current_thread().name
        thread_conn = connect(db_path)
        try:
            results[name] = analyze_stage(
                thread_conn,
                config,
                {},
                logger,
                run_id=name,
                primary=lambda _effort: PausingEngine(),
            )
        except BaseException as e:  # スレッドの例外は本体で検査する
            results[name] = e
        finally:
            thread_conn.close()

    first = threading.Thread(target=run, name="first", daemon=True)
    second = threading.Thread(target=run, name="second", daemon=True)
    signal = LockWaitSignal()
    logger.addHandler(signal)
    lock_path = tmp_path / ("intel.db" + ANALYZE_LOCK_SUFFIX)
    try:
        with caplog.at_level(logging.INFO, logger="test-run"):
            first.start()
            assert first_in_llm.wait(_HANG_GUARD_SECONDS)
            # 先の実行は LLM の応答待ちの間もロックを握っている(別の fd では取れない)
            fd = os.open(lock_path, os.O_WRONLY | os.O_CREAT, 0o600)
            try:
                with pytest.raises(BlockingIOError):
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            finally:
                os.close(fd)
            later_items = [add_item(n) for n in range(2, 4)]  # 先の実行の後に届いた記事
            second.start()
            assert second_reached.wait(_HANG_GUARD_SECONDS)
    finally:
        # 途中の assert で抜けても先の実行を止めたままにせず、起動したスレッドの終わりを待つ
        release_first.set()
        for thread in (first, second):
            if thread.ident is not None:  # 起動前のスレッドは join できない
                thread.join(_HANG_GUARD_SECONDS)
        logger.removeHandler(signal)
    assert not first.is_alive() and not second.is_alive()

    assert not llm_while_held.is_set()
    assert lock_wait.is_set()
    assert results == {
        "first": {
            "analyzed": 2,
            "degraded": 0,
            "review_missing": 0,
            "review_day_start": None,
            "review_day_end": None,
        },
        "second": {
            "analyzed": 1,
            "degraded": 0,
            "review_missing": 0,
            "review_day_start": None,
            "review_day_end": None,
        },  # 上限 3 − 先の 2 = 残り 1
    }
    assert sent["first"] == first_items
    assert len(sent["second"]) == 1 and sent["second"][0] in later_items
    assert setup.execute("SELECT count(*) FROM analyses").fetchone()[0] == 3
    statuses = dict(setup.execute("SELECT id, status FROM items").fetchall())
    assert sorted(statuses.values()) == ["analyzed", "analyzed", "analyzed", "skipped"]
    # 両方の実行が終われば、ロックは放されている
    fd = os.open(lock_path, os.O_WRONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    finally:
        os.close(fd)
    setup.close()


def test_investigation_x_read_needs_x_enabled_and_keys(monkeypatch) -> None:
    # 出来事の調査の X の反応(GH#415 の 3 本目)。X が無効かキーが無ければ読まない
    from dataclasses import replace

    from app.config import XConfig
    from app.connectors import x_search
    from app.connectors.x import XApiSession, XCredentials
    from app.run import _investigation_x_read

    keys = {
        "X_API_KEY": "k",
        "X_API_SECRET": "s",
        "X_ACCESS_TOKEN": "t",
        "X_ACCESS_TOKEN_SECRET": "ts",
    }
    off = Config(config_dir=Path("/nonexistent"))
    on = replace(off, x=XConfig(enabled=True))
    assert _investigation_x_read(off, keys) is None  # [x].enabled = false
    assert _investigation_x_read(on, {**keys, "X_ACCESS_TOKEN": ""}) is None

    sent: list[httpx.Request] = []
    built: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, json={"data": [{"id": "1", "text": "反応"}]})

    def build(env):
        built.append(env)
        return XApiSession(
            client=httpx.Client(transport=httpx.MockTransport(handler)),
            credentials=XCredentials("k", "s", "t", "ts"),
        )

    monkeypatch.setattr(x_search, "build_x_session", build)
    read = _investigation_x_read(on, keys)
    assert built == []  # 依頼の無い実行では X の client を作らない
    start = datetime(2026, 11, 13, tzinfo=UTC)
    end = datetime(2026, 11, 14, tzinfo=UTC)
    for _ in range(2):
        result = read("障害", start=start, end=end, max_results=20)
    assert result.api_reads == 1 and len(sent) == 2 and len(built) == 1


def test_focus_stage_runs_before_extract_only_when_enabled(conn, tmp_path, monkeypatch) -> None:
    # 今の重点(GH#433)は既定で段ごと省く。有効なら extract の前に、朝バッチの
    # run_id と主の作り方で呼ぶ
    from dataclasses import replace

    from app import run as run_module
    from app.config import FocusConfig

    order: list[str] = []
    calls: dict = {}

    def focus_spy(db, config, stage_logger, **kwargs):
        order.append("focus")
        calls.update(kwargs)

    def extract_spy(db, config, http, stage_logger, *, run_id=None, **kwargs):
        order.append("extract")
        return {"ok": 0, "partial": 0, "failed": 0}

    def focus_collect_spy(db, config, http, stage_logger, *, run_id=None):
        # GH#433 の 5 本目: 今の重点の語の HN の検索は、focus の後・extract の前
        order.append("focus_collect")
        calls["collect_run_id"] = run_id
        calls["http"] = http

    monkeypatch.setattr(run_module, "focus_stage", focus_spy)
    monkeypatch.setattr(run_module, "focus_collect_stage", focus_collect_spy)
    monkeypatch.setattr(run_module, "extract_pending", extract_spy)
    primary = ScriptedEngine(conn)
    args = (conn, make_config(tmp_path), {}, {"rss": StaticConnector()}, make_http())
    assert run_pipeline(*args, lambda: primary, logger, "01RUNID") == []
    assert order == ["extract"]

    order.clear()
    http = make_http()
    config = replace(make_config(tmp_path), focus=FocusConfig(enabled=True))
    run_pipeline(
        conn, config, {}, {"rss": StaticConnector()}, http, lambda: primary, logger, "01RUNID"
    )
    assert order == ["focus", "focus_collect", "extract"]
    assert calls["run_id"] == calls["collect_run_id"] == "01RUNID"
    assert calls["primary"]("low") is primary
    assert calls["http"] is http

    order.clear()  # [focus].hn_items = 0 で HN の検索だけを省く
    config = replace(make_config(tmp_path), focus=FocusConfig(enabled=True, hn_items=0))
    run_pipeline(
        conn, config, {}, {"rss": StaticConnector()}, http, lambda: primary, logger, "01RUNID"
    )
    assert order == ["focus", "extract"]


def test_pipeline_shares_optional_llm_budget_and_resets_it_per_run(
    conn, tmp_path, monkeypatch
) -> None:
    from dataclasses import replace

    from app import run as run_module
    from app.config import FocusConfig

    now = {"t": 0.0}
    focus_budgets = []
    trend_budgets = []
    trend_timeouts = []

    def focus_spy(db, config, stage_logger, *, optional_llm_budget, **kwargs):
        focus_budgets.append(optional_llm_budget)
        with optional_llm_budget.measure():
            now["t"] += 200

    def trend_spy(db, engine, stage_logger, *, optional_llm_budget, **kwargs):
        trend_budgets.append(optional_llm_budget)
        trend_timeouts.append(optional_llm_budget.timeout_s(fallback_enabled=False))
        return None

    monkeypatch.setattr(run_module, "focus_stage", focus_spy)
    monkeypatch.setattr("app.analysis.trend.synthesize_trend", trend_spy)
    config = replace(make_config(tmp_path), focus=FocusConfig(enabled=True, hn_items=0))
    args = (conn, config, {}, {"rss": StaticConnector()}, make_http())
    for run_id in ("01RUN1", "01RUN2"):
        assert (
            run_pipeline(
                *args,
                lambda: ScriptedEngine(conn),
                logger,
                run_id,
                force_digest=True,
                clock=lambda: now["t"],
            )
            == []
        )
    assert focus_budgets[0] is trend_budgets[0]
    assert focus_budgets[1] is trend_budgets[1]
    assert focus_budgets[0] is not focus_budgets[1]
    assert trend_timeouts == [50, 50]


def test_all_stages_run_in_the_designed_order(conn, tmp_path, monkeypatch) -> None:
    # 設計 00 §2 の順番の全体(GH#789)。段の中身は記録だけに差し替える
    from app import run as run_module
    from app.config import DigConfig, FocusConfig, TelegramConfig, WeeklyConfig, XSignalsConfig

    stages = {
        "collect": "collect_all",
        "x_signals": "_collect_x_signals",
        "focus": "focus_stage",
        "focus_collect": "focus_collect_stage",
        "extract": "extract_pending",
        "analyze": "analyze_stage",
        "digest": "digest_stage",
        "export": "_export_today",
        "deliver": "_deliver_today",
        "dig": "dig_stage",
        "weekly": "weekly_stage",
        "purge": "purge_expired",
        "backup": "backup_daily",
    }
    order: list[str] = []

    def recorder(stage: str):
        def record(*args, **kwargs) -> dict:
            order.append(stage)
            return {"review_missing": 0, "review_day_start": None, "review_day_end": None}

        return record

    for stage, function in stages.items():
        monkeypatch.setattr(run_module, function, recorder(stage))
    config = replace(
        make_config(tmp_path),
        x_signals=XSignalsConfig(daily_read_cap=5),
        focus=FocusConfig(enabled=True, hn_items=5),
        telegram=TelegramConfig(owner_user_id=1, owner_chat_id=10),
        dig=DigConfig(daily_cap=1),
        weekly=WeeklyConfig(enabled=True),
    )
    failures = run_pipeline(
        conn, config, {}, {}, make_http(), lambda: ScriptedEngine(conn), logger, "01RUNID"
    )
    assert failures == []
    assert order == list(stages)


def test_weekly_stage_runs_before_purge_only_when_enabled(conn, tmp_path, monkeypatch) -> None:
    # 週の仮説の問い(GH#440)は既定で段ごと省く。有効なら purge の前に、朝バッチの run_id と
    # 主の作り方で呼ぶ(日曜かどうかは段の中で決める)
    from dataclasses import replace

    from app import run as run_module
    from app.config import WeeklyConfig

    order: list[str] = []
    calls: dict = {}

    def weekly_spy(db, config, stage_logger, **kwargs):
        order.append("weekly")
        calls.update(kwargs)

    def purge_spy(db, config, stage_logger, *, run_id=None):
        order.append("purge")

    monkeypatch.setattr(run_module, "weekly_stage", weekly_spy)
    monkeypatch.setattr(run_module, "purge_expired", purge_spy)
    primary = ScriptedEngine(conn)
    args = (conn, make_config(tmp_path), {}, {"rss": StaticConnector()}, make_http())
    run_pipeline(*args, lambda: primary, logger, "01RUNID")
    assert order == ["purge"]

    order.clear()
    config = replace(make_config(tmp_path), weekly=WeeklyConfig(enabled=True))
    run_pipeline(
        conn,
        config,
        {},
        {"rss": StaticConnector()},
        make_http(),
        lambda: primary,
        logger,
        "01RUNID",
    )
    assert order == ["weekly", "purge"]
    assert calls["run_id"] == "01RUNID"
    assert calls["primary"]("medium") is primary


def test_pipeline_builds_engines_at_the_effort_each_stage_asks(conn, tmp_path, monkeypatch) -> None:
    # intel run は engine_for_effort を渡し、段が求める effort で主を作る。週の仮説と重点の
    # 照合は medium(GH#440・GH#437)。渡さなければ engine_factory のまま(テストの差し替え)
    from dataclasses import replace

    from app import run as run_module
    from app.config import WeeklyConfig

    primary = ScriptedEngine(conn)
    efforts: list[str] = []

    def weekly_spy(db, config, stage_logger, **kwargs):
        assert kwargs["primary"]("medium") is primary

    def engine_for_effort(effort: str):
        efforts.append(effort)
        return primary

    monkeypatch.setattr(run_module, "weekly_stage", weekly_spy)
    config = replace(make_config(tmp_path), weekly=WeeklyConfig(enabled=True))
    run_pipeline(
        conn,
        config,
        {},
        {"rss": StaticConnector()},
        make_http(),
        lambda: primary,
        logger,
        "01RUNID",
        engine_for_effort=engine_for_effort,
    )
    assert "medium" in efforts


def test_weekly_stage_creates_engine_at_medium_effort(conn, tmp_path, monkeypatch) -> None:
    # 単独の intel weekly --preview は config の主を effort medium で作る
    from app import run as run_module

    made: list[str] = []
    seen: dict = {}

    def fake_create(name, *, model_reasoning_effort="low"):
        made.append(model_reasoning_effort)
        return "engine"

    def fake_run_weekly(db, config, engine, stage_logger, **kwargs):
        seen.update(engine=engine, **kwargs)
        return "result", []

    monkeypatch.setattr("app.analysis.llm.create_engine", fake_create)
    monkeypatch.setattr("app.weekly.run_weekly", fake_run_weekly)
    assert run_module.weekly_stage(conn, make_config(tmp_path), logger, store=False) == (
        "result",
        [],
    )
    assert made == ["medium"]
    assert seen == {"engine": "engine", "run_id": None, "store": False}


def test_focus_llm_failure_does_not_fail_the_run(conn, tmp_path) -> None:
    # 振り分けの失敗は付加機能の失敗として段を止めない(重みの更新だけ進める)
    from dataclasses import replace

    from app.analysis.llm import LLMError
    from app.config import FocusConfig

    class FailingEngine:
        name = "failing"

        def complete_structured(self, prompt, schema, timeout_s=0):
            raise LLMError("down")

    conn.execute(
        "INSERT INTO x_signals (kind, tweet_id, text_excerpt) VALUES ('like', '1', 'post')"
    )
    config = replace(make_config(tmp_path), focus=FocusConfig(enabled=True))
    failures = run_pipeline(
        conn,
        config,
        {},
        {"rss": StaticConnector()},
        make_http(),
        lambda: FailingEngine(),
        logger,
        "01RUNID",
    )
    assert "focus" not in failures
    assert conn.execute("SELECT count(*) FROM focus_evidence").fetchone()[0] == 0


def test_digest_stage_passes_the_current_focus_only_when_enabled(
    conn, tmp_path, monkeypatch
) -> None:
    # GH#433 の 2 本目: [focus] が有効なら、digest 段が今の重点を読んで digest に渡す。読めなくても
    # digest 本体は作る(行を省くだけ)
    from dataclasses import replace

    from app import run as run_module
    from app.config import FocusConfig
    from app.models import FocusEntry

    passed: list = []

    def spy(db, config, stage_logger, **kwargs):
        passed.append(kwargs["focus"])
        return 1

    monkeypatch.setattr("app.digest.builder.generate_digest", spy)
    monkeypatch.setattr(run_module, "generate_digest", spy)
    monkeypatch.setattr("app.analysis.trend.synthesize_trend", lambda *a, **k: None)
    entries = [FocusEntry(1, "話題", 2)]
    monkeypatch.setattr("app.focus.active_focus", lambda db, config: entries)
    primary = lambda _effort: ScriptedEngine(conn)  # noqa: E731

    run_module.digest_stage(conn, make_config(tmp_path), {}, logger, primary=primary)
    enabled = replace(make_config(tmp_path), focus=FocusConfig(enabled=True))
    run_module.digest_stage(conn, enabled, {}, logger, primary=primary)

    def broken(db, config):
        raise sqlite3.OperationalError("no such table")

    monkeypatch.setattr("app.focus.active_focus", broken)
    run_module.digest_stage(conn, enabled, {}, logger, primary=primary)

    assert passed == [None, entries, None]


def test_digest_stage_selects_focus_items_with_the_replaced_digest(
    conn, tmp_path, monkeypatch
) -> None:
    # GH#433 の 4 本目: 重点があれば、digest 段が重点に当たる記事を選んで digest に渡す。
    # --force では、置き換える digest の記事も候補に戻して聞く。選べなくても digest は作る
    from dataclasses import replace

    from app import run as run_module
    from app.config import FocusConfig
    from app.models import FocusEntry

    passed: list = []
    pools: list = []

    def spy(db, config, stage_logger, **kwargs):
        passed.append(kwargs["focus_items"])
        return 1

    monkeypatch.setattr(run_module, "generate_digest", spy)
    monkeypatch.setattr("app.analysis.trend.synthesize_trend", lambda *a, **k: None)
    entries = [FocusEntry(1, "話題", 2)]
    monkeypatch.setattr("app.focus.active_focus", lambda db, config: entries)

    def pool(db, config, *, include_item_ids, digest_date):
        pools.append((digest_date, list(include_item_ids)))
        return ["row"]

    monkeypatch.setattr("app.ranking.focus_pool", pool)
    calls: list = []
    budgets: list = []

    def select(
        db,
        engine,
        stage_logger,
        *,
        digest_date,
        topics,
        pool,
        run_id,
        optional_llm_budget=None,
    ):
        calls.append((engine.effort, [t.topic_id for t in topics], pool))
        budgets.append(optional_llm_budget)
        return {5: 1}

    monkeypatch.setattr("app.focus_match.select_focus_items", select)

    class Engine:
        def __init__(self, effort):
            self.effort = effort

    enabled = replace(make_config(tmp_path), focus=FocusConfig(enabled=True))
    from app.analysis.llm import OptionalLLMBudget

    budget = OptionalLLMBudget(300, clock=lambda: 0.0)
    run_module.digest_stage(conn, enabled, {}, logger, primary=Engine, optional_llm_budget=budget)
    conn.execute(
        "INSERT INTO digests (digest_date, item_ids, item_count, markdown) "
        "VALUES (?, '[7, 8]', 2, 'm')",
        (run_module.today_jst(),),
    )
    run_module.digest_stage(conn, enabled, {}, logger, primary=Engine, force=True)
    today = run_module.today_jst()
    assert pools == [(today, []), (today, [7, 8])]
    assert calls == [("medium", [1], ["row"])] * 2
    assert budgets == [budget, None]
    assert passed == [{5: 1}, {5: 1}]

    # 重点が無い日・無効の日は聞かない。選ぶ途中で失敗しても digest は作る(点を足さない)
    monkeypatch.setattr("app.focus.active_focus", lambda db, config: [])
    run_module.digest_stage(conn, enabled, {}, logger, primary=Engine, force=True)
    run_module.digest_stage(conn, make_config(tmp_path), {}, logger, primary=Engine, force=True)
    monkeypatch.setattr("app.focus.active_focus", lambda db, config: entries)

    def broken(*args, **kwargs):
        raise sqlite3.OperationalError("no such table")

    monkeypatch.setattr("app.ranking.focus_pool", broken)
    run_module.digest_stage(conn, enabled, {}, logger, primary=Engine, force=True)
    assert len(calls) == 2
    assert passed[2:] == [None, None, {}]
