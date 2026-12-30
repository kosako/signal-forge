"""intel CLI(Typer)。設計 00 §3。"""

from __future__ import annotations

from app.delivery.poller_version import current_start

# この process が読み込むコードの版。poll が記録する。ほかの読み込みより先に計算する(GH#749)
_START = current_start()

import sqlite3  # noqa: E402
from collections.abc import Callable  # noqa: E402
from pathlib import Path  # noqa: E402

import typer  # noqa: E402

from app.config import DEFAULT_CONFIG_DIR, Config  # noqa: E402

app = typer.Typer(
    name="intel",
    help="個人用インテリジェンスサービス。毎朝のダイジェスト生成パイプライン。",
    no_args_is_help=True,
)

reader_app = typer.Typer(
    help="外のアプリと JSON をやり取りする(list と get は読取専用、apply は DB に書く。ADR 0008)。",
    no_args_is_help=True,
)
app.add_typer(reader_app, name="reader")

# 手動 backfill は日次予算の別枠なので、CLI で費用に直結する件数を制限する(GH#608)。
X_SIGNALS_BACKFILL_MAX_LIMIT = 200
X_SIGNALS_BACKFILL_DEFAULT_LIMIT = 100


def _open_db(ctx: typer.Context, config: Config) -> sqlite3.Connection:
    """DB に書く command の接続。DB が無ければ作り、未適用の migration を適用する(設計 01 §10)。

    command が終わるまで共有ロックを持つ(app.db_lock.db_in_use。設計 05 §1.4)。
    """
    from app.db import apply_migrations, connect
    from app.db_lock import db_in_use

    conn = connect(config.db_path)
    ctx.with_resource(db_in_use(conn))
    apply_migrations(conn, config.db_path)
    return conn


def _build_connectors(config, env: dict[str, str], http, conn, logger=None) -> dict:
    """有効なソース種別のコネクタを組み立てる(合成点)。X は config で有効なときだけ配線。

    import は実行時(他コマンドの --help を httpx 等の重い依存に触れさせない)。
    X の日次の読取上限は同じ日の実行で共有するので、台帳(conn の collect_runs)から当日の
    読取数を出してコネクタに渡す(GH#178)。collect の直前に組み立てること。
    検索の枠は、今の重点で人が承認した 1 本があれば差し替えたもの(GH#433 の 6 本目)。
    """
    from app.connectors.rss import RssConnector

    connectors = {"rss": RssConnector(http)}
    if config.x.enabled:
        from app.connectors.x import XRouter, build_x_connector, has_x_credentials, x_reads_today

        # キー欠落は doctor #5 が WARN。ここでは X を載せず RSS の collect を止めない
        if has_x_credentials(env):
            used = x_reads_today(conn)  # 同じ日(JST)の実行が読んだぶん(GH#178)
            search = None
            if config.x_search.slots:  # slots 空 = 検索無効(設計 02 §2)
                from app.connectors.x_search import build_x_search_connector
                from app.focus_x import effective_slots

                search = build_x_search_connector(
                    effective_slots(conn, config, logger),
                    config.x_search.daily_read_cap,
                    config.x.unit_price_usd,
                    env,
                    reads_used_today=used["search"],
                )
            home = build_x_connector(
                config.x.daily_read_cap,
                config.x.unit_price_usd,
                env,
                reads_used_today=used["home"],
            )
            # type='x' の sources 行は home / search の2種(config.mode で識別)。
            # collect の「type → Connector 1:1」契約は XRouter が保つ
            connectors["x"] = XRouter(home=home, search=search)
    return connectors


@app.command()
def collect(
    ctx: typer.Context,
    config_dir: Path = typer.Option(DEFAULT_CONFIG_DIR, help="config.toml / .env の置き場"),
) -> None:
    """全ソース(X・RSS)から items を取り込む。"""
    from app.collect import collect_all
    from app.config import load_config, load_env
    from app.http import HttpClient
    from app.logs import DEFAULT_LOG_DIR, setup_logging

    config = load_config(config_dir)
    env = load_env(config_dir)
    conn = _open_db(ctx, config)
    logger = setup_logging(DEFAULT_LOG_DIR, "morning.log")
    http = HttpClient()
    collect_all(
        conn,
        lambda: _build_connectors(config, env, http, conn, logger),
        logger,
        resolve_short=http.resolve_short_url,
        limits=config.collect,
    )


@app.command()
def extract(
    ctx: typer.Context,
    config_dir: Path = typer.Option(DEFAULT_CONFIG_DIR, help="config.toml / .env の置き場"),
) -> None:
    """items から本文を抽出して documents を生成する。"""
    from app.config import load_config
    from app.extraction import extract_pending
    from app.http import HttpClient
    from app.logs import DEFAULT_LOG_DIR, setup_logging

    config = load_config(config_dir)
    conn = _open_db(ctx, config)
    logger = setup_logging(DEFAULT_LOG_DIR, "morning.log")
    extract_pending(conn, config, HttpClient(), logger)


@app.command()
def analyze(
    ctx: typer.Context,
    config_dir: Path = typer.Option(DEFAULT_CONFIG_DIR, help="config.toml / .env の置き場"),
) -> None:
    """事前選別+LLM 本分析で analyses を生成する。"""
    from app.config import load_config, load_env
    from app.logs import DEFAULT_LOG_DIR, setup_logging
    from app.run import analyze_stage

    config = load_config(config_dir)
    env = load_env(config_dir)
    conn = _open_db(ctx, config)
    logger = setup_logging(DEFAULT_LOG_DIR, "morning.log")
    counts = analyze_stage(conn, config, env, logger)  # 朝バッチと同じ段の組み立て(GH#206)
    typer.echo(f"analyzed={counts['analyzed']} degraded={counts['degraded']}")


