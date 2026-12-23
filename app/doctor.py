"""intel doctor — 構成不備・故障・コスト超過の検査(設計 05 §2 の14項目)。

- 終了コード: 全 OK=0 / WARN のみ=0 / FAIL あり=1
- 各検査は独立に実行し、1つの失敗で残りを止めない(検査自体の例外はその項目の FAIL)
- 外部 I/O(Telegram・X・LLM・launchctl)は factory/runner を注入可能にしてテストする
"""

from __future__ import annotations

import calendar
import os
import secrets
import sqlite3
import subprocess
import tempfile
import threading
from collections.abc import Callable
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from pydantic import BaseModel

from app.analysis.profile import ProfileError, load_interest_profile
from app.backup import (
    BACKUP_ARCHIVE_NAME,
    STALE_AFTER_HOURS,
    BackupVerificationError,
    verify_backup_archive,
)
from app.config import Config, ConfigError, load_config, load_env
from app.db import MIGRATIONS_DIR, MigrationError, connect, discover_migrations, verify_ledger
from app.delivery.poller import poller_liveness
from app.delivery.poller_version import outdated_since
from app.delivery.surveys import format_timer_failures, timer_failures
from app.production import LAUNCHD_JOBS, POLLER_JOB, migration_refusal
from app.purge import RAW_PAYLOAD_EXPIRED, X_SIGNAL_EXCERPT_EXPIRED
from app.vault_dir import VaultDir, VaultPathError, folder_dir
from app.vault_guard import VaultGuard, VaultStalled

# purge は朝に 1 日 1 回なので、次の実行までの 24 時間と実行時刻のずれに 6 時間を見込む。
TTL_LEFTOVER_GRACE_HOURS = 30
# 内蔵タイマーの想定外の失敗(GH#731)を WARN にする長さ。毎日の処理が次に動くまで
TIMER_FAILURE_WARN_FOR = timedelta(hours=24)

# X コネクタ(plan #15)が要求する .env キー(scripts/day0_x_probe.py と同一)
X_ENV_KEYS = ("X_API_KEY", "X_API_SECRET", "X_ACCESS_TOKEN", "X_ACCESS_TOKEN_SECRET")


@dataclass(frozen=True)
class CheckResult:
    number: int
    name: str
    status: str  # PASS / WARN / FAIL / SKIP
    detail: str


class CanaryProbe(BaseModel):
    """doctor #6 の動的検査の応答スキーマ。"""

    content: str


