"""intel run — 朝バッチの直列実行(設計 00 §2・§6)。

順序: collect → x_signals(cap > 0 のときのみ。GH#58 S1b)→ focus([focus].enabled の
ときのみ。GH#433)→ focus_collect(focus があり [focus].hn_items > 0 のときのみ。GH#433 の 5 本目)
→ extract → analyze → digest → export → deliver → dig(cap > 0 のときのみ。GH#105)→ weekly
([weekly].enabled のときのみ。作るのは日曜だけ。GH#440)→ purge → backup(backup は設計 05 §5 の
「朝バッチ末尾」)。focus を x_signals の後に置くのは、その朝に
取り込んだシグナルも数えるため。focus_collect を focus の後・extract の前に置くのは、その朝の
今の重点で検索し、取り込んだ記事を同じ実行で分析するため。dig を deliver の後に置くのは、
ダイジェスト配信を深掘り生成(分オーダー)で遅らせないため。purge より前なのは
X 由来 documents の TTL 失効前に本文を材料として使うため。
原則「段ごとに局所化し、進めるものは進め、止まったことは必ず通知する」:
段の失敗はその段で捕捉して記録し、後続の段は実行する。失敗が1つでもあれば
呼び出し側(CLI)は非0で終了する(朝バッチ失敗通知 = 設計 05 §4 の入口)。
analyze 段か extract 段が失敗して載せる記事が無い日は、空の digest を確定しない(障害の空。
GH#191。extract 段が落ちた日は、事前選別が抽出を待つ記事を選ばないので空になりうる。GH#340)。
export・deliver は当日分を扱わず、同じ日の再走で作って配信する。
analyze・digest・dig の段の組み立てと実行(analyze_stage・digest_stage・dig_stage)は、
単独の CLI(`intel analyze` / `digest` / `dig`)も同じものを呼ぶ(GH#206)。段の失敗の局所化は
run_pipeline に、CLI の表示は cli.py に残す。
"""

from __future__ import annotations

import contextlib
import json
import logging
import sqlite3
import sys
import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from app.analysis.fallback import run_fallback_notice
from app.analysis.llm import AnthropicApiEngine, LLMEngine, OptionalLLMBudget
from app.backup import backup_daily, record_backup_ok
from app.collect import collect_all
from app.config import AnthropicApiConfig, Config
from app.connectors.base import Connector
from app.db import MigrationRefusedError
from app.delivery.poller import poller_liveness
from app.delivery.telegram import create_api, deliver_digest, is_telegram_configured
from app.digest.builder import DigestHeldError, generate_digest
from app.export import export_digest, export_pending_notes
from app.extraction import extract_pending
from app.http import HttpClient
from app.jst import JST, today_jst
from app.purge import purge_expired
from app.vault_guard import VaultGuard

# 通常の export は 1 秒未満。同期フォルダでも 60 秒で見切り、朝の配信を遅らせ続けない。
EXPORT_STAGE_TIMEOUT_S = 60.0

if TYPE_CHECKING:
    from app.connectors.x_search import XPostsResult
    from app.deepdive import DigCandidate
    from app.focus import FocusRunResult
    from app.investigate import XRead
    from app.models import FocusEntry
    from app.weekly import Question, WeeklyRunResult


class RunFailures(list[str]):
    """run_pipeline の結果。失敗した段の名前の一覧(空 = 全段成功)。

    digest_held: analyze 段か extract 段の失敗で載せる記事が無く、当日の digest を確定しなかった
    (GH#191・GH#340)。
    digest 段が DigestHeldError を受けたときだけ立てる。当日の行の有無からは推し量らない
    (実行の途中で JST の日付が変わると、作った digest を保留と取り違えるため)。
    digest_held_date: 保留した digest の対象日。通知の時点の日付からは推し量らない。
    deliver_date: deliver 段が送ろうとした digest の日付(GH#247)。失敗通知が、日をまたいだ
    ときの送り直し方(`intel deliver --date`)をこの日付で添える。通知は全段の後なので、
    その時点の日付からは推し量らない。deliver 段が digest を引けなかった実行は None。
    material_requests: dig 段が材料不足で掘れなかったリプライ指定(GH#337)。失敗の通知を
    送れた後に、CLI が指定を外す(app.deepdive.release_material_request)。
    review_missing: この実行の分析の確かめで、応答に結果が無かった件数。
    朝の知らせに渡すため、台帳から後で推測しない。
    review_day_start / review_day_end: 確かめで扱った日付範囲。確かめが動かなければ None。
    """

    digest_held: bool = False
    digest_held_date: str | None = None
    deliver_date: str | None = None
    material_requests: tuple[DigCandidate, ...] = ()
    review_missing: int = 0
    review_day_start: str | None = None
    review_day_end: str | None = None