@app.command()
def digest(
    ctx: typer.Context,
    config_dir: Path = typer.Option(DEFAULT_CONFIG_DIR, help="config.toml / .env の置き場"),
    force: bool = typer.Option(False, "--force", help="生成済みでも当日分を置換する"),
) -> None:
    """ランキングして日本語ダイジェスト(digests)を生成する。"""
    from app.config import load_config, load_env
    from app.logs import DEFAULT_LOG_DIR, setup_logging
    from app.run import digest_stage

    config = load_config(config_dir)
    env = load_env(config_dir)
    conn = _open_db(ctx, config)
    logger = setup_logging(DEFAULT_LOG_DIR, "morning.log")
    # 朝バッチと同じ段の組み立て(トレンドの省略・生成済みの skip を含む。GH#206)
    digest_id = digest_stage(conn, config, env, logger, force=force)
    typer.echo("skip(生成済み)" if digest_id is None else f"digest id={digest_id}")


@app.command()
def deliver(
    ctx: typer.Context,
    config_dir: Path = typer.Option(DEFAULT_CONFIG_DIR, help="config.toml / .env の置き場"),
    digest_date: str | None = typer.Option(
        None,
        "--date",
        help="送る digest の日付(YYYY-MM-DD・JST。既定 = 当日)。日をまたいで届かなかった"
        "過去の分を送り直す。台帳にある分は送らない(GH#247)",
    ),
) -> None:
    """当日ダイジェストを Telegram に配信する(--date で過去の未配信の分を送り直す)。"""
    from datetime import datetime

    from app.config import load_config, load_env
    from app.delivery.telegram import create_api, deliver_digest
    from app.jst import today_jst
    from app.logs import DEFAULT_LOG_DIR, setup_logging

    if digest_date is not None:
        # 過去の分は自動で繰り越さず、本人が日付で指定して送る(日次配信の契約と通知の量を
        # 変えない。GH#247)。DB の digest_date と同じ 0 埋めの形に揃えてから引く
        try:
            digest_date = datetime.strptime(digest_date, "%Y-%m-%d").strftime("%Y-%m-%d")
        except ValueError:
            typer.echo(f"--date が不正: {digest_date}(YYYY-MM-DD で指定)", err=True)
            raise typer.Exit(code=1) from None
    config = load_config(config_dir)
    env = load_env(config_dir)
    conn = _open_db(ctx, config)
    logger = setup_logging(DEFAULT_LOG_DIR, "morning.log")
    row = conn.execute(
        "SELECT id FROM digests WHERE digest_date = ?", (digest_date or today_jst(),)
    ).fetchone()
    if row is None:
        if digest_date is None:
            typer.echo("当日の digest が存在しない(先に intel digest を実行)", err=True)
        else:
            typer.echo(f"{digest_date} の digest が存在しない", err=True)
        raise typer.Exit(code=1)
    sent = deliver_digest(conn, config, create_api(env), row["id"], logger)
    typer.echo("配信済み(skip)" if sent == 0 else f"配信完了({sent}通)")


@app.command()
def dig(
    ctx: typer.Context,
    config_dir: Path = typer.Option(DEFAULT_CONFIG_DIR, help="config.toml / .env の置き場"),
) -> None:
    """深掘りキューから本日分を調査し、DeepDive ノート生成+概要カード送信(GH#105)。"""
    from app.config import load_config, load_env
    from app.logs import DEFAULT_LOG_DIR, setup_logging
    from app.run import dig_stage

    config = load_config(config_dir)
    env = load_env(config_dir)
    conn = _open_db(ctx, config)
    logger = setup_logging(DEFAULT_LOG_DIR, "morning.log")
    if config.dig.daily_cap <= 0:
        typer.echo("[dig].daily_cap = 0(調査段は無効)")
        raise typer.Exit(code=0)
    ran = dig_stage(conn, config, env, logger)  # 朝バッチと同じ段の組み立て(GH#206)
    if not ran:  # 同じ候補を 2 度掘らない(GH#196)。先の実行が終われば届く
        typer.echo("別の実行(朝バッチか intel dig)が深掘りを進めているため、何もしなかった")
        return
    typer.echo("dig 完了(生成・送信の内訳はログ参照)")


@app.command(name="dig-now")
def dig_now(
    ctx: typer.Context,
    config_dir: Path = typer.Option(DEFAULT_CONFIG_DIR, help="config.toml / .env の置き場"),
) -> None:
    """今すぐの深掘りの依頼を作り、ノート生成+概要カード送信(GH#388)。poller が起動する。"""
    from ulid import ULID

    from app.config import load_config, load_env
    from app.deepdive import DigError
    from app.logs import DEFAULT_LOG_DIR, setup_logging
    from app.run import dig_now_stage

    config = load_config(config_dir)
    env = load_env(config_dir)
    conn = _open_db(ctx, config)
    # 朝バッチ・poller・answer とはプロセスが別なので、日次ローテーションが競合しないよう分ける
    logger = setup_logging(DEFAULT_LOG_DIR, "dig-now.log")
    if config.dig.daily_cap <= 0:
        typer.echo("[dig].daily_cap = 0(調査段は無効)")
        raise typer.Exit(code=0)
    try:
        ran = dig_now_stage(conn, config, env, logger, run_id=str(ULID()))
    except DigError as e:  # 明朝に回した依頼は知らせ済み。poller の異常終了のログに残す
        typer.echo(str(e), err=True)
        raise typer.Exit(code=1) from None
    if not ran:  # 別の実行が調査段を進めている。依頼はキューに残り、poller が起動し直す
        typer.echo("別の実行が深掘りを進めているため、今は作らなかった")
        return
    typer.echo("dig-now 完了(生成・送信の内訳はログ参照)")