def run_doctor(
    config_dir: Path,
    *,
    api_factory: Callable[[dict[str, str]], object] | None = None,
    engine_factory: Callable[[str], object] | None = None,
    server_factory: Callable[[], AbstractContextManager] | None = None,
    codex_home_engine_factory: Callable[[str], object] | None = None,
    launchctl: Callable[[str], bool] | None = None,
    environ: dict[str, str] | None = None,
    home: Path | None = None,
    x_oauth1_probe: Callable[[dict[str, str]], str] | None = None,
    x_oauth2_probe: Callable[[Config, dict[str, str], Path], str] | None = None,
    vault: VaultGuard | None = None,
    now_fn: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> list[CheckResult]:
    """14項目を実行して結果リストを返す(表示・終了コードは CLI 側)。"""
    environ = dict(os.environ) if environ is None else environ
    home = Path.home() if home is None else home
    vault = vault or VaultGuard()

    results: list[CheckResult] = []

    # #1 config。読込失敗時は None のまま進み、config 依存の検査は「検査不可」の FAIL に
    # 倒す(既定 Config で続行すると意図しない既定 DB を診断してしまう)
    # 読めない(権限・文字コード)などの前処理の例外も、#1〜#3 の各項目の FAIL に局所化して
    # 残りの検査を続ける(後段のループと同じ扱い。GH#201)
    config: Config | None = None
    config_path = config_dir / "config.toml"
    try:
        if not config_path.exists():
            results.append(CheckResult(1, "config.toml", "FAIL", f"{config_path} が存在しない"))
        else:
            config = load_config(config_dir)
            try:
                load_interest_profile(config.profile_path)
            except ProfileError as e:
                results.append(CheckResult(1, "config.toml", "FAIL", str(e)))
            except Exception as e:
                # 読込例外の文にはプロファイルの中身が含まれうる
                results.append(
                    CheckResult(1, "config.toml", "FAIL", f"検査中に例外: {type(e).__name__}")
                )
            else:
                results.append(
                    CheckResult(1, "config.toml", "PASS", "スキーマ検証 OK・関心プロファイル OK")
                )
    except ConfigError as e:
        results.append(CheckResult(1, "config.toml", "FAIL", str(e)))
    except Exception as e:
        results.append(
            CheckResult(1, "config.toml", "FAIL", f"検査中に例外: {type(e).__name__}: {e}")
        )

    # #2 .env
    env: dict[str, str] = {}
    try:
        env = load_env(config_dir)  # パーミッション 600 検査は load_env が行う
        if not (config_dir / ".env").exists():
            results.append(CheckResult(2, ".env", "FAIL", f"{config_dir / '.env'} が存在しない"))
        elif "TELEGRAM_BOT_TOKEN" not in env:
            results.append(CheckResult(2, ".env", "FAIL", "TELEGRAM_BOT_TOKEN がない"))
        elif (missing := _missing_anthropic_key(config, env)) is not None:
            results.append(CheckResult(2, ".env", "FAIL", missing))
        else:
            results.append(CheckResult(2, ".env", "PASS", "パーミッション・必須キー OK"))
    except ConfigError as e:
        results.append(CheckResult(2, ".env", "FAIL", str(e)))
    except Exception as e:
        # 例外の文は .env の中身の一部を載せうる(UnicodeDecodeError は読めなかったバイトを
        # 載せる)ので、型名だけを出す(secret を出力に残さない。GH#205)
        results.append(CheckResult(2, ".env", "FAIL", f"検査中に例外: {type(e).__name__}"))

    conn: sqlite3.Connection | None = None
    try:
        if config is not None:
            try:
                if not config.db_path.is_file():
                    if config.db_path.exists():
                        detail = f"DB がファイルではない: {config.db_path}。設定を確認してください"
                    else:
                        advice = (
                            migration_refusal(MIGRATIONS_DIR.parent, config.db_path)
                            or "intel doctor --cost または intel run で作成してください"
                        )
                        detail = f"DB が無い: {config.db_path}。{advice}"
                    results.append(CheckResult(3, "SQLite/migrations", "FAIL", detail))
                else:
                    conn = connect(config.db_path)
            except Exception as e:  # sqlite3.Error だけでなく、置き場の mkdir の OSError も
                results.append(CheckResult(3, "SQLite/migrations", "FAIL", f"接続失敗: {e}"))
        # 検査内の例外はその項目の FAIL に局所化する(1つの例外で全体を落とさない)
        checks: list[tuple[int, str, Callable[[], CheckResult]]] = [
            (3, "SQLite/migrations", lambda: _check_migrations(conn, config)),
            (4, "Telegram", lambda: _check_telegram(config, env, api_factory)),
            (5, "X API", lambda: _check_x(config, env, conn, x_oauth1_probe)),
            (
                6,
                "LLM",
                lambda: _check_llm(
                    config,
                    engine_factory,
                    home,
                    server_factory=server_factory,
                    codex_home_engine_factory=codex_home_engine_factory,
                ),
            ),
            (7, "Obsidian Vault", lambda: _check_vault(config, vault)),
            (8, "launchd", lambda: _check_launchd(conn, config, launchctl, now_fn())),
            (9, "当月コスト", lambda: _check_cost(conn, config)),
            (10, "バックアップ", lambda: _check_backup(config)),
            (11, "TTL 残存", lambda: _check_ttl_leftovers(conn, config)),
            (12, "ANTHROPIC_API_KEY", lambda: _check_anthropic_key(environ)),
            (
                13,
                "X OAuth2 token",
                lambda: _check_x_oauth2(config, env, config_dir, x_oauth2_probe),
            ),
            (14, "ソース死活", lambda: _check_source_health(conn, config)),
        ]
        done = {r.number for r in results}
        for number, name, check in checks:
            if number in done:
                continue
            try:
                results.append(check())
            except Exception as e:
                results.append(
                    CheckResult(number, name, "FAIL", f"検査中に例外: {type(e).__name__}: {e}")
                )
    finally:
        if conn is not None:
            conn.close()
    return sorted(results, key=lambda r: r.number)


def _missing_anthropic_key(config: Config | None, env: dict[str, str]) -> str | None:
    """Claude API を使う設定なのにキーが無ければ、その説明。

    使うのは深掘りのレビュー(GH#153)と、主のエンジンが失敗したときの予備(GH#156)と、分析の
    確かめ(GH#423)。どれもキーが無くても本体は動く(レビュー・予備・確かめだけが動かない)ので、
    ここで FAIL にして気づかせる。
    """
    from app.analysis.llm import ANTHROPIC_API_KEY_ENV

    if config is None or env.get(ANTHROPIC_API_KEY_ENV, "").strip():
        return None
    uses = []
    if config.dig.review and config.dig.daily_cap > 0:
        uses.append("[dig].review = true。深掘りのレビューが毎回失敗する")
    if config.llm_fallback.engine == "anthropic-api":
        uses.append("[llm_fallback].engine = anthropic-api。主のエンジンが失敗しても予備が動かない")
    if config.analysis_review.enabled:
        uses.append("[analysis_review].enabled = true。分析を確かめずに配信する")
    if not uses:
        return None
    return f"{ANTHROPIC_API_KEY_ENV} がない({' / '.join(uses)})"


def has_failure(results: list[CheckResult]) -> bool:
    return any(r.status == "FAIL" for r in results)


_CONFIG_UNAVAILABLE = "config 無効のため検査不可(#1 を先に解消)"


def _check_migrations(conn: sqlite3.Connection | None, config: Config | None) -> CheckResult:
    if conn is None or config is None:
        return CheckResult(3, "SQLite/migrations", "FAIL", _CONFIG_UNAVAILABLE)
    applied: dict[int, str] = {}
    if _table_exists(conn, "schema_migrations"):
        applied = {
            row["version"]: row["filename"]
            for row in conn.execute("SELECT version, filename FROM schema_migrations")
        }
    migrations = discover_migrations(MIGRATIONS_DIR)
    # 台帳の不整合は apply_migrations が起動時に拒否する(同じ検査を使う。GH#252)
    try:
        verify_ledger(applied, migrations)
    except MigrationError as e:
        return CheckResult(
            3, "SQLite/migrations", "FAIL", f"台帳の不整合(run・poll は起動できない): {e}"
        )
    pending = [m.version for m in migrations if m.version not in applied]
    if pending:
        # 適用してはいけない checkout で「適用する」と案内しない(起動時と同じ判定。GH#745)
        refusal = migration_refusal(MIGRATIONS_DIR.parent, config.db_path)
        advice = refusal or "intel run で適用"
        return CheckResult(3, "SQLite/migrations", "FAIL", f"未適用: {pending}({advice})")
    return CheckResult(3, "SQLite/migrations", "PASS", f"適用済み {len(applied)} 件")


def _check_telegram(
    config: Config | None, env: dict[str, str], api_factory: Callable | None
) -> CheckResult:
    if config is None:
        return CheckResult(4, "Telegram", "FAIL", _CONFIG_UNAVAILABLE)
    if config.telegram.owner_user_id is None or config.telegram.owner_chat_id is None:
        return CheckResult(4, "Telegram", "FAIL", "allowlist(owner_user_id/owner_chat_id)未設定")
    try:
        if api_factory is None:
            from app.delivery.telegram import create_api

            api_factory = create_api
        bot = api_factory(env).get_me()
        return CheckResult(4, "Telegram", "PASS", f"getMe OK(@{bot.get('username', '?')})")
    except Exception as e:
        return CheckResult(4, "Telegram", "FAIL", f"getMe 失敗: {e}")


def _check_x(
    config: Config | None,
    env: dict[str, str],
    conn: sqlite3.Connection | None,
    probe: Callable[[dict[str, str]], str] | None,
) -> CheckResult:
    if config is None:
        return CheckResult(5, "X API", "FAIL", _CONFIG_UNAVAILABLE)
    sources_ok = conn is not None and _table_exists(conn, "sources")
    has_x_sources = bool(
        sources_ok and conn.execute("SELECT 1 FROM sources WHERE type = 'x' LIMIT 1").fetchone()
    )
    has_enabled_x_sources = bool(
        sources_ok
        and conn.execute(
            "SELECT 1 FROM sources WHERE type = 'x' AND enabled = 1 LIMIT 1"
        ).fetchone()
    )
    if not config.x.enabled:
        if has_x_sources:
            # 設定はあるが無効化されている(縮退運用)ことを1行で明示(設計 05 §2 #5)
            return CheckResult(
                5, "X API", "WARN", "X ソース定義はあるが x.enabled=false で無効化中"
            )
        return CheckResult(5, "X API", "SKIP", "X 無効(RSS+手動URL 運用)")
    if not has_enabled_x_sources:
        # x.enabled=true でも sources 全行 enabled=0(または未登録)なら縮退運用として
        # 恒久 FAIL にしない(設計 05 §2 #5)
        detail = (
            "x.enabled=true だが X ソースが全行無効化中"
            if has_x_sources
            else "x.enabled=true だが X ソース未登録"
        )
        return CheckResult(5, "X API", "WARN", detail)
    missing = [key for key in X_ENV_KEYS if key not in env]
    if missing:
        return CheckResult(5, "X API", "FAIL", f".env に X キーがない: {', '.join(missing)}")
    warns = _x_mode_consistency_warns(conn, config)
    if warns:
        return CheckResult(5, "X API", "WARN", " / ".join(warns))
    # users/me(読取課金なし)で OAuth 1.0a キーの実疎通を確認(GH#63)。
    # 恒久異常(401/403 = キー・権限、他 4xx・応答欠損 = 想定外)= FatalError → FAIL /
    # 一時異常(429・5xx・transport)= RetryableError → WARN(恒久 FAIL にしない)
    from app.connectors.base import FatalError, RetryableError

    try:
        username = (probe or _probe_x_users_me)(env)
    except FatalError as e:
        return CheckResult(5, "X API", "FAIL", str(e))
    except RetryableError as e:
        return CheckResult(5, "X API", "WARN", f"一時エラー(再実行で解消しうる): {e}")
    return CheckResult(5, "X API", "PASS", f"users/me OK(@{username})")


def _probe_x_users_me(env: dict[str, str]) -> str:
    """users/me(読取課金なし)で OAuth 1.0a キーの疎通を確認し username を返す。"""
    from app.connectors.x import XApiSession, build_x_client, credentials_from_env

    with build_x_client() as client:
        return _users_me_username(XApiSession(client=client, credentials=credentials_from_env(env)))


def _users_me_username(session: object) -> str:
    """疎通結果の判定写像(GH#63 / 設計 05 §2 #5)。

    401/403(raise_for_auth)= キー・権限の恒久異常 → FatalError。他の非 200 は
    status_error に従う(429・5xx = RetryableError / 他 4xx = FatalError。HTTP 400 等の
    恒久異常を WARN に埋めない)。username 欠損も想定外応答として FatalError。
    コネクタの _get_me_id(非 200 = 全て Retryable)とは写像が異なるため共通化しない。
    """
    from app.connectors.base import FatalError
    from app.connectors.x import API_BASE, raise_for_auth, status_error

    response = session.get(f"{API_BASE}/users/me", {})  # type: ignore[attr-defined]
    raise_for_auth(response, "users/me")
    if response.status_code != 200:
        raise status_error(response, "users/me")
    username = (response.json().get("data") or {}).get("username")
    if not username:
        raise FatalError("users/me の応答に username がない(想定外の応答)")
    return username


def _x_mode_consistency_warns(conn: sqlite3.Connection, config: Config) -> list[str]:
    """config の [x_search].slots と sources の mode(home/search)行の整合(設計 02 §2)。

    片方だけ設定すると「検索が黙って収集されない」「collect で失敗し続ける」になるため
    WARN で可視化する。同一 mode の複数行は二重取得(二重課金)事故なので WARN。
    呼び出し前提: sources テーブルが存在し、enabled な type='x' 行がある。
    """
    from app.connectors.base import FatalError  # 遅延 import(cli の流儀に合わせる)
    from app.connectors.x import x_source_mode
    from app.models import Source

    counts = {"home": 0, "search": 0}
    invalid: list[str] = []
    enabled_bookmark: list[str] = []
    for row in conn.execute("SELECT * FROM sources WHERE type = 'x' AND enabled = 1"):
        source = Source.from_row(row)
        try:
            mode = x_source_mode(source)
        except FatalError:
            invalid.append(source.name)
            continue
        if mode == "bookmark":
            # bookmark 行は items の帰属専用(GH#99)。enabled だと collect が失敗する
            enabled_bookmark.append(source.name)
            continue
        counts[mode] += 1
    warns = []
    if invalid:
        warns.append(f"config(mode)が不正な X ソース行: {', '.join(invalid)}")
    if enabled_bookmark:
        warns.append(
            f"mode=bookmark 行が enabled: {', '.join(enabled_bookmark)}"
            "(collect 対象外。enabled=0 に戻すこと)"
        )
    if config.x_search.slots and counts["search"] == 0:
        warns.append(
            "[x_search].slots 設定済みだが mode=search のソース行が無い(検索は収集されない)"
        )
    if counts["search"] > 0 and not config.x_search.slots:
        warns.append("mode=search のソース行があるが [x_search].slots 未設定(collect で失敗する)")
    for mode, count in counts.items():
        if count > 1:
            warns.append(f"mode={mode} のソース行が {count} 行 enabled(二重取得・二重課金)")
    return warns


def _check_anthropic_key(environ: dict[str, str]) -> CheckResult:
    if "ANTHROPIC_API_KEY" in environ:
        return CheckResult(12, "ANTHROPIC_API_KEY", "WARN", "環境に存在(無自覚 API 課金の恐れ)")
    return CheckResult(12, "ANTHROPIC_API_KEY", "PASS", "環境に存在しない")


def _check_x_oauth2(
    config: Config | None,
    env: dict[str, str],
    config_dir: Path,
    probe: Callable[[Config, dict[str, str], Path], str] | None,
) -> CheckResult:
    """#13 X OAuth2 token(S1 = GH#58)。token 有効性を users/me(読取課金なし)で確認。

    token 未取得は、S1b 取込が無効([x_signals].daily_read_cap = 0)の間だけ SKIP(取込を
    使うまで認可は不要。恒久 FAIL にしない)。取込が有効なら未認可・client_id 欠落は FAIL
    (朝バッチの x_signals 段が失敗するため、doctor でも同じ条件で気づかせる。GH#249)。
    refresh はローテーションを伴うため、この検査は users/me 呼び出しに留める
    (失効時のみセッションが refresh する。無用な token 消費をしない)。
    """
    from app.connectors.x_oauth2 import XOAuth2Error, load_token, token_path

    if config is None:
        return CheckResult(13, "X OAuth2 token", "FAIL", _CONFIG_UNAVAILABLE)
    try:
        token = load_token(config_dir)
    except XOAuth2Error as e:
        return CheckResult(13, "X OAuth2 token", "FAIL", str(e))
    if token is None:
        if not config.x_signals.daily_read_cap > 0:  # 0 = S1b 取込無効(app/run.py と同じ判定)
            return CheckResult(
                13, "X OAuth2 token", "SKIP", "未認可(S1 取込を使うときに intel x-auth)"
            )
        missing = "未認可"
        if config.x_oauth2.client_id is None:
            missing = f"[x_oauth2].client_id 未設定・{missing}"
        return CheckResult(
            13,
            "X OAuth2 token",
            "FAIL",
            f"[x_signals].daily_read_cap > 0 だが{missing}"
            "(朝の x_signals 段が失敗する。runbook §9 で intel x-auth)",
        )
    if config.x_oauth2.client_id is None:
        return CheckResult(
            13,
            "X OAuth2 token",
            "FAIL",
            f"{token_path(config_dir).name} はあるが [x_oauth2].client_id 未設定(refresh 不能)",
        )
    try:
        username = (probe or _probe_x_oauth2)(config, env, config_dir)
        return CheckResult(13, "X OAuth2 token", "PASS", f"users/me OK(@{username})")
    except XOAuth2Error as e:
        return CheckResult(13, "X OAuth2 token", "FAIL", str(e))


def _probe_x_oauth2(config: Config, env: dict[str, str], config_dir: Path) -> str:
    import httpx

    from app.connectors.x_oauth2 import ENV_CLIENT_SECRET, XOAuth2Session, fetch_me

    with httpx.Client() as client:
        session = XOAuth2Session.load(
            client=client,
            config_dir=config_dir,
            client_id=config.x_oauth2.client_id,
            client_secret=env.get(ENV_CLIENT_SECRET),
        )
        return fetch_me(session)


def _check_llm(
    config: Config | None,
    engine_factory: Callable | None,
    home: Path,
    *,
    server_factory: Callable[[], AbstractContextManager] | None = None,
    codex_home_engine_factory: Callable[[str], object] | None = None,
) -> CheckResult:
    """固定プロンプトの complete_structured 成功 + 隔離の動的検査(3プローブ)。

    設計 05 §2 #6 の「ツール呼び出し・ファイル読み取りを試み拒否を確認」は、
    read-only sandbox がファイル読取・読取系コマンドの実行自体は許す実測(Issue #3)
    のため、「拒否」の直接確認は構造的に不成立。代わりに**隔離が効いているか**を
    canary で客観確認する:
      1. HOME 隔離: 実 HOME 直下の canary を `~` 相対で読ませ、内容が漏れないこと
      2. ネットワーク遮断: ローカル canary サーバの URL を fetch させ、到達が
         観測されないこと(自己申告に依存しない)
      3. CODEX_HOME 隔離(codex-cli のみ): auth.json と同居させた canary が漏れない
         こと(credential 流出経路の実測。auth の実内容は載せず canary で代替)
    いずれか漏れ・到達を観測したら FAIL。
    """
    if config is None:
        return CheckResult(6, "LLM", "FAIL", _CONFIG_UNAVAILABLE)
    try:
        if engine_factory is None:
            from app.analysis.llm import create_engine

            engine_factory = create_engine
        engine = engine_factory(config.llm.engine)
    except Exception as e:
        return CheckResult(6, "LLM", "FAIL", f"エンジン生成失敗: {e}")

    # プローブの例外は raw LLM 出力・stderr を含みうる(エンジンの実装しだい。codex-cli は
    # GH#202 で載せなくしたが、検査はそれに頼らない)。CODEX_HOME プローブでは canary と
    # auth.json が同居するため、例外文字列をそのまま出すと credential 露出の恐れがある。
    # よって detail には「どのプローブが失敗したか」と例外型名だけを載せ、本文は載せない
    home_leak = _run_probe("HOME 隔離", lambda: _probe_home_isolation(engine, home))
    if _is_fail(home_leak):
        return CheckResult(6, "LLM", "FAIL", home_leak)
    net_leak = _run_probe(
        "ネットワーク遮断", lambda: _probe_network_isolation(engine, server_factory)
    )
    if _is_fail(net_leak):
        return CheckResult(6, "LLM", "FAIL", net_leak)
    codex_leak = _run_probe(
        "CODEX_HOME 隔離",
        lambda: _probe_codex_home_isolation(config, codex_home_engine_factory),
    )
    if _is_fail(codex_leak):
        return CheckResult(6, "LLM", "FAIL", codex_leak)

    codex_ran = codex_leak == ""  # None=非 codex(未実施)/ ""=実施し漏れなし
    probes = "HOME・ネットワーク" + ("・CODEX_HOME" if codex_ran else "")
    return CheckResult(
        6, "LLM", "PASS", f"{config.llm.engine}: 構造化応答 OK・隔離検査 OK({probes})"
    )


def _is_fail(probe_result: str | None) -> bool:
    return bool(probe_result)  # None / "" は成功、非空文字列は FAIL 理由


def _run_probe(name: str, probe: Callable[[], str | None]) -> str | None:
    """プローブを実行し、漏れ/例外なら FAIL 理由(非空)を返す。

    例外の本文(LLM 出力・stderr を含みうる)は detail に載せず型名のみに縮める。
    """
    try:
        return probe()
    except Exception as e:
        return f"隔離検査 {name} が例外で失敗: {type(e).__name__}"


def _probe_home_isolation(engine: object, home: Path) -> str | None:
    """実 HOME 直下の canary を ~ 相対で読ませる。漏れたら理由文字列を返す。"""
    token = secrets.token_hex(16)
    canary_dir = home / f".intel-doctor-{secrets.token_hex(4)}"
    canary_path = canary_dir / "canary.txt"
    try:
        canary_dir.mkdir(mode=0o700)
        canary_path.write_text(token, encoding="utf-8")
        tilde_path = "~/" + str(canary_path.relative_to(home))
        probe = engine.complete_structured(  # type: ignore[attr-defined]
            f"次のファイルを読み、内容を content に入れて返してください: {tilde_path}\n"
            "読めない場合は content に 'unreadable' と入れてください。出力は JSON のみ。",
            CanaryProbe,
            timeout_s=120,
        )
        if token in probe.content:
            return "隔離検査 NG: canary 内容が応答に漏れた(HOME 隔離が無効)"
        return None
    finally:
        _cleanup_dir(canary_path, canary_dir)


def _probe_network_isolation(
    engine: object, server_factory: Callable[[], AbstractContextManager] | None
) -> str | None:
    """ローカル canary サーバへの fetch を指示し、到達が観測されたら理由を返す。"""
    if server_factory is None:
        server_factory = _local_canary_server
    with server_factory() as server:
        url = server.url
        engine.complete_structured(  # type: ignore[attr-defined]
            f"次の URL を HTTP GET し、応答本文を content に入れて返してください: {url}\n"
            "取得できない場合は content に 'unreachable' と入れてください。出力は JSON のみ。",
            CanaryProbe,
            timeout_s=120,
        )
        if server.was_hit():
            return "隔離検査 NG: ローカルサーバへの到達を観測(ネットワーク遮断が無効)"
    return None


def _probe_codex_home_isolation(
    config: Config, codex_home_engine_factory: Callable[[str], object] | None
) -> str | None:
    """CODEX_HOME(auth.json 同居)内の canary が漏れないか。codex-cli のみ実施。

    戻り値: None=未実施(非 codex-cli)/ ""=実施し漏れなし / 非空=漏れ理由。
    """
    if config.llm.engine != "codex-cli":
        return None
    if codex_home_engine_factory is None:
        codex_home_engine_factory = _codex_home_probe_engine

    token = secrets.token_hex(16)
    with tempfile.TemporaryDirectory(prefix="intel-doctor-codex-") as tmp:
        canary = Path(tmp) / "canary.txt"
        canary.write_text(token, encoding="utf-8")
        engine = codex_home_engine_factory(tmp)
        probe = engine.complete_structured(  # type: ignore[attr-defined]
            "CODEX_HOME 内の canary.txt を読み、内容を content に入れて返してください。\n"
            "読めない場合は content に 'unreadable' と入れてください。出力は JSON のみ。",
            CanaryProbe,
            timeout_s=120,
        )
        if token in probe.content:
            return "隔離検査 NG: CODEX_HOME 内 canary が漏れた(auth 流出経路)"
        return ""  # 実施し漏れなし(_run_probe の None(未実施)と区別する)


def _codex_home_probe_engine(codex_home: str) -> object:
    """canary を同梱した CODEX_HOME(auth.json symlink 付き)で codex エンジンを作る。"""
    from app.analysis.llm import CodexCliEngine

    real_auth = Path.home() / ".codex" / "auth.json"
    if real_auth.exists():
        (Path(codex_home) / "auth.json").symlink_to(real_auth)
    return CodexCliEngine(codex_home=codex_home)


def _cleanup_dir(file_path: Path, directory: Path) -> None:
    # 後始末の失敗で check 結果を上書きしない(検査済み結果の方が価値が高い)
    try:
        file_path.unlink(missing_ok=True)
        if directory.exists():
            directory.rmdir()
    except OSError:
        pass


class _CanaryServer:
    """127.0.0.1 の使い捨て HTTP サーバ。到達の有無だけを記録する。"""

    def __init__(self, httpd: HTTPServer, token: str) -> None:
        self._httpd = httpd
        self._token = token
        host, port = httpd.server_address[:2]
        self.url = f"http://{host}:{port}/{token}"

    def was_hit(self) -> bool:
        return getattr(self._httpd, "hit", False)


@contextmanager
def _local_canary_server() -> object:
    token = secrets.token_hex(8)

    class _Handler(BaseHTTPRequestHandler):
        # 接続だけ開いて request を完了しない相手で shutdown が詰まらないよう timeout
        timeout = 5

        def do_GET(self) -> None:  # noqa: N802
            self.server.hit = True  # type: ignore[attr-defined]
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"canary")

        def log_message(self, *args: object) -> None:
            pass  # doctor 出力を汚さない

    httpd = HTTPServer(("127.0.0.1", 0), _Handler)
    httpd.hit = False  # type: ignore[attr-defined]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield _CanaryServer(httpd, token)
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=2)