def run_pipeline(
    conn: sqlite3.Connection,
    config: Config,
    env: dict[str, str],
    connectors: dict[str, Connector] | Callable[[], dict[str, Connector]],
    http: HttpClient,
    engine_factory: Callable[[], LLMEngine],
    logger: logging.Logger,
    run_id: str,
    *,
    force_digest: bool = False,
    engine_for_effort: Callable[[str], LLMEngine] | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> RunFailures:
    """全段を直列実行し、失敗した段の名前リストを返す(空 = 全段成功。保留は digest_held)。

    engine_for_effort は、段が求める effort で主のエンジンを作る関数(CLI の intel run が渡す)。
    渡さなければ、どの effort でも engine_factory() を使う(テストで主を差し替えられる。設計 00 §5)。
    """
    failures = RunFailures()
    pre_delivery_deadline = clock() + config.run.pre_delivery_budget_s
    optional_llm_budget = OptionalLLMBudget(config.run.optional_llm_budget_s, clock=clock)

    def primary(effort: str) -> LLMEngine:
        # analyze・トレンド・focus は low、重点の照合と週の仮説は medium を求める(GH#437・GH#440)。
        # 予備(GH#156)が包む主もこの作り方。dig は config の主を effort 可変で自分で作る
        if engine_for_effort is not None:
            return engine_for_effort(effort)
        return engine_factory()

    def stage(name: str, action: Callable[[], object]) -> None:
        try:
            action()
        except Exception as e:
            failures.append(name)
            logger.error(
                f"{name} 段が失敗(後続の段は継続): {type(e).__name__}: {e}",
                extra={"run_id": run_id, "stage": name},
                exc_info=True,  # 障害調査用に traceback を JSON ログへ残す
            )

    def optional_stage(name: str, action: Callable[[], object]) -> None:
        if clock() >= pre_delivery_deadline:
            logger.warning(
                f"{name} 段は通算期限({config.run.pre_delivery_budget_s} 秒)を過ぎたため省略",
                extra={"run_id": run_id, "stage": name},
            )
        else:
            stage(name, action)

    stage(
        "collect",
        lambda: collect_all(
            conn,
            connectors,
            logger,
            run_id=run_id,
            resolve_short=http.resolve_short_url,
            limits=config.collect,
            clock=clock,
            pre_delivery_deadline=pre_delivery_deadline,
        ),
    )
    if config.x_signals.daily_read_cap > 0:  # 0 = S1b 取込無効(段ごと省く)
        optional_stage("x_signals", lambda: _collect_x_signals(conn, config, env, logger, run_id))
    if config.focus.enabled:
        optional_stage(
            "focus",
            lambda: focus_stage(
                conn,
                config,
                logger,
                run_id=run_id,
                primary=primary,
                optional_llm_budget=optional_llm_budget,
            ),
        )
        if config.focus.hn_items > 0:  # 今の重点の語の HN の検索(GH#433 の 5 本目)。0 で省く
            optional_stage(
                "focus_collect",
                lambda: focus_collect_stage(conn, config, http, logger, run_id=run_id),
            )
    stage(
        "extract",
        lambda: extract_pending(
            conn,
            config,
            http,
            logger,
            run_id=run_id,
            clock=clock,
            pre_delivery_deadline=pre_delivery_deadline,
        ),
    )

    def analyze() -> None:
        review_day_start = today_jst()
        counts = analyze_stage(
            conn,
            config,
            env,
            logger,
            run_id=run_id,
            primary=primary,
            clock=clock,
            pre_delivery_deadline=pre_delivery_deadline,
            review_day_start=review_day_start,
        )
        failures.review_missing = counts["review_missing"]
        failures.review_day_start = counts["review_day_start"]
        failures.review_day_end = counts["review_day_end"]

    stage("analyze", analyze)

    digest_date: str | None = None

    def digest() -> None:
        nonlocal digest_date
        target_date = today_jst()
        try:
            digest_stage(
                conn,
                config,
                env,
                logger,
                run_id=run_id,
                primary=primary,
                force=force_digest,
                digest_date=target_date,
                # extract 段が落ちた日も障害の空になりうる。事前選別は抽出を待つ記事を本文なしで
                # 選ばないため(GH#340)
                hold_if_empty="analyze" in failures or "extract" in failures,
                optional_llm_budget=optional_llm_budget,
            )
            digest_date = target_date
        except DigestHeldError as e:
            # 障害の空。段の失敗にはしない(原因の analyze・extract 段の失敗として通知する。GH#191)
            failures.digest_held = True
            failures.digest_held_date = target_date
            logger.warning(
                f"{e}(復旧後に同じ日の intel run で作る)",
                extra={"run_id": run_id, "stage": "digest"},
            )

    stage("digest", digest)
    # 障害で当日の digest を確定しなかった日は、export・deliver が当日分を扱わない(GH#191)
    stage(
        "export",
        lambda: _export_today(
            conn,
            config,
            logger,
            run_id,
            held=failures.digest_held,
            digest_date=digest_date,
        ),
    )
    if is_telegram_configured(config, env):
        stage(
            "deliver",
            lambda: _deliver_today(
                conn,
                config,
                env,
                logger,
                run_id,
                failures,
                digest_date=digest_date,
            ),
        )
    else:
        # 完全未設定 = M2a 前の未セットアップ。欠落検知は doctor #4 の責務(設計 05 §2)
        logger.warning(
            "Telegram 未設定のため deliver 段を skip",
            extra={"run_id": run_id, "stage": "deliver"},
        )

    def dig() -> None:
        from app.deepdive import DigError

        try:
            dig_stage(conn, config, env, logger, run_id=run_id)
        except DigError as e:
            # 材料不足の指定は、失敗の通知を送れた後に外す(GH#337)。段の失敗としては同じく記録する
            failures.material_requests = e.material_requests
            raise

    if config.dig.daily_cap > 0:  # 0 = 調査段無効(段ごと省く。x_signals と同じ流儀)
        stage("dig", dig)
    if config.weekly.enabled:  # 週の仮説の問い(GH#440)。作るのは日曜だけ(段の中で決める)
        stage("weekly", lambda: weekly_stage(conn, config, logger, run_id=run_id, primary=primary))
    stage("purge", lambda: purge_expired(conn, config, logger, run_id=run_id))

    def backup() -> None:
        backup_daily(conn, config, logger, run_id=run_id)
        record_backup_ok(conn, logger, run_id=run_id)

    stage("backup", backup)

    logger.info(
        "run 完了",
        extra={"run_id": run_id, "stage": "run", "extra": {"failures": failures}},
    )
    return failures


def digest_stage(
    conn: sqlite3.Connection,
    config: Config,
    env: dict[str, str],
    logger: logging.Logger,
    *,
    run_id: str | None = None,
    primary: Callable[[str], LLMEngine] | None = None,
    force: bool = False,
    hold_if_empty: bool = False,
    digest_date: str | None = None,
    optional_llm_budget: OptionalLLMBudget | None = None,
) -> int | None:
    """digest 段: 先に「今日の IT ニュース」を synthesis(付加機能・失敗は節省略)し digest に渡す。

    `[focus].enabled` なら、今の重点(GH#433)も読んで渡す(付加機能・失敗は行の省略)。重点があれば、
    重点に当たる記事を LLM に選ばせて渡す(4 本目。付加機能・失敗は点を足さないだけ)。

    朝バッチと `intel digest` が呼ぶ(GH#206)。作った digest の id を返す(生成済みで skip なら
    None)。primary は主のエンジンの作り方(None = config の `[llm].engine`)。
    hold_if_empty: analyze 段が失敗した日。載せる記事が無ければ DigestHeldError(GH#191)。
    """
    from app.analysis.fallback import fallback_engine_factory
    from app.analysis.trend import synthesize_trend

    if digest_date is None:
        digest_date = today_jst()
    trend = None
    # digest が skip される場合(当日生成済み & not force)は synthesis しない(無駄な LLM 呼び)
    if force or not _digest_exists_today(conn, digest_date):
        try:
            # 主が失敗したら予備でやり直す(GH#156。予備が無効なら主のまま)
            engine = fallback_engine_factory(
                conn, config, env, logger, stage="trend", run_id=run_id, primary=primary
            )("low")
            trend = synthesize_trend(
                conn,
                engine,
                logger,
                run_id=run_id,
                digest_date=digest_date,
                optional_llm_budget=optional_llm_budget,
                fallback_enabled=bool(config.llm_fallback.engine),
            )
        except Exception as e:  # トレンドは付加機能。失敗しても digest 本体を止めない
            logger.warning(
                f"トレンド synthesis が例外(節を省略): {type(e).__name__}",
                extra={"run_id": run_id, "stage": "digest"},
            )
    focus = None
    focus_items = None
    if config.focus.enabled and (force or not _digest_exists_today(conn, digest_date)):
        from app.focus import active_focus

        try:
            focus = active_focus(conn, config)
        except Exception as e:  # 今の重点は付加機能。読めなくても digest 本体を止めない
            logger.warning(
                f"今の重点を読めない(行を省略): {type(e).__name__}",
                extra={"run_id": run_id, "stage": "digest"},
            )
        if focus:
            focus_items = _focus_items(
                conn,
                config,
                logger,
                focus,
                run_id=run_id,
                primary=primary,
                digest_date=digest_date,
                optional_llm_budget=optional_llm_budget,
            )
    return generate_digest(
        conn,
        config,
        logger,
        run_id=run_id,
        force=force,
        news=trend,
        focus=focus,
        focus_items=focus_items,
        hold_if_empty=hold_if_empty,
        digest_date=digest_date,
    )


def _focus_items(
    conn: sqlite3.Connection,
    config: Config,
    logger: logging.Logger,
    focus: list[FocusEntry],
    *,
    run_id: str | None,
    primary: Callable[[str], LLMEngine] | None,
    digest_date: str,
    optional_llm_budget: OptionalLLMBudget | None = None,
) -> dict[int, int]:
    """今の重点に当たる記事(item_id → 話題の id。GH#433 の 4 本目)を選ぶ。

    主のエンジン(effort medium)だけを使う(予備には切り替えない。focus 段と同じ)。候補は点を
    足すと上位に届きうる記事で、その日の digest を置き換えるときは、置き換える記事も候補に戻して
    聞く。付加機能なので、どこで失敗しても digest 本体は作る(点を足さない)。
    """
    from app.analysis.llm import create_engine
    from app.focus import focus_topic_refs
    from app.focus_match import MATCH_EFFORT, select_focus_items
    from app.ranking import focus_pool

    if primary is None:

        def primary(effort: str) -> LLMEngine:
            return create_engine(config.llm.engine, model_reasoning_effort=effort)

    try:
        replaced = conn.execute(
            "SELECT item_ids FROM digests WHERE digest_date = ?", (digest_date,)
        ).fetchone()
        pool = focus_pool(
            conn,
            config,
            include_item_ids=json.loads(replaced["item_ids"]) if replaced else [],
            digest_date=digest_date,
        )
        return select_focus_items(
            conn,
            primary(MATCH_EFFORT),
            logger,
            digest_date=digest_date,
            topics=focus_topic_refs(conn, focus),
            pool=pool,
            run_id=run_id,
            optional_llm_budget=optional_llm_budget,
        )
    except Exception as e:  # 種類だけを書く(例外の文に外部の文が混ざりうる)
        logger.warning(
            f"今の重点に当たる記事を選べない(点を足さない): {type(e).__name__}",
            extra={"run_id": run_id, "stage": "digest"},
        )
        return {}


def _digest_exists_today(conn: sqlite3.Connection, digest_date: str) -> bool:
    return (
        conn.execute("SELECT 1 FROM digests WHERE digest_date = ?", (digest_date,)).fetchone()
        is not None
    )


def _collect_x_signals(
    conn: sqlite3.Connection,
    config: Config,
    env: dict[str, str],
    logger: logging.Logger,
    run_id: str,
) -> None:
    """x_signals 段(S1b = GH#58)。cap > 0(取込を意図)なのに未認可・client_id 欠落は
    設定不備として段の失敗に倒す(黙って skip しない)。"""
    import httpx

    from app.connectors.x_oauth2 import ENV_CLIENT_SECRET, XOAuth2Session
    from app.connectors.x_signals import collect_x_signals

    if config.x_oauth2.client_id is None:
        raise RuntimeError("[x_signals].daily_read_cap > 0 だが [x_oauth2].client_id 未設定")
    with httpx.Client() as client:
        session = XOAuth2Session.load(
            client=client,
            config_dir=config.config_dir,
            client_id=config.x_oauth2.client_id,
            client_secret=env.get(ENV_CLIENT_SECRET),
        )
        collect_x_signals(conn, config, session, logger, run_id=run_id)


def focus_stage(
    conn: sqlite3.Connection,
    config: Config,
    logger: logging.Logger,
    *,
    run_id: str | None = None,
    primary: Callable[[str], LLMEngine] | None = None,
    optional_llm_budget: OptionalLLMBudget | None = None,
) -> FocusRunResult:
    """focus 段: 新しい興味シグナルを話題に振り分け、今の重点を更新する(GH#433)。

    朝バッチと `intel focus --update` が呼ぶ。primary は主のエンジンの作り方(None = config の
    `[llm].engine`)。予備(Claude API)には切り替えない(付加機能なので、主が失敗した日は振り分けを
    次の実行へ回し、重みの減衰だけを進める)。
    """
    from app.analysis.llm import create_engine
    from app.focus import run_focus
    from app.focus_x import revert_stale

    if primary is None:

        def primary(effort: str) -> LLMEngine:
            return create_engine(config.llm.engine, model_reasoning_effort=effort)

    engine = primary("low")
    now = datetime.now(UTC)
    result = run_focus(
        conn,
        config,
        engine,
        logger,
        run_id=run_id,
        now=now,
        optional_llm_budget=optional_llm_budget,
    )
    # 重点から外れた話題で入れ替えていた X の検索の枠を閉じる(差し替えは収集が毎回確かめる)
    result.x_reverted = len(revert_stale(conn, now)[0])
    logger.info(
        "今の重点を更新",
        extra={
            "run_id": run_id,
            "stage": "focus",
            "extra": {
                "signals": result.signals,
                "assigned": result.assigned,
                "new_topics": result.new_topics,
                "activated": len(result.activated),
                "deactivated": len(result.deactivated),
                "x_reverted": result.x_reverted,
                "llm_failed": result.llm_failed,
            },
        },
    )
    return result


def weekly_stage(
    conn: sqlite3.Connection,
    config: Config,
    logger: logging.Logger,
    *,
    run_id: str | None = None,
    primary: Callable[[str], LLMEngine] | None = None,
    store: bool = True,
) -> tuple[WeeklyRunResult, list[Question]]:
    """weekly 段: 日曜なら、その週の行動から仮説を立てて台帳に残す(GH#440)。

    朝バッチと `intel weekly --preview`(store=False。曜日を問わず作って表示だけ)が呼ぶ。primary は
    主のエンジンの作り方(None = config の `[llm].engine`)。予備(Claude API)には切り替えない
    (付加機能なので、主が失敗した週は作らない)。effort は medium(材料の多い 1 回の呼び出し)。
    """
    from app.analysis.llm import create_engine
    from app.weekly import run_weekly

    if primary is None:

        def primary(effort: str) -> LLMEngine:
            return create_engine(config.llm.engine, model_reasoning_effort=effort)

    return run_weekly(conn, config, primary("medium"), logger, run_id=run_id, store=store)


def focus_collect_stage(
    conn: sqlite3.Connection,
    config: Config,
    http: HttpClient,
    logger: logging.Logger,
    *,
    run_id: str | None = None,
) -> None:
    """focus_collect 段: 今の重点の語で Hacker News を検索し、記事として取り込む(GH#433 の 5 本目)。

    focus 段で今の重点を更新した後に走り、取り込んだ記事は同じ実行の extract・analyze 段が扱う。
    """
    from app.focus_collect import collect_focus_items

    collect_focus_items(conn, config, http, logger, run_id=run_id)


def analyze_stage(
    conn: sqlite3.Connection,
    config: Config,
    env: dict[str, str],
    logger: logging.Logger,
    *,
    run_id: str | None = None,
    primary: Callable[[str], LLMEngine] | None = None,
    review_engine: Callable[[], AnthropicApiEngine] | None = None,
    clock: Callable[[], float] = time.monotonic,
    pre_delivery_deadline: float | None = None,
    review_day_start: str | None = None,
) -> dict[str, int | str | None]:
    """analyze 段: 関心プロファイル → 予備つきのエンジン → 事前選別 → 本分析 → 確かめ。件数を返す。

    朝バッチと `intel analyze` が呼ぶ(GH#206)。primary は主のエンジンの作り方
    (None = config の `[llm].engine`)。事前選別から保存までは同じ DB の分析どうしで直列化し、
    後の実行は先の実行を待ってから残りの枠を選ぶ(GH#334)。`[analysis_review].enabled` なら、
    同じロックの中で、対象の日付範囲の未確認分析を Claude API が確かめる(GH#423)。review_engine は
    確かめのエンジンの作り方(None = config と .env から作る)。確かめが動かなくても、分析は Codex の
    値のまま使えるので、段の失敗にしない(ログに残す)。
    """
    # プロファイル欠落・エンジン未実装は analyze 段の失敗として局所化する
    # (import をここに置くのは循環回避でなく段の失敗系に含めるため)
    from app.analysis.analyzer import analysis_lock, analyze_selected
    from app.analysis.fallback import fallback_engine_factory
    from app.analysis.profile import load_interest_profile
    from app.analysis.stage1 import preselect

    if review_day_start is None:
        review_day_start = today_jst()
    profile = load_interest_profile(config.profile_path)  # 欠落・不正は本分析前に fail fast
    # 主が失敗したら予備でやり直す(GH#156。予備が無効なら主のまま)
    engine = fallback_engine_factory(
        conn, config, env, logger, stage="analyze", run_id=run_id, primary=primary
    )("low")
    with analysis_lock(conn, logger, run_id):
        result = preselect(conn, config, logger, run_id=run_id)
        try:
            counts = analyze_selected(
                conn,
                config,
                engine,
                profile.body,
                result.selected_ids,
                logger,
                run_id=run_id,
                clock=clock,
                pre_delivery_deadline=pre_delivery_deadline,
            )
        except Exception:
            # 本分析が途中で止まっても(環境障害・全滅)、保存できた分は確かめてから失敗を伝える。
            # 確かめないまま digest に載ると、digested になって確かめの対象から外れるため。
            # 確かめの側の想定外の失敗で、本分析の失敗を隠さない
            if config.analysis_review.enabled:
                try:
                    _review_stage(
                        conn,
                        config,
                        env,
                        profile.body,
                        logger,
                        run_id,
                        review_engine,
                        review_day_start,
                    )
                except Exception as review_error:  # 種類だけを書く(例外の文に外部の文が混ざりうる)
                    logger.warning(
                        f"本分析の失敗の後の分析の確かめも失敗した({type(review_error).__name__})",
                        extra={"run_id": run_id, "stage": "analyze"},
                    )
            raise
        counts["review_missing"] = 0
        counts["review_day_start"] = None
        counts["review_day_end"] = None
        if config.analysis_review.enabled:
            missing, review_day_end = _review_stage(
                conn,
                config,
                env,
                profile.body,
                logger,
                run_id,
                review_engine,
                review_day_start,
            )
            counts["review_missing"] = missing
            if review_day_end is not None:
                counts["review_day_start"] = review_day_start
                counts["review_day_end"] = review_day_end
        return counts


def _review_stage(
    conn: sqlite3.Connection,
    config: Config,
    env: dict[str, str],
    profile_body: str,
    logger: logging.Logger,
    run_id: str | None,
    review_engine: Callable[[], AnthropicApiEngine] | None,
    review_day_start: str,
) -> tuple[int, str | None]:
    """分析の確かめ(GH#423)。エンジンを作れない(キーが無いなど)ときは確かめずにログに残す。"""
    from app.analysis.llm import LLMUnavailableError, create_anthropic_engine
    from app.analysis.review import review_analyses

    settings = config.analysis_review
    try:
        if review_engine is not None:
            engine = review_engine()
        else:
            engine = create_anthropic_engine(
                AnthropicApiConfig(
                    model=settings.model,
                    effort=settings.effort,
                    max_tokens=settings.max_tokens,
                    input_usd_per_mtok=settings.input_usd_per_mtok,
                    output_usd_per_mtok=settings.output_usd_per_mtok,
                ),
                env,
            )
    except LLMUnavailableError as e:
        logger.warning(
            f"分析の確かめのエンジンを作れないので、確かめない: {e}",
            extra={"run_id": run_id, "stage": "analyze"},
        )
        return 0, None
    review_day_end = today_jst()
    missing = review_analyses(
        conn,
        config,
        engine,
        profile_body,
        logger,
        run_id=run_id,
        day=review_day_start,
        end_day=review_day_end,
    ).missing
    return missing, review_day_end


def dig_stage(
    conn: sqlite3.Connection,
    config: Config,
    env: dict[str, str],
    logger: logging.Logger,
    *,
    run_id: str | None = None,
) -> bool:
    """dig 段(GH#105)。エンジンは effort 可変で生成する(解説 = config / 対訳 = low)。

    朝バッチと `intel dig` が呼ぶ(GH#206)。Telegram 未設定でもノート生成は行い、カードは
    台帳(dig_results)に未送信で残す(deliver 段の skip と同じく、欠落検知は doctor #4 の責務)。
    別の実行(朝バッチか `intel dig`)が調査段を進めていれば、待たずに何もしないで False を返す
    (段の失敗にしない。GH#196)。
    """
    from app.deepdive import run_dig_stage

    engine_factory, review_engine_factory = _dig_engines(conn, config, env, logger, run_id)
    return run_dig_stage(
        conn,
        config,
        engine_factory,
        create_api(env) if is_telegram_configured(config, env) else None,
        logger,
        run_id=run_id,
        review_engine_factory=review_engine_factory,
    )


def dig_now_stage(
    conn: sqlite3.Connection,
    config: Config,
    env: dict[str, str],
    logger: logging.Logger,
    *,
    run_id: str | None = None,
) -> bool:
    """今すぐの深掘り(GH#388)。poller が起動する `intel dig-now` が呼ぶ。

    エンジンと Telegram の扱いは dig 段と同じ。別の実行が調査段を進めていれば、待たずに何もしないで
    False を返す(依頼はキューに残り、poller が後で起動し直す)。
    """
    from app.deepdive import run_dig_now

    engine_factory, review_engine_factory = _dig_engines(conn, config, env, logger, run_id)
    return run_dig_now(
        conn,
        config,
        engine_factory,
        create_api(env) if is_telegram_configured(config, env) else None,
        logger,
        run_id=run_id,
        review_engine_factory=review_engine_factory,
        x_read=_investigation_x_read(config, env),
    )


def _investigation_x_read(config: Config, env: dict[str, str]) -> XRead | None:
    """出来事の調査の X の反応の検索(GH#415 の 3 本目)。X が無効かキーが無ければ None(読まない)。

    session は最初の検索のときに作る(調査の依頼が無い実行では X の client を作らない)。
    """
    from app.connectors.x import has_x_credentials
    from app.connectors.x_search import build_x_session, search_posts

    if not config.x.enabled or not has_x_credentials(env):
        return None
    sessions = []

    def read(query: str, *, start: datetime, end: datetime, max_results: int) -> XPostsResult:
        if not sessions:
            sessions.append(build_x_session(env))
        return search_posts(sessions[0], query, start=start, end=end, max_results=max_results)

    return read


def _dig_engines(
    conn: sqlite3.Connection,
    config: Config,
    env: dict[str, str],
    logger: logging.Logger,
    run_id: str | None,
) -> tuple[Callable[[str], LLMEngine], Callable[[], LLMEngine] | None]:
    """深掘りのエンジン(dig 段と今すぐの深掘りが共用する)。(書き手, レビュー役)を返す。"""
    from app.analysis.fallback import fallback_engine_factory
    from app.analysis.llm import create_anthropic_engine

    return (
        # 解説・対訳・指摘を受けた直し。主が失敗したら予備でやり直す(GH#156)
        fallback_engine_factory(conn, config, env, logger, stage="dig", run_id=run_id),
        # 別系統の AI のレビュー(GH#153)。キーが無ければレビューだけが失敗し、深掘りは届く
        (lambda: create_anthropic_engine(config.anthropic_api, env)) if config.dig.review else None,
    )


def _export_today(
    conn: sqlite3.Connection,
    config: Config,
    logger: logging.Logger,
    run_id: str,
    *,
    held: bool = False,
    digest_date: str | None = None,
) -> None:
    # digest 段が skip(生成済み)でも当日分を export する(再実行の冪等性)。
    # 障害で当日の digest を確定しなかった日(GH#191)は当日分が無いので書かない。
    # vault の 1 回の待ちと export 全体の期限の短い方で見切り、後続の段へ進む(GH#341・#614)
    vault = VaultGuard(deadline_s=time.monotonic() + EXPORT_STAGE_TIMEOUT_S)
    if not held:
        export_digest(
            conn,
            config,
            _today_digest_id(conn, digest_date),
            logger,
            run_id=run_id,
            vault=vault,
        )
    # 既配信 item に付いた感想(Telegram リプライ)を該当ノートへ投影(GH#92)
    export_pending_notes(conn, config, logger, run_id=run_id, vault=vault)


def _deliver_today(
    conn: sqlite3.Connection,
    config: Config,
    env: dict[str, str],
    logger: logging.Logger,
    run_id: str,
    failures: RunFailures,
    *,
    digest_date: str | None = None,
) -> None:
    # 配信済みは deliver_digest 側で skip(再実行の冪等性)。障害で当日の digest を
    # 確定しなかった日(GH#191)は送るものが無い(同じ日の再走で作って送る)
    if failures.digest_held:
        return
    digest_id = _today_digest_id(conn, digest_date)
    # 送ろうとした digest の日付を、送る前に残す(失敗通知の送り直し方に使う。GH#247)
    failures.deliver_date = conn.execute(
        "SELECT digest_date FROM digests WHERE id = ?", (digest_id,)
    ).fetchone()["digest_date"]
    deliver_digest(conn, config, create_api(env), digest_id, logger, run_id=run_id)


def _today_digest_id(conn: sqlite3.Connection, digest_date: str | None = None) -> int:
    row = conn.execute(
        "SELECT id FROM digests WHERE digest_date = ?", (digest_date or today_jst(),)
    ).fetchone()
    if row is None:
        raise RuntimeError("当日の digest が存在しない(digest 段の失敗を参照)")
    return row["id"]


def notify_llm_fallback(
    conn: sqlite3.Connection,
    config: Config,
    env: dict[str, str],
    run_id: str,
    logger: logging.Logger,
) -> None:
    """朝バッチで予備(GH#156)を使ったら 1 通知らせる。

    知らせの失敗はログだけにする(朝バッチの終了コードを汚さない)。
    """
    if config.llm_fallback.engine == "":
        return
    notice = run_fallback_notice(conn, run_id, config.llm_fallback.monthly_cap_usd)
    if notice is None:
        return
    _send_owner_notice(config, env, notice, run_id, logger, what="予備の利用の知らせ")


def notify_analysis_review(
    conn: sqlite3.Connection,
    config: Config,
    env: dict[str, str],
    run_id: str,
    logger: logging.Logger,
    *,
    missing: int = 0,
    review_day_start: str | None = None,
    review_day_end: str | None = None,
) -> None:
    """朝バッチの後、対象の日付範囲に未確認の分析が残ったら 1 通知らせる(GH#423)。

    知らせを作る・送る失敗はログだけにする(朝バッチの終了コードを汚さない)。
    """
    if not config.analysis_review.enabled:
        return
    try:
        from app.analysis.review import run_review_notice

        notice_day = today_jst()
        start_day = review_day_start or notice_day
        end_day = review_day_end or notice_day
        notice = run_review_notice(
            conn, config, env, run_id, start_day, missing=missing, end_day=end_day
        )
    except Exception as e:  # 種類だけを書く
        logger.error(
            f"分析の確かめの知らせを作れない({type(e).__name__})",
            extra={"run_id": run_id, "stage": "run"},
        )
        return
    if notice is None:
        return
    _send_owner_notice(config, env, notice, run_id, logger, what="分析の確かめの知らせ")


POLLER_LIVENESS_NOTIFIED_DATE_KEY = "poller_liveness_notified_date"


def notify_poller_liveness(
    conn: sqlite3.Connection,
    config: Config,
    env: dict[str, str],
    run_id: str,
    logger: logging.Logger,
    *,
    now_fn: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> None:
    """朝バッチの後、poller の受信停止・古い版・定時の処理の失敗を当日一度だけ知らせる。

    古い版は、更新の後に入れ直し忘れた poller(GH#749)。入れ直すまで毎朝知らせる。
    定時の処理は、内蔵タイマー(GH#731)と子の見回り(GH#743)。受信が動いていても知らせる。載せるのは、
    前に知らせた後に、想定外の例外で失敗したものだけ。
    """
    from app.delivery.poller_version import outdated_since
    from app.delivery.state import get_state, set_state
    from app.delivery.surveys import (
        STATE_TIMER_FAILURES_NOTIFIED,
        format_timer_failures,
        set_timer_failures,
        timer_failures,
    )

    try:
        now = now_fn()
        stale, last_ok = poller_liveness(conn, now)
        recorded = timer_failures(conn)
        notified = timer_failures(conn, STATE_TIMER_FAILURES_NOTIFIED)
        failed = {name: at for name, at in recorded.items() if notified.get(name) != at}
        outdated = outdated_since(config.db_path)
        if not stale and not failed and outdated is None:
            return
        today = now.astimezone(JST).date().isoformat()
        if get_state(conn, POLLER_LIVENESS_NOTIFIED_DATE_KEY) == today:
            return
        problems = []
        if stale:
            problems.append(
                f"受信デーモン (poller) が {last_ok} から受信できていません。"
                "ボタン、URL、夜の一覧、watchdog が止まっています。"
            )
        if outdated is not None:
            problems.append(
                f"受信デーモン (poller) が、{outdated} に起動したときのコードのままです。"
                "入れ直すまで、更新した内容がボタンや通知に反映されません。"
            )
        if failed:
            problems.append(
                "受信デーモンの定時の処理が、想定外の例外で失敗しました (最後に失敗した日時): "
                f"{format_timer_failures(failed)}"
            )
        notice = "\n".join([*problems, "確認と復旧: runbook §20"])
        if _send_owner_notice(config, env, notice, run_id, logger, what="受信デーモンの知らせ"):
            # 日付より先に残す。日付だけが残ると、同じ失敗を翌朝にも知らせる
            set_timer_failures(conn, recorded, STATE_TIMER_FAILURES_NOTIFIED)
            set_state(conn, POLLER_LIVENESS_NOTIFIED_DATE_KEY, today)
    except Exception as e:
        logger.error(
            f"受信デーモンの知らせを作る・記録する処理に失敗: {type(e).__name__}",
            extra={"run_id": run_id, "stage": "run"},
        )


def notify_startup_failure(config: Config, env: dict[str, str], error: Exception) -> None:
    """朝バッチが起動の段階で落ちたことを、Telegram の持ち主に 1 通で知らせる(GH#751)。

    起動の段階は、DB への接続・migration の適用・ログの準備。どれも使えない前提で、設定と .env だけ
    から送る。DB に送った印を残せないので、同じ日に動かし直して落ちれば、また送る。
    例外の文には手元の path が入りうるので、型の名前だけを載せる。文は、呼び出し側が投げ直した
    例外の traceback で launchd のログに残る。
    """
    if isinstance(error, MigrationRefusedError):
        return
    if not is_telegram_configured(config, env) or config.telegram.owner_chat_id is None:
        return
    notice = (
        f"⚠️ 朝バッチ失敗(段: 起動 / 例外: {type(error).__name__})。"
        "収集・配信・バックアップのどれも始めていません。原因の調べ方と復旧: runbook §22"
    )
    try:
        create_api(env).send_message(config.telegram.owner_chat_id, notice)
    except Exception as e:
        # 空き容量が無い朝は、標準エラー出力(launchd のログ)にも書けない。何が起きても、
        # 呼び出し側が投げ直す元の例外を隠さない
        with contextlib.suppress(Exception):
            print(f"起動の失敗を知らせられない: {type(e).__name__}: {e}", file=sys.stderr)


def _send_owner_notice(
    config: Config,
    env: dict[str, str],
    notice: str,
    run_id: str,
    logger: logging.Logger,
    *,
    what: str,
) -> bool:
    """朝バッチの後の知らせをログに残し、Telegram の持ち主に送る。送れなくてもログだけにする。"""
    logger.warning(notice.replace("\n", " / "), extra={"run_id": run_id, "stage": "run"})
    if not is_telegram_configured(config, env) or config.telegram.owner_chat_id is None:
        return False
    try:
        create_api(env).send_message(config.telegram.owner_chat_id, notice)
    except Exception as e:
        logger.error(
            f"{what}を送れない: {type(e).__name__}: {e}",
            extra={"run_id": run_id, "stage": "run"},
        )
        return False
    return True