@app.command()
def investigate(
    ctx: typer.Context,
    event: int = typer.Option(
        ..., "--event", min=1, help="今日の IT ニュースの出来事の番号(上から 1, 2, …)"
    ),
    digest_date: str | None = typer.Option(
        None, "--date", help="digest の日付(YYYY-MM-DD・JST。既定 = 当日)"
    ),
    config_dir: Path = typer.Option(DEFAULT_CONFIG_DIR, help="config.toml / .env の置き場"),
) -> None:
    """今日の IT ニュースの出来事を、報じた記事をまとめて調べ、ノートとカードを作る(GH#415)。

    依頼を台帳に積んでから、`intel dig-now` と同じ実行で作る(今すぐの深掘りの依頼も一緒に進む)。
    """
    from datetime import datetime

    from ulid import ULID

    from app.config import load_config, load_env
    from app.deepdive import DigError
    from app.investigate_ledger import cli_investigation_event, request_investigation
    from app.jst import today_jst
    from app.logs import DEFAULT_LOG_DIR, setup_logging
    from app.run import dig_now_stage

    if digest_date is not None:
        try:
            digest_date = datetime.strptime(digest_date, "%Y-%m-%d").strftime("%Y-%m-%d")
        except ValueError:
            typer.echo(f"--date が不正: {digest_date}(YYYY-MM-DD で指定)", err=True)
            raise typer.Exit(code=1) from None
    config = load_config(config_dir)
    env = load_env(config_dir)
    conn = _open_db(ctx, config)
    logger = setup_logging(DEFAULT_LOG_DIR, "dig-now.log")
    if config.dig.daily_cap <= 0:
        typer.echo("[dig].daily_cap = 0(調査段は無効)")
        raise typer.Exit(code=0)
    day = digest_date or today_jst()
    found = cli_investigation_event(conn, day, event)
    if found is None:
        typer.echo(f"{day} の digest に {event} 件目の出来事が無い", err=True)
        raise typer.Exit(code=1)
    digest_id, generation_key, entry = found
    conn.execute("BEGIN IMMEDIATE")
    try:
        outcome = request_investigation(conn, digest_id, generation_key, event, entry)
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    if outcome == "no_sources":
        typer.echo("出来事に材料の記事が無いため、調べられない", err=True)
        raise typer.Exit(code=1)
    if outcome in ("withdrawn", "repeated"):
        typer.echo("取り下げた記事か調査のため、調べられない", err=True)
        raise typer.Exit(code=1)
    if outcome == "done":
        typer.echo("この出来事は調査済み(カードは送ってある)")
        return
    # accepted・requested は作る。running は前の実行が止まったものなら閉じて知らせる。unsent は
    # 作り直さず、台帳のノートとカードの公開・送信を進める(どれも dig-now の実行が行う)
    try:
        ran = dig_now_stage(conn, config, env, logger, run_id=str(ULID()))
    except DigError as e:  # 作れなかった依頼は知らせ済み
        typer.echo(str(e), err=True)
        raise typer.Exit(code=1) from None
    if not ran:
        typer.echo("別の実行が深掘りを進めているため、調査はその実行か次の実行で送る")
        return
    typer.echo("investigate 完了(生成・送信の内訳はログ参照)")