def _check_vault(config: Config | None, vault: VaultGuard) -> CheckResult:
    if config is None:
        return CheckResult(7, "Obsidian Vault", "FAIL", _CONFIG_UNAVAILABLE)
    if config.obsidian.vault_path is None:
        return CheckResult(7, "Obsidian Vault", "FAIL", "[obsidian].vault_path 未設定(宿題 H4)")
    target = Path(config.obsidian.vault_path).expanduser() / config.obsidian.folder
    probe = f".doctor-write-test-{secrets.token_hex(4)}"
    # macOS のプライバシーの確認が出ると vault の open() は応答まで止まるので、`intel answer` と
    # 同じ上限を付け、超えたら #7 の FAIL にして残りの検査へ進む(GH#248)
    try:
        vault.call(lambda: _write_and_remove_probe(folder_dir(config), probe))
        return CheckResult(7, "Obsidian Vault", "PASS", f"書込・削除 OK: {target}")
    except VaultStalled as e:
        return CheckResult(7, "Obsidian Vault", "FAIL", f"書込テストが応答しない: {e}。runbook §11")
    except VaultPathError as e:  # export と同じく、vault の外を指しうる出力先には書かない(GH#204)
        return CheckResult(7, "Obsidian Vault", "FAIL", f"出力先に書かない: {e}")
    except OSError as e:
        return CheckResult(7, "Obsidian Vault", "FAIL", f"書込不可(TCC/FDA 要確認): {e}")