@app.command()
def answer(
    ctx: typer.Context,
    config_dir: Path = typer.Option(DEFAULT_CONFIG_DIR, help="config.toml / .env の置き場"),
) -> None:
    """深掘りカードへの質問に答え、Telegram で返事を送る(GH#126)。take は記録する(GH#106)。"""
    import fcntl
    import os

    from app.analysis.fallback import fallback_engine_factory
    from app.config import load_config, load_env
    from app.delivery.telegram import (
        ANSWER_TEXT_MAX_CHARS,
        create_api,
        format_answer_text,
        is_telegram_configured,
        keep_keyboard,
    )
    from app.dig_answer import answer_pending
    from app.dig_take import record_takes
    from app.logs import DEFAULT_LOG_DIR, setup_logging
    from app.vault_guard import VaultGuard

    config = load_config(config_dir)
    env = load_env(config_dir)
    chat_id = config.telegram.owner_chat_id
    if chat_id is None or not is_telegram_configured(config, env):
        typer.echo("Telegram が未設定のため返事を送れない", err=True)
        raise typer.Exit(code=1)
    lock_path = config.db_path.with_name("answer.lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("w") as lock:
        # 同時に 2 つ走ると同じ質問に 2 回答えうる。後から来た方は何もせず終わる
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            typer.echo("別の answer が実行中")
            return
        # ロックはプロセスの終了まで握る(fd を複製し、with の close では外れないようにする)。
        # vault が止まると、中断できないスレッドが残って後から追記を終えうる。正常の終わりでも
        # 中断(例外)でも、その間に次の answer が同じ take を書かないため(GH#145)
        os.dup(lock.fileno())
        conn = _open_db(ctx, config)
        logger = setup_logging(DEFAULT_LOG_DIR, "answer.log")  # poller.log とはプロセスを分ける
        api = create_api(env)
        # vault へのアクセスは時間の上限つき。止まったら、この実行では vault に触れない(GH#145)
        vault = VaultGuard()
        sent = answer_pending(
            conn,
            config,
            fallback_engine_factory(conn, config, env, logger, stage="answer"),  # GH#156
            lambda reply_to, text, item_id: api.send_message(
                chat_id,
                format_answer_text(text, ANSWER_TEXT_MAX_CHARS),
                reply_markup=None if item_id is None else keep_keyboard(conn, item_id),
                reply_to_message_id=reply_to,
            ),
            logger,
            vault,
        )
        # 返事を送った後に記録する(本人を待たせない)。前回の実行で記録できなかった分も含む
        recorded = record_takes(conn, config, logger, vault)
        if vault.stalled:
            logger.error(
                "vault が応答しなかった(macOS のプライバシーの確認待ちの可能性。runbook §11)",
                extra={"stage": "answer"},
            )
    typer.echo(f"answer 完了(送信 {sent} 通・take の記録 {recorded} 件)")


@app.command()
def translate(
    ctx: typer.Context,
    item: int | None = typer.Option(
        None, "--item", min=1, help="和訳を頼む記事の番号(ダイジェストで送った記事)"
    ),
    config_dir: Path = typer.Option(DEFAULT_CONFIG_DIR, help="config.toml / .env の置き場"),
) -> None:
    """頼まれた記事の和訳を作り、Telegram の記事のメッセージへの返信で送る(GH#719)。"""
    from app.analysis.fallback import fallback_engine_factory
    from app.config import load_config, load_env
    from app.delivery.telegram import DeliveryError, create_api, keep_keyboard
    from app.item_translation import run_translations
    from app.item_translation_ledger import latest_digest_message, request_translation
    from app.logs import DEFAULT_LOG_DIR, setup_logging

    config = load_config(config_dir)
    env = load_env(config_dir)
    chat_id = config.telegram.owner_chat_id
    if chat_id is None:
        typer.echo("Telegram が未設定のため和訳を送れない", err=True)
        raise typer.Exit(code=1)
    try:
        api = create_api(env)  # 依頼を台帳に積む前に、トークンが無ければ止める
    except DeliveryError as e:
        typer.echo(f"和訳を送れない: {e}", err=True)
        raise typer.Exit(code=1) from None
    conn = _open_db(ctx, config)
    if item is not None:
        message_id = latest_digest_message(conn, item)
        if message_id is None:
            typer.echo(f"記事 {item} を送ったダイジェストのメッセージが無い", err=True)
            raise typer.Exit(code=1)
        conn.execute("BEGIN IMMEDIATE")
        try:
            outcome = request_translation(conn, config, item, message_id)
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        if outcome == "unavailable":
            typer.echo("和訳しない記事(日本語の記事・X の投稿・本文が無いか短い記事)", err=True)
            raise typer.Exit(code=1)
        if outcome in ("withdrawn", "repeated"):
            typer.echo("取り下げた記事のため、和訳できない", err=True)
            raise typer.Exit(code=1)
        if outcome == "capped":
            typer.echo(
                f"今日の上限([dig].translation_daily_cap = {config.dig.translation_daily_cap})"
                "に達しているため、受け付けない",
                err=True,
            )
            raise typer.Exit(code=1)
        if outcome == "done":
            typer.echo("この記事の和訳は送ってある")
            return
    logger = setup_logging(DEFAULT_LOG_DIR, "translate.log")  # ほかのプロセスとログを分ける
    ran = run_translations(
        conn,
        config,
        # 予備の台帳(llm_fallback_calls)の段は、同じ prompt を使う深掘りと同じにする
        fallback_engine_factory(conn, config, env, logger, stage="dig"),
        lambda reply_to, text, item_id: api.send_message(
            chat_id,
            text,
            reply_markup=None if item_id is None else keep_keyboard(conn, item_id),
            reply_to_message_id=reply_to,
        ),
        logger,
    )
    if not ran:  # 依頼は台帳に残り、動いている実行が作る
        typer.echo("別の実行が和訳を作っているため、今は作らなかった")
        return
    typer.echo("translate 完了(生成・送信の内訳はログ参照)")


@app.command(name="x-auth")
def x_auth(
    config_dir: Path = typer.Option(DEFAULT_CONFIG_DIR, help="config.toml / .env の置き場"),
) -> None:
    """X OAuth 2.0(PKCE)の認可フローを実行し token を保存する(S1 = GH#58)。"""
    import httpx

    from app.config import load_config, load_env
    from app.connectors.x_oauth2 import (
        ENV_CLIENT_SECRET,
        XOAuth2Session,
        fetch_me,
        run_authorization_flow,
        token_path,
    )

    config = load_config(config_dir)
    env = load_env(config_dir)
    if config.x_oauth2.client_id is None:
        typer.echo(
            "config.toml の [x_oauth2].client_id が未設定"
            "(X developer portal の OAuth 2.0 Client ID。runbook §9)",
            err=True,
        )
        raise typer.Exit(code=1)
    with httpx.Client() as client:
        token = run_authorization_flow(
            client,
            config_dir=config_dir,
            client_id=config.x_oauth2.client_id,
            client_secret=env.get(ENV_CLIENT_SECRET),
            callback_port=config.x_oauth2.callback_port,
            echo=typer.echo,
        )
        # 保存した token で実際に認証できることまで確認して終わる(users/me は読取課金なし)
        session = XOAuth2Session(
            client=client,
            config_dir=config_dir,
            client_id=config.x_oauth2.client_id,
            client_secret=env.get(ENV_CLIENT_SECRET),
            token=token,
        )
        username = fetch_me(session)
    typer.echo(f"認可完了: @{username} / token を保存した({token_path(config_dir)})")


@app.command(name="x-signals")
def x_signals(
    ctx: typer.Context,
    config_dir: Path = typer.Option(DEFAULT_CONFIG_DIR, help="config.toml / .env の置き場"),
    backfill: bool = typer.Option(
        False, "--backfill", help="cold start: kind ごと直近 --limit 件を種に取り込む"
    ),
    limit: int | None = typer.Option(
        None,
        "--limit",
        min=5,
        max=X_SIGNALS_BACKFILL_MAX_LIMIT,
        help="--backfill 時の kind ごと読取上限(5〜200、既定 100。GH#84・GH#608)。"
        "最悪コスト = 3 × limit ×"
        "(単価 + 3 × ユーザーの単価 + 2 × ポストの単価)。expansions の includes を含む"
        "(GH#386。既定の単価で 1 件 $0.044、limit 100 で $13.2、上限 200 で $26.4)",
    ),
    kind: list[str] = typer.Option(
        [],
        "--kind",
        help="対象 kind を限定(bookmark / like / self_rt。複数可・既定 = 全種)。"
        "過去ブックマークの item 化 backfill 等、読取を 1 kind に絞る用途(GH#99)",
    ),
) -> None:
    """X 興味シグナル(🔖ブックマーク・❤️いいね・🔁自RT)を取り込む(S1b = GH#58)。"""
    if not backfill and limit is not None:
        typer.echo("--limit は --backfill と一緒に指定する(--backfill --limit N)", err=True)
        raise typer.Exit(code=1)

    import httpx

    from app.config import load_config, load_env
    from app.connectors.x_oauth2 import ENV_CLIENT_SECRET, XOAuth2Session
    from app.connectors.x_signals import KIND_ENDPOINTS, collect_x_signals

    unknown_kinds = sorted(set(kind) - set(KIND_ENDPOINTS))
    if unknown_kinds:
        typer.echo(
            f"--kind が不正: {', '.join(unknown_kinds)}(有効値: {', '.join(KIND_ENDPOINTS)})",
            err=True,
        )
        raise typer.Exit(code=1)
    from app.logs import DEFAULT_LOG_DIR, setup_logging

    config = load_config(config_dir)
    env = load_env(config_dir)
    if config.x_oauth2.client_id is None:
        typer.echo("[x_oauth2].client_id が未設定(runbook §9 → intel x-auth)", err=True)
        raise typer.Exit(code=1)
    if config.x_signals.daily_read_cap == 0 and not backfill:
        typer.echo(
            "[x_signals].daily_read_cap が 0(取込無効)。有効化は合算予算の再配分"
            "(ADR 0001)、cold start は --backfill(kind ごと直近 --limit 件)",
            err=True,
        )
        raise typer.Exit(code=1)
    conn = _open_db(ctx, config)
    logger = setup_logging(DEFAULT_LOG_DIR, "morning.log")
    with httpx.Client() as client:
        session = XOAuth2Session.load(
            client=client,
            config_dir=config_dir,
            client_id=config.x_oauth2.client_id,
            client_secret=env.get(ENV_CLIENT_SECRET),
        )
        totals = collect_x_signals(
            conn,
            config,
            session,
            logger,
            backfill_limit=(limit if limit is not None else X_SIGNALS_BACKFILL_DEFAULT_LIMIT)
            if backfill
            else None,
            kinds=tuple(kind) or None,
        )
    if totals is None:
        typer.echo("別の実行が収集中のため、x-signals は何もしなかった")
        return
    typer.echo(f"reads={totals['api_reads']} new_signals={totals['new_signals']}")


def _open_readonly(db_path: Path) -> sqlite3.Connection:
    """表示だけの command の接続。DB を作らず、書き込まない。無ければ案内を出して exit 1 で終わる。

    connect()・apply_migrations は、DB の作成・WAL 化・migration の適用で書き込むので使わない。
    path は URI の形に直して渡す(そのまま埋め込むと、名前の `#` や `?` の後ろが切れて別の file を
    開き、読み取り専用の指定も効かなくなる)。
    """
    try:
        conn = sqlite3.connect(f"{db_path.absolute().as_uri()}?mode=ro", uri=True)
    except sqlite3.OperationalError:
        typer.echo(f"DB がまだ無い({db_path})。先に intel run / collect で初期化する", err=True)
        raise typer.Exit(code=1) from None
    conn.row_factory = sqlite3.Row
    return conn


@app.command(name="x-insights")
def x_insights(
    config_dir: Path = typer.Option(DEFAULT_CONFIG_DIR, help="config.toml / .env の置き場"),
) -> None:
    """X 興味シグナルの週次インサイト(常連著者・頻出テーマ。読取専用 = GH#58 S1c)。"""
    from app.config import load_config
    from app.insights import render_insights

    config = load_config(config_dir)
    conn = _open_readonly(config.db_path)
    try:
        typer.echo(render_insights(conn, config))
    except sqlite3.OperationalError as e:
        typer.echo(f"DB が読めない({e})。migration 未適用なら intel run で適用", err=True)
        raise typer.Exit(code=1) from None
    finally:
        conn.close()


@app.command()
def kept(
    config_dir: Path = typer.Option(DEFAULT_CONFIG_DIR, help="config.toml / .env の置き場"),
) -> None:
    """⭐ 保存版にした記事の一覧(読取専用。GH#757)。"""
    from app.config import load_config
    from app.keep_list import render_kept

    config = load_config(config_dir)
    conn = _open_readonly(config.db_path)
    try:
        typer.echo(render_kept(conn, config))
    except sqlite3.OperationalError as e:
        typer.echo(f"DB が読めない({e})。migration 未適用なら intel run で適用", err=True)
        raise typer.Exit(code=1) from None
    finally:
        conn.close()


@app.command()
def withdraw(
    refs: list[str] = typer.Argument(None, metavar="[URL|投稿のID]...", help="いくつでも"),
    item: list[int] = typer.Option([], "--item", help="対象に足す記事の id(items.id)"),
    investigation: list[int] = typer.Option(
        [], "--investigation", help="対象に足す調査の id(news_investigations.id)"
    ),
    week: list[str] = typer.Option(
        [], "--week", help="LLM の問いを対象に足す週(問いを作った日。候補に出る)"
    ),
    write: bool = typer.Option(
        False, "--write", help="報告を見せて確認した後に、取り下げを記録し、文を DB から消す"
    ),
    config_dir: Path = typer.Option(DEFAULT_CONFIG_DIR, help="config.toml / .env の置き場"),
) -> None:
    """取り下げる記事・投稿・調査と、残っている文と候補を見せる(GH#768・設計 01 §6)。

    --write を付けなければ、DB は読むだけ。
    """
    from app.config import load_config
    from app.normalize import UrlError
    from app.withdraw import render_withdraw

    if not (refs or item or investigation or week):
        typer.echo("URL か投稿の ID、--item、--investigation、--week のどれかを渡す", err=True)
        raise typer.Exit(code=2)
    config = load_config(config_dir)
    opened = _file_id(config.db_path)
    conn = _open_readonly(config.db_path)
    try:
        shown = render_withdraw(conn, refs or [], item, investigation, week)
        typer.echo(shown)
    except (UrlError, ValueError) as e:
        typer.echo(f"対象を決められない({e})", err=True)
        raise typer.Exit(code=2) from None
    except sqlite3.OperationalError as e:
        typer.echo(f"DB が読めない({e})。migration 未適用なら intel run で適用", err=True)
        raise typer.Exit(code=1) from None
    finally:
        conn.close()
    if write:
        _write_withdraw(config, opened, shown, refs or [], item, investigation, week)


def _file_id(path: Path) -> tuple[int, int] | None:
    """path にある file を見分ける値。別の file に替わると変わる。無ければ None。"""
    try:
        found = path.stat()
    except OSError:
        return None
    return found.st_dev, found.st_ino


def _write_withdraw(
    config: Config, opened: tuple[int, int] | None, shown: str, *selected: list
) -> None:
    """人が報告を読んだ後に、取り下げを記録し、文を消す。

    opened は報告を作る前の DB の _file_id、selected は render_withdraw に渡した値。
    """
    from datetime import UTC, datetime

    from app.db import MIGRATIONS_DIR, connect, discover_migrations, pending_migrations
    from app.db_lock import db_alone
    from app.delivery.poller_version import may_run_other_code
    from app.withdraw_write import ReportChanged, UnsentDigest, write_withdraw

    def stop(message: str) -> typer.Exit:
        typer.echo(f"{message}。DB には何も書いていない", err=True)
        return typer.Exit(code=1)

    other_code = "受信デーモンが、今と違うコードで動いている。入れ直してからやり直す(runbook §20)"
    if may_run_other_code(config.db_path):
        raise stop(other_code)
    typer.echo("")
    typer.confirm(
        "上の対象を記録し、文を DB から消す。元には戻せない。残したい文と、vault から消すノートの"
        "名前は控えたか",
        abort=True,
    )
    try:
        conn = connect(config.db_path, create=False)
    except sqlite3.DatabaseError as e:
        raise stop(f"DB を開けない({e})。確認を待つ間に、消えたか別のものに替わった") from None
    try:
        with db_alone(conn) as alone:
            # 開いた後に見る。別の DB でも、id と件数が同じなら報告は同じになりうる
            if _file_id(config.db_path) != opened:
                raise stop("確認を待つ間に、DB が別のものに替わった。もう一度、報告から見る")
            if not alone:
                raise stop("別の処理が DB を使っている。終わってからやり直す")
            if may_run_other_code(config.db_path):  # 確認を待つ間に起動した
                raise stop(other_code)
            if pending_migrations(conn, discover_migrations(MIGRATIONS_DIR)):
                raise stop("未適用の migration がある。README の「コードを更新したとき」で適用する")
            written = write_withdraw(conn, shown, datetime.now(UTC), *selected)
    except ReportChanged:
        raise stop("見せた後に、対象か文が変わった。もう一度、報告から見る") from None
    except UnsentDigest as e:
        raise stop(
            f"送り終えていない配信の本文を読めない({e})。今日の分は intel digest --force で"
            "作り直し、前の日の分は intel deliver --date で送り終えてからやり直す(文も届く)"
        ) from None
    finally:
        conn.close()
    rows = "、".join(f"{table} {count} 行" for table, count in written.rows.items())
    typer.echo(f"取り下げを記録し、文を消した({rows or '残っていた文は無い'})")
    if written.unrecorded:
        typer.echo(f"次の投稿は記録できず、また入ることがある: {', '.join(written.unrecorded)}")
    typer.echo(
        "続けて、vault のノート、関心プロファイルに足した 1 行、Telegram に送ったメッセージ、"
        "バックアップを人が消す(設計 01 §6)"
    )
    if written.unreadable:
        dates = ", ".join(written.unreadable)
        typer.echo(f"次の日の配信には、対象の文が残っている: {dates}", err=True)
        raise typer.Exit(code=1)


@reader_app.command(name="list")
def reader_list_command(
    config_dir: Path = typer.Option(DEFAULT_CONFIG_DIR, help="config.toml / .env の置き場"),
    known: typer.FileText | None = typer.Option(
        None,
        encoding="utf-8",
        help="前に受け取った id と rev の JSON。変わった項目だけを出す(- なら標準入力)",
    ),
) -> None:
    """記事・ニュース・深掘り・調査の一覧を JSON で出す(読取専用。GH#763・設計 07)。"""
    from app.reader_list import parse_known, reader_list

    try:
        revs = parse_known(known.read()) if known is not None else None
    except ValueError as e:
        typer.echo(f"--known を読めない({e})", err=True)
        raise typer.Exit(code=2) from None
    _echo_reader_json(config_dir, lambda conn, config: reader_list(conn, config, revs))


@reader_app.command(name="get")
def reader_get_command(
    ids: list[str] = typer.Argument(metavar="ID...", help="reader list の id(いくつでも)"),
    config_dir: Path = typer.Option(DEFAULT_CONFIG_DIR, help="config.toml / .env の置き場"),
) -> None:
    """解説・対訳・和訳・調査の全文と、感想・質問を JSON で出す(読取専用。GH#765・設計 07 §10)。"""
    from app.reader_list import reader_get

    _echo_reader_json(config_dir, lambda conn, config: reader_get(conn, config, ids))


@reader_app.command(name="apply")
def reader_apply_command(
    ctx: typer.Context,
    operations: typer.FileText = typer.Argument(
        metavar="FILE", encoding="utf-8", help="操作の一覧の JSON(- なら標準入力)"
    ),
    config_dir: Path = typer.Option(DEFAULT_CONFIG_DIR, help="config.toml / .env の置き場"),
) -> None:
    """外のアプリの操作をまとめて受け取り、1 件ずつの結果を JSON で出す(GH#824・設計 07 §11)。"""
    import json

    from app.config import load_config
    from app.reader_apply import parse_operations, reader_apply

    try:
        parsed = parse_operations(operations.read())
    except ValueError as e:
        typer.echo(f"操作の一覧を読めない({e})", err=True)
        raise typer.Exit(code=2) from None
    config = load_config(config_dir)
    conn = _open_db(ctx, config)
    try:
        result = reader_apply(conn, config, parsed)
    except sqlite3.OperationalError as e:
        typer.echo(f"途中で止まった({e})。同じ入力でやり直せば、残りが進む", err=True)
        raise typer.Exit(code=1) from None
    finally:
        conn.close()
    typer.echo(json.dumps(result))


def _echo_reader_json(
    config_dir: Path, build: Callable[[sqlite3.Connection, Config], dict]
) -> None:
    import json

    from app.config import load_config

    config = load_config(config_dir)
    conn = _open_readonly(config.db_path)
    try:
        result = build(conn, config)
    except sqlite3.OperationalError as e:
        typer.echo(f"DB が読めない({e})。migration 未適用なら intel run で適用", err=True)
        raise typer.Exit(code=1) from None
    finally:
        conn.close()
    # ASCII だけで出す(別の process から呼ばれ、文字コードの設定が無くても壊れないように)
    typer.echo(json.dumps(result))


@app.command(name="import-explainers")
def import_explainers_command(
    ctx: typer.Context,
    config_dir: Path = typer.Option(DEFAULT_CONFIG_DIR, help="config.toml / .env の置き場"),
    write: bool = typer.Option(False, "--write", help="DB に書き込む(既定は件数を出すだけ)"),
) -> None:
    """これまでの深掘りの解説を vault から DB へ取り込む(1 回だけ。GH#764・runbook §23)。"""
    from app.config import load_config
    from app.note_import import import_explainers
    from app.vault_guard import VaultGuard

    config = load_config(config_dir)
    if config.obsidian.vault_path is None:
        typer.echo("[obsidian].vault_path が未設定", err=True)
        raise typer.Exit(code=1)
    conn = _open_db(ctx, config) if write else _open_readonly(config.db_path)
    try:
        report = import_explainers(conn, config, VaultGuard(), write=write)
    finally:
        conn.close()
    typer.echo(f"{'取り込んだ' if write else '取り込める'}解説: {len(report.imported)} 件")
    for reason, ids in report.skipped.items():
        typer.echo(f"飛ばした: {reason} {len(ids)} 件(dig_results.id: {', '.join(map(str, ids))})")
    if not write:
        typer.echo("DB には書いていない。書き込むには --write を付ける")


@app.command()
def focus(
    ctx: typer.Context,
    config_dir: Path = typer.Option(DEFAULT_CONFIG_DIR, help="config.toml / .env の置き場"),
    update: bool = typer.Option(
        False,
        "--update",
        help="朝バッチの focus 段と同じく、新しいシグナルを振り分けて今の重点を更新し、表示する",
    ),
) -> None:
    """今の重点(興味シグナルから見つけた話題と重み。GH#433)。既定は表示だけ。"""
    from app.config import load_config
    from app.focus import render_focus

    config = load_config(config_dir)
    if update:
        from app.logs import DEFAULT_LOG_DIR, setup_logging
        from app.run import focus_stage

        conn = _open_db(ctx, config)
        logger = setup_logging(DEFAULT_LOG_DIR, "morning.log")
        result = focus_stage(conn, config, logger)  # 朝バッチと同じ段の組み立て(GH#206)
        typer.echo(
            f"signals={result.signals} assigned={result.assigned} new_topics={result.new_topics}"
            + (" llm_failed" if result.llm_failed else "")
        )
    else:
        conn = _open_readonly(config.db_path)
    try:
        x_state = None
        if config.x.enabled and config.x_search.slots:
            from app.focus_x import render_state

            x_state = render_state(conn, config)
        typer.echo(render_focus(conn, config, x_state=x_state))
    except sqlite3.OperationalError as e:
        typer.echo(f"DB が読めない({e})。migration 未適用なら intel run で適用", err=True)
        raise typer.Exit(code=1) from None
    finally:
        conn.close()


@app.command()
def weekly(
    ctx: typer.Context,
    config_dir: Path = typer.Option(DEFAULT_CONFIG_DIR, help="config.toml / .env の置き場"),
    preview: bool = typer.Option(
        False,
        "--preview",
        help="曜日を問わず、今の材料で週の仮説を作って表示する(台帳には残さず、送らない)",
    ),
) -> None:
    """週の仮説の問い(GH#440)。既定は最新の週の問いと答え・補足の表示だけ。"""
    from app.config import load_config
    from app.weekly import render_preview, render_week

    config = load_config(config_dir)
    if preview:
        from app.logs import DEFAULT_LOG_DIR, setup_logging
        from app.run import weekly_stage

        conn = _open_db(ctx, config)
        logger = setup_logging(DEFAULT_LOG_DIR, "morning.log")
        try:
            result, questions = weekly_stage(conn, config, logger, store=False)
        finally:
            conn.close()
        if result.llm_failed:
            typer.echo("LLM の呼び出しに失敗した(morning.log を参照)", err=True)
            raise typer.Exit(code=1)
        if result.skipped:
            typer.echo(f"作らなかった({result.skipped}。材料 {result.signals} 件)")
            return
        typer.echo(render_preview(questions))
        typer.echo(f"(材料 {result.signals} 件・捨てた仮説 {result.dropped} 件)")
        return
    conn = _open_readonly(config.db_path)
    try:
        typer.echo(render_week(conn))
    except sqlite3.OperationalError as e:
        typer.echo(f"DB が読めない({e})。migration 未適用なら intel run で適用", err=True)
        raise typer.Exit(code=1) from None
    finally:
        conn.close()


@app.command()
def poll(
    config_dir: Path = typer.Option(DEFAULT_CONFIG_DIR, help="config.toml / .env の置き場"),
) -> None:
    """受信デーモン(long polling 常駐+内蔵タイマー)。"""
    import fcntl
    import os

    from app.config import load_config, load_env
    from app.db import apply_migrations, connect
    from app.delivery.poller import run_poller
    from app.delivery.poller_version import poller_lock_path, record_start
    from app.delivery.telegram import create_api
    from app.logs import DEFAULT_LOG_DIR, rotate_launchd_log, setup_logging

    rotate_launchd_log(DEFAULT_LOG_DIR, "poller-launchd.log")

    config = load_config(config_dir)
    env = load_env(config_dir)
    lock_path = poller_lock_path(config.db_path)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with os.fdopen(os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600), "r+") as lock:
        os.fchmod(lock.fileno(), 0o600)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            typer.echo("別の poller が実行中", err=True)
            raise typer.Exit(code=1) from None
        try:
            record_start(lock, config.db_path, _START)
        except OSError as e:  # 版を比べられないだけなので、受信は続ける
            typer.echo(f"poller の版を記録できない: {e}", err=True)
        conn = connect(config.db_path)
        try:
            apply_migrations(conn, config.db_path)
            logger = setup_logging(DEFAULT_LOG_DIR, "poller.log")
            run_poller(conn, config, create_api(env), logger)
        finally:
            conn.close()