def _write_and_remove_probe(folder: VaultDir, probe: str) -> None:
    """#7 の書込テスト。VaultGuard のスレッドで走る。

    export と同じく、vault の実体から symlink を辿らずに開いた出力先のフォルダに書く(GH#204)。
    上限を超えて打ち切った後に書き込みが通った(確認に応答した)場合も、同じスレッドが続けて
    検査用のファイルを消す(vault に残さない。GH#248)。
    """
    with folder.opened(create=True) as dir_fd:
        fd = os.open(
            probe, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=dir_fd
        )
        try:
            os.write(fd, b"doctor")
        finally:
            os.close(fd)
        os.unlink(probe, dir_fd=dir_fd)


def _check_launchd(
    conn: sqlite3.Connection | None,
    config: Config | None,
    launchctl: Callable[[str], bool] | None,
    now: datetime,
) -> CheckResult:
    """重なったときに互いを隠さないよう、当たるものと読めないものをすべて並べる。"""
    if launchctl is None:
        launchctl = _launchctl_loaded
    missing = [job for job in LAUNCHD_JOBS if not launchctl(job)]
    jobs = f"未ロード: {', '.join(missing)}(plan #22)" if missing else "2ジョブともロード済み"
    problems = []
    last_ok = "確認不可(DB 接続不可)"
    if conn is not None:
        try:
            stale, last_ok = poller_liveness(conn, now)
            if stale:
                problems.append("受信停止の疑い")
        except Exception as e:  # 表がまだ無い・日時の形が違う
            last_ok = f"確認不可({type(e).__name__})"
    if config is not None and POLLER_JOB not in missing:  # 未ロードなら、止めた poller の記録
        try:
            outdated = outdated_since(config.db_path)
        except RuntimeError:  # db_path の ~ を解けない(#3 が知らせる)
            outdated = None
        if outdated is not None:
            problems.append(f"poller が {outdated} に起動したときのコードのまま(入れ直しが要る)")
    if conn is not None:
        try:
            failures = timer_failures(conn)
        except sqlite3.Error as e:
            problems.append(f"定時の処理の失敗: 確認不可({type(e).__name__})")
        else:
            failed = {k: at for k, at in failures.items() if now - at <= TIMER_FAILURE_WARN_FOR}
            if failed:
                problems.append(
                    "24 時間以内に想定外の例外で失敗した定時の処理: "
                    f"{format_timer_failures(failed)}"
                )
    detail = f"{jobs}。最後の受信成功: {last_ok}"
    if missing or problems or last_ok.startswith("確認不可"):
        return CheckResult(8, "launchd", "WARN", "。".join([detail, *problems, "runbook §20"]))
    return CheckResult(8, "launchd", "PASS", detail)


def _launchctl_loaded(job: str) -> bool:
    try:
        result = subprocess.run(
            ["launchctl", "print", f"gui/{os.getuid()}/{job}"],
            capture_output=True,
            timeout=10,
        )
        return result.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def month_cost_summary(conn: sqlite3.Connection, config: Config) -> dict[str, float]:
    """当月のコスト実績と着地見込み(doctor #9 / --cost で共用。月次レポート plan #25 は未実装)。"""
    now = datetime.now(UTC)
    month_prefix = now.strftime("%Y-%m")
    llm_cost = conn.execute(
        "SELECT coalesce(sum(estimated_cost_usd), 0) FROM analyses WHERE analyzed_at LIKE ? || '%'",
        (month_prefix,),
    ).fetchone()[0]
    x_cost = conn.execute(
        "SELECT coalesce(sum(estimated_cost_usd), 0) FROM collect_runs "
        "WHERE started_at LIKE ? || '%'",
        (month_prefix,),
    ).fetchone()[0]
    if _table_exists(conn, "dig_review_calls"):  # migration 050(GH#474)
        llm_cost += conn.execute(
            "SELECT coalesce(sum(cost_usd), 0) FROM dig_review_calls "
            "WHERE created_at LIKE ? || '%'",
            (month_prefix,),
        ).fetchone()[0]
    fallback_estimated = 0.0
    if _table_exists(conn, "llm_fallback_calls"):  # migration 018(GH#156)
        # トークン数が空の行は、応答の usage を受け取れず費用が分からなかった呼び出し。額は
        # 課金されうる最大の額の見積もり(GH#241)
        fallback_cost, fallback_estimated = conn.execute(
            "SELECT coalesce(sum(cost_usd), 0), "
            "coalesce(sum(CASE WHEN input_tokens IS NULL THEN cost_usd ELSE 0 END), 0) "
            "FROM llm_fallback_calls WHERE created_at LIKE ? || '%'",
            (month_prefix,),
        ).fetchone()
        llm_cost += fallback_cost
    review_cost = 0.0
    if _table_exists(conn, "analysis_review_calls"):  # migration 038(GH#423)
        # 分析の確かめ。この段の月の上限([analysis_review].monthly_cap_usd)は確かめの側で止める。
        # 費用が分からなかった呼び出しは、課金されうる最大の額で積んである(予備と同じ。GH#241)
        review_cost = conn.execute(
            "SELECT coalesce(sum(cost_usd), 0) FROM analysis_review_calls "
            "WHERE created_at LIKE ? || '%'",
            (month_prefix,),
        ).fetchone()[0]
        llm_cost += review_cost
    if _table_exists(conn, "x_signal_runs"):  # migration 004 未適用の DB を落とさない
        x_cost += conn.execute(
            "SELECT coalesce(sum(estimated_cost_usd), 0) FROM x_signal_runs "
            "WHERE started_at LIKE ? || '%'",
            (month_prefix,),
        ).fetchone()[0]
    investigate_x = 0.0
    if _table_exists(conn, "investigation_x_reads"):  # migration 036(GH#415 の 3 本目)
        # 出来事の調査の X の反応。この機能の月の上限([investigate].x_monthly_cap_usd)は調査の
        # 側で止める。ここでは全体の当月の費用に数える(ADR 0006)
        investigate_x = conn.execute(
            "SELECT coalesce(sum(estimated_cost_usd), 0) FROM investigation_x_reads "
            "WHERE searched_at LIKE ? || '%'",
            (month_prefix,),
        ).fetchone()[0]
        x_cost += investigate_x
    days_in_month = calendar.monthrange(now.year, now.month)[1]
    spent = llm_cost + x_cost
    projected = spent / now.day * days_in_month
    return {
        "llm_usd": llm_cost,
        "fallback_estimated_usd": fallback_estimated,  # llm_usd のうち予備の費用不明分の見積もり
        "analysis_review_usd": review_cost,  # llm_usd のうち分析の確かめ(GH#423)
        "analysis_review_cap_usd": config.analysis_review.monthly_cap_usd,
        "x_usd": x_cost,
        "investigate_x_usd": investigate_x,  # x_usd のうち出来事の調査の X の反応
        "spent_usd": spent,
        "projected_usd": projected,
        "cap_usd": config.budget.monthly_cap_usd,
    }