@app.command()
def run(
    ctx: typer.Context,
    config_dir: Path = typer.Option(DEFAULT_CONFIG_DIR, help="config.toml / .env の置き場"),
    force_digest: bool = typer.Option(False, "--force", help="当日 digest を置換再生成する"),
) -> None:
    """朝バッチ: collect→x_signals→extract→analyze→digest→export→deliver→dig→purge→backup。

    各段を直列実行する。x_signals は config の x_signals.daily_read_cap > 0、dig は
    dig.daily_cap > 0 のときのみ(段の順序の正本は設計 00 §2)。
    """
    from ulid import ULID

    from app.analysis.llm import create_engine
    from app.config import load_config, load_env
    from app.http import HttpClient
    from app.logs import DEFAULT_LOG_DIR, rotate_launchd_log, setup_logging
    from app.run import (
        notify_analysis_review,
        notify_llm_fallback,
        notify_poller_liveness,
        notify_startup_failure,
        run_pipeline,
    )

    rotate_launchd_log(DEFAULT_LOG_DIR, "morning-launchd.log")

    config = load_config(config_dir)
    env = load_env(config_dir)
    try:
        conn = _open_db(ctx, config)
        logger = setup_logging(DEFAULT_LOG_DIR, "morning.log")
    except Exception as e:
        # 段の失敗の通知は全部の段の後に DB を使って送るので、ここで落ちた朝には届かない(GH#751)
        notify_startup_failure(config, env, e)
        raise
    http = HttpClient()
    run_id = str(ULID())  # ログ・digests・analyses を貫通(設計 05 §3)
    failures = run_pipeline(
        conn,
        config,
        env,
        lambda: _build_connectors(config, env, http, conn, logger),
        http,
        lambda: create_engine(config.llm),
        logger,
        run_id,
        force_digest=force_digest,
        # 段が求める effort で主を作る(重点の照合と週の仮説は medium。GH#437・GH#440)
        engine_for_effort=lambda effort: create_engine(config.llm, model_reasoning_effort=effort),
    )
    # 予備(GH#156)を使ったら知らせる。段が成功していても Codex は止まっているため
    notify_llm_fallback(conn, config, env, run_id, logger)
    # 分析の確かめ(GH#423)を経ないまま使った分析が残ったら知らせる。段の失敗にはしないため
    notify_analysis_review(
        conn,
        config,
        env,
        run_id,
        logger,
        missing=failures.review_missing,
        review_day_start=failures.review_day_start,
        review_day_end=failures.review_day_end,
    )
    notify_poller_liveness(conn, config, env, run_id, logger)
    if failures:
        # 朝バッチ失敗通知(設計 05 §4)。通知の失敗は notify 側でログのみに握る
        from app.delivery.surveys import notify_run_failure
        from app.delivery.telegram import create_api, is_telegram_configured

        notified = False
        if is_telegram_configured(config, env):
            try:
                notified = notify_run_failure(
                    conn,
                    config,
                    create_api(env),
                    failures,
                    run_id,
                    logger,
                    digest_held=failures.digest_held,  # GH#191
                    digest_held_date=failures.digest_held_date,  # GH#628
                    deliver_date=failures.deliver_date,  # GH#247
                )
            except Exception as e:  # create_api の設定不備等でも終了コードを汚さない
                logger.error(f"失敗通知を送れない: {e}", extra={"run_id": run_id, "stage": "run"})
        if notified:
            # 材料不足のリプライ指定は、この通知を送れた後に外す(GH#337)。送れなかった日は
            # 指定のまま残し、次の朝の実行がもう一度知らせてから外す
            from app.deepdive import release_material_request

            for candidate in failures.material_requests:
                release_material_request(conn, candidate, logger, run_id)
        typer.echo(f"失敗した段: {', '.join(failures)}(run_id={run_id})", err=True)
        raise typer.Exit(code=1)
    typer.echo(f"run 完了(run_id={run_id})")