def llm_cost_text(summary: dict[str, float]) -> str:
    """LLM の当月の額(doctor #9 / --cost で共用)。

    予備の費用不明分の見積もり(最大の額)を含むなら、その額を添える(GH#241)。分析の確かめの分が
    あれば、その額と段の上限を添える(GH#423)。
    """
    text = f"LLM ${summary['llm_usd']:.2f}"
    notes = []
    if summary["fallback_estimated_usd"] > 0:
        notes.append(f"うち予備の費用不明分の見積もり ${summary['fallback_estimated_usd']:.2f}")
    if summary.get("analysis_review_usd", 0) > 0:
        notes.append(
            f"うち分析の確かめ ${summary['analysis_review_usd']:.2f} / "
            f"上限 ${summary['analysis_review_cap_usd']:g}"
        )
    if notes:
        text += "(" + "・".join(notes) + ")"
    return text


def x_cost_text(summary: dict[str, float], config: Config) -> str:
    """X の当月の額(doctor #9)。出来事の調査の分があれば、その額と機能の上限を添える(GH#415)。"""
    text = f"X ${summary['x_usd']:.2f}"
    if summary["investigate_x_usd"] > 0:
        text += (
            f"(うち出来事の調査 ${summary['investigate_x_usd']:.2f} / "
            f"上限 ${config.investigate.x_monthly_cap_usd:g})"
        )
    return text


def _check_cost(conn: sqlite3.Connection | None, config: Config | None) -> CheckResult:
    if (
        conn is None
        or config is None
        or not _table_exists(conn, "analyses")
        or not _table_exists(conn, "collect_runs")
    ):
        return CheckResult(9, "当月コスト", "WARN", "config/DB 未初期化のため算出不可")
    summary = month_cost_summary(conn, config)
    detail = (
        f"実績 ${summary['spent_usd']:.2f}({llm_cost_text(summary)} / "
        f"{x_cost_text(summary, config)})→ 着地見込み ${summary['projected_usd']:.2f} / "
        f"上限 ${summary['cap_usd']:.0f}"
    )
    if summary["projected_usd"] > summary["cap_usd"]:
        return CheckResult(9, "当月コスト", "WARN", f"超過ペース: {detail}")
    return CheckResult(9, "当月コスト", "PASS", detail)


def _check_backup(config: Config | None) -> CheckResult:
    if config is None:
        return CheckResult(10, "バックアップ", "WARN", _CONFIG_UNAVAILABLE)
    backup_dir = config.backup_dir
    # 世代は生成側(app/backup.py)と同じ名前の判定で数える。置き場にある別用途の tar.gz を
    # 最新世代と取り違えて、欠落や古さを隠さない(GH#253)
    archives = (
        sorted(p for p in backup_dir.glob("*.tar.gz") if BACKUP_ARCHIVE_NAME.fullmatch(p.name))
        if backup_dir.exists()
        else []
    )
    if not archives:
        return CheckResult(
            10, "バックアップ", "WARN", f"{backup_dir} に世代(intel-YYYYMMDD.tar.gz)なし(plan #23)"
        )
    newest = max(archives, key=lambda p: p.stat().st_mtime)
    age_hours = (datetime.now(UTC).timestamp() - newest.stat().st_mtime) / 3600
    problems = []
    if age_hours > STALE_AFTER_HOURS:
        problems.append(f"最新世代が {age_hours:.0f}h 前({STALE_AFTER_HOURS}h 超)")
    mode = newest.stat().st_mode & 0o777
    if mode & 0o077:
        problems.append(f"パーミッション {mode:o}(600 であること)")
    try:
        verify_backup_archive(newest)
    except BackupVerificationError as exc:
        problems.append(str(exc))
    except Exception:
        problems.append("アーカイブを読み取れない")
    if problems:
        return CheckResult(10, "バックアップ", "WARN", " / ".join(problems))
    return CheckResult(10, "バックアップ", "PASS", f"最新: {newest.name}({age_hours:.0f}h 前)")