@app.command()
def doctor(
    ctx: typer.Context,
    config_dir: Path = typer.Option(DEFAULT_CONFIG_DIR, help="config.toml / .env の置き場"),
    purge: bool = typer.Option(False, "--purge", help="期限切れ削除の単独実行"),
    cost: bool = typer.Option(False, "--cost", help="コスト集計の単発表示"),
) -> None:
    """構成不備・故障・コスト超過の検査(14項目)。終了コード: FAIL あり=1。"""
    from app.config import load_config
    from app.costs import llm_cost_text, month_cost_summary, x_cost_text
    from app.doctor import has_failure, run_doctor
    from app.logs import DEFAULT_LOG_DIR, setup_logging

    if purge or cost:
        from app.purge import purge_expired

        config = load_config(config_dir)
        conn = _open_db(ctx, config)
        if purge:
            logger = setup_logging(DEFAULT_LOG_DIR, "morning.log")
            counts = purge_expired(conn, config, logger)
            typer.echo(
                f"purge 完了: documents {counts['documents_deleted']} 件削除 / "
                f"raw_payload {counts['raw_payload_nullified']} 件 / "
                f"text_excerpt {counts['x_signal_excerpts_nullified']} 件 NULL 化"
            )
        if cost:
            summary = month_cost_summary(conn, config)
            typer.echo(
                f"当月実績 ${summary['spent_usd']:.2f}"
                f"({llm_cost_text(summary)} / {x_cost_text(summary, config)})\n"
                f"着地見込み ${summary['projected_usd']:.2f} / 上限 ${summary['cap_usd']:g}"
            )
        return

    results = run_doctor(config_dir)
    icons = {"PASS": "✅", "WARN": "⚠️ ", "FAIL": "❌", "SKIP": "⏭ "}
    for r in results:
        typer.echo(f"#{r.number:>2} {icons[r.status]} [{r.status}] {r.name}: {r.detail}")
    if has_failure(results):
        raise typer.Exit(code=1)


def main() -> None:
    from app.config import ConfigError

    try:
        app()
    except ConfigError as e:
        # 設定の不備(config.toml の欠落を含む。GH#338)は traceback でなく、どのファイルの
        # 何が悪いかを 1 行で出して止める。各コマンドは DB に接続する前に設定を読む
        typer.echo(f"設定エラー: {e}", err=True)
        raise SystemExit(1) from None


# poller が `python -m app.cli answer`(GH#126)と `python -m app.cli dig-now`(GH#388)で起動する
if __name__ == "__main__":
    main()