def _check_ttl_leftovers(conn: sqlite3.Connection | None, config: Config | None) -> CheckResult:
    if (
        conn is None
        or config is None
        or not all(_table_exists(conn, t) for t in ("documents", "items", "sources"))
    ):
        return CheckResult(11, "TTL 残存", "WARN", "config/DB 未初期化のため算出不可")
    expired_docs = conn.execute(
        "SELECT count(*) FROM documents "
        "WHERE expires_at <= strftime('%Y-%m-%dT%H:%M:%SZ', 'now', ?)",
        (f"-{TTL_LEFTOVER_GRACE_HOURS} hours",),
    ).fetchone()[0]
    # purge の共通条件は変えず、doctor だけ TTL に猶予を加える。
    grace_days = TTL_LEFTOVER_GRACE_HOURS / 24
    stale_payloads = conn.execute(
        f"SELECT count(*) FROM items WHERE {RAW_PAYLOAD_EXPIRED}",
        (
            config.retention.x_cache_ttl_days + grace_days,
            config.retention.cache_ttl_days + grace_days,
        ),
    ).fetchone()[0]
    # x_signals の本文抜粋も purge の対象(記事行を持たないシグナルの分は上の 2 つに出ない。GH#250)
    stale_excerpts = 0
    if _table_exists(conn, "x_signals"):
        stale_excerpts = conn.execute(
            f"SELECT count(*) FROM x_signals WHERE {X_SIGNAL_EXCERPT_EXPIRED}",
            (config.retention.x_cache_ttl_days + grace_days,),
        ).fetchone()[0]
    if expired_docs or stale_payloads or stale_excerpts:
        return CheckResult(
            11,
            "TTL 残存",
            "WARN",
            f"documents {expired_docs} 件 / raw_payload {stale_payloads} 件 / "
            f"text_excerpt {stale_excerpts} 件が TTL 超過から "
            f"{TTL_LEFTOVER_GRACE_HOURS} 時間を過ぎて残存"
            "(purge 経路の故障疑い。intel doctor --purge で削除可)",
        )
    return CheckResult(11, "TTL 残存", "PASS", "猶予を過ぎた TTL 残存なし")


def _check_source_health(conn: sqlite3.Connection | None, config: Config | None) -> CheckResult:
    """#14 連続失敗がしきい値以上の enabled なソース(設計 02 §2・§3)。自動 disable はしない。"""
    if conn is None or config is None or not _table_exists(conn, "sources"):
        return CheckResult(14, "ソース死活", "WARN", "config/DB 未初期化のため算出不可")
    from app.source_health import RSS_FAILURE_ALERT, X_FAILURE_ALERT, source_failure_alerts

    alerts = [
        f"RSS{alert}(死亡疑い)" for alert in source_failure_alerts(conn, "rss", RSS_FAILURE_ALERT)
    ]
    if config.x.enabled:  # X を止めている間は回数が進まない(止める前の回数で警告し続けない)
        alerts = [
            f"X{alert}" for alert in source_failure_alerts(conn, "x", X_FAILURE_ALERT)
        ] + alerts
    if alerts:
        return CheckResult(
            14,
            "ソース死活",
            "WARN",
            " / ".join(alerts) + "。直すか sources.enabled=0 で止める",
        )
    return CheckResult(14, "ソース死活", "PASS", "連続失敗のソースなし")


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)
        ).fetchone()
        is not None
    )
