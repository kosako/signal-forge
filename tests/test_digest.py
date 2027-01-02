import json
import logging
import sqlite3
from dataclasses import replace
from pathlib import Path

import pytest

from app.config import AnalysisConfig, Config, DigestConfig
from app.db import apply_migrations, connect
from app.digest import generate_digest
from app.digest.builder import _pending_bookmark_items
from tests.test_ranking import add_analyzed

logger = logging.getLogger("test-digest")


@pytest.fixture
def conn(tmp_path: Path) -> sqlite3.Connection:
    db_path = tmp_path / "intel.db"
    conn = connect(db_path)
    apply_migrations(conn, db_path)
    conn.execute("INSERT INTO sources (type, name) VALUES ('rss', 'feed-a')")  # id=2
    conn.execute("INSERT INTO sources (type, name) VALUES ('rss', 'feed-b')")  # id=3
    yield conn
    conn.close()


def make_config(tmp_path, max_items=10) -> Config:
    return Config(config_dir=tmp_path, digest=DigestConfig(max_items=max_items))


# 全滅の判定は当日(JST)に分析された候補を見る(GH#175)。判定に関わるテストは当日と分析の
# 時刻を固定する(既定の「今」のままだと、分析と digest の生成が JST の 0 時をまたぐと食い違う)
TODAY = "2026-07-06"
TODAY_START = "2026-07-05T15:00:00Z"  # TODAY の JST 0:00
TODAY_AT = "2026-07-06T00:00:00Z"  # TODAY の JST 9:00
JUST_BEFORE_TODAY = "2026-07-05T14:59:59Z"  # 前日の JST 23:59:59
PAST = "2026-07-04T00:00:00Z"  # 選外で analyzed のまま残った、まだ候補の期限内の記事


@pytest.fixture
def fixed_today(monkeypatch) -> None:
    monkeypatch.setattr("app.digest.builder.today_jst", lambda: TODAY)


def set_analyzed_at(conn, analyzed_at: str, *item_ids: int) -> None:
    for item_id in item_ids:
        conn.execute(
            "UPDATE analyses SET analyzed_at = ? WHERE item_id = ?", (analyzed_at, item_id)
        )


def test_digest_generated_with_items_in_score_order(conn, tmp_path) -> None:
    low = add_analyzed(conn, "https://a/low", relevance=50)
    high = add_analyzed(conn, "https://a/high", relevance=90)

    digest_id = generate_digest(conn, make_config(tmp_path), logger, run_id="01RUN")
    row = conn.execute("SELECT * FROM digests WHERE id = ?", (digest_id,)).fetchone()
    assert row["status"] == "ok"
    assert row["run_id"] == "01RUN"
    assert json.loads(row["item_ids"]) == [high, low]
    assert row["item_count"] == 2
    assert "推薦理由" in row["markdown"]
    assert "https://a/high" in row["markdown"]
    statuses = {r["status"] for r in conn.execute("SELECT status FROM items")}
    assert statuses == {"digested"}


def test_headline_prefers_title_ja_with_fallback(conn, tmp_path) -> None:
    # analyze-v002 の日本語見出しを優先。NULL(v001 世代)は原文に fallback
    add_analyzed(conn, "https://a/en", relevance=90, title_ja="日本語の見出し")
    add_analyzed(conn, "https://a/legacy", relevance=80)  # title_ja NULL

    digest_id = generate_digest(conn, make_config(tmp_path), logger)
    md = conn.execute("SELECT markdown FROM digests WHERE id = ?", (digest_id,)).fetchone()[0]
    assert "## 1. 日本語の見出し" in md
    assert "title https://a/en" not in md  # 原文タイトルは表示しない
    assert "## 2. title https://a/legacy" in md  # fallback


def test_second_run_skips_force_replaces(conn, tmp_path) -> None:
    add_analyzed(conn, "https://a/1", relevance=90)
    config = make_config(tmp_path)
    first = generate_digest(conn, config, logger)
    assert generate_digest(conn, config, logger) is None  # skip(冪等)

    assert first is not None
    new_item = add_analyzed(conn, "https://a/2", relevance=95)
    replaced = generate_digest(conn, config, logger, force=True)
    assert replaced is not None
    assert conn.execute("SELECT count(*) FROM digests").fetchone()[0] == 1  # 1日1行
    row = conn.execute("SELECT item_ids FROM digests").fetchone()
    ids = json.loads(row["item_ids"])
    assert new_item in ids  # 新 item を含む
    # 旧 digest 採用 item も候補に復帰して残る(--force で黙って消えない)
    assert len(ids) == 2


@pytest.mark.parametrize("degraded", [0, 1])
def test_force_keeps_items_that_left_the_candidate_window(
    conn, tmp_path, fixed_today, degraded
) -> None:
    # 期限を縮めてから作り直しても、前の digest に載せた記事は候補に残る(GH#777)
    item = add_analyzed(conn, "https://a/1", relevance=90, degraded=degraded)
    set_analyzed_at(conn, TODAY_AT, item)
    conn.execute("UPDATE items SET published_at = '2026-07-04T00:00:00Z' WHERE id = ?", (item,))
    config = make_config(tmp_path)
    assert generate_digest(conn, config, logger) is not None
    shorter = replace(config, analysis=AnalysisConfig(freshness_hours=1))
    assert generate_digest(conn, shorter, logger, force=True) is not None
    row = conn.execute("SELECT status, item_ids FROM digests").fetchone()
    assert tuple(row) == ("degraded" if degraded else "ok", json.dumps([item]))


def test_force_replace_preserves_digest_notes_and_resets_delivery(conn, tmp_path) -> None:
    # GH#96(Codex must SF-PR97-001): 感想(digest_notes)が付いた digest の --force
    # 置換が FK 違反にならず、感想は同じ digest_date の感想として保持される
    add_analyzed(conn, "https://a/1", relevance=90)
    config = make_config(tmp_path)
    first = generate_digest(conn, config, logger)
    conn.execute("INSERT INTO digest_notes (digest_id, note) VALUES (?, '全体の感想')", (first,))
    conn.execute(
        "UPDATE digests SET delivery_status = 'sent', sent_at = 'x' WHERE id = ?", (first,)
    )
    conn.commit()

    replaced = generate_digest(conn, config, logger, force=True)
    assert replaced == first  # id 維持の上書き(参照の安定)
    note = conn.execute("SELECT digest_id, note FROM digest_notes").fetchone()
    assert (note["digest_id"], note["note"]) == (first, "全体の感想")  # 感想は保持
    row = conn.execute("SELECT delivery_status, sent_at FROM digests").fetchone()
    assert (row["delivery_status"], row["sent_at"]) == ("pending", None)  # 配信状態は初期化


def test_force_replace_then_deliver_resends_all(conn, tmp_path) -> None:
    # Codex should(PR #97): --force + deliver の契約(今の世代の台帳を空にして全通再送)を直接保護。
    # 前の世代の行は消さず、置換の印を付けて残す(リプライの帰属と感想の投影に使う。GH#190)
    from app.config import TelegramConfig
    from app.delivery.telegram import deliver_digest
    from tests.test_delivery import ApiRecorder

    item = add_analyzed(conn, "https://a/1", relevance=90)
    config = make_config(tmp_path)
    tg_config = Config(config_dir=tmp_path, telegram=TelegramConfig(owner_chat_id=777))
    digest_id = generate_digest(conn, config, logger)
    recorder = ApiRecorder()  # 2 回の配信で同じものを使う(message_id は chat の中で重ならない)
    deliver_digest(conn, tg_config, recorder.api(), digest_id, logger)
    assert conn.execute("SELECT count(*) FROM digest_messages").fetchone()[0] == 2  # ヘッダ+1件

    assert generate_digest(conn, config, logger, force=True) == digest_id
    deliver_digest(conn, tg_config, recorder.api(), digest_id, logger)
    assert len(recorder.requests) == 4  # ヘッダ + 全 item が再送される(skip しない)
    ledger = conn.execute(
        "SELECT item_id, message_id, superseded_at IS NOT NULL AS superseded "
        "FROM digest_messages ORDER BY id"
    ).fetchall()
    assert [tuple(r) for r in ledger] == [
        (None, 101, 1),
        (item, 102, 1),  # 前の世代(置換の印つきで残る)
        (None, 103, 0),
        (item, 104, 0),  # 今の世代
    ]
    row = conn.execute("SELECT delivery_status FROM digests").fetchone()
    assert row["delivery_status"] == "sent"


def test_force_replace_waits_for_running_delivery(conn, tmp_path, caplog, fixed_today) -> None:
    # GH#333: 配信の途中に --force の置換を重ねても、置換は配信の終わりを待つ。待たないと、
    # 配信は先に読んだ旧い記事を送り続けて最後に id だけで sent にし、新しい世代が届かない。
    # flock は開いたファイルごとに効くので、同じプロセスの 2 スレッド(別々の接続)で
    # 2 プロセスを模す。正否は時間に頼らない(上限は止まったときに suite を止めないためだけ)
    import fcntl
    import os
    import threading

    import httpx

    from app.config import TelegramConfig
    from app.delivery.telegram import TelegramApi, deliver_digest
    from tests.test_delivery import ApiRecorder

    hang_guard = 10
    a = add_analyzed(conn, "https://a/1", relevance=90)
    b = add_analyzed(conn, "https://a/2", relevance=80)
    # 初回の生成と置換は別々に today_jst() を呼ぶ。その間に JST の日付が変わると、置換が別の日の
    # 新規生成になって検査が崩れるので、暦日を固定する(SF-333-001)
    set_analyzed_at(conn, TODAY_AT, a, b)
    tg = TelegramConfig(owner_chat_id=777)
    first_config = Config(config_dir=tmp_path, digest=DigestConfig(max_items=1), telegram=tg)
    wider = Config(config_dir=tmp_path, digest=DigestConfig(max_items=2), telegram=tg)
    digest_id = generate_digest(conn, first_config, logger)  # [a]
    db_path = tmp_path / "intel.db"
    lock_path = tmp_path / "intel.db.deliver.lock"

    recorder = ApiRecorder()
    guard = threading.Lock()
    first_send = threading.Event()  # 配信が 1 通目(ヘッダ)を送り始めた
    release = threading.Event()  # 配信の 1 通目を返す
    lock_wait = threading.Event()  # 置換がロックで待ち始めた
    replace_done = threading.Event()  # 置換が終わった(ロックが無ければ配信の途中で終わる)
    second_reached = threading.Event()  # 上の 2 つのどちらか

    def handler(request: httpx.Request) -> httpx.Response:
        with guard:
            response = recorder.handler(request)
            count = len(recorder.requests)
        if count == 1:
            first_send.set()
            release.wait(timeout=hang_guard)
        return response

    class LockWaitSignal(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            if record.getMessage() == "配信が実行中のため、終わるのを待ってから置換する":
                lock_wait.set()
                second_reached.set()

    results: dict[str, object] = {}

    def run_deliver() -> None:
        thread_conn = connect(db_path)
        api = TelegramApi(
            "test-token", transport=httpx.MockTransport(handler), sleep=lambda _s: None
        )
        try:
            results["deliver"] = deliver_digest(thread_conn, wider, api, digest_id, logger)
        except BaseException as e:  # スレッドの例外は本体で検査する
            results["deliver"] = e
        finally:
            thread_conn.close()

    def run_replace() -> None:
        thread_conn = connect(db_path)
        try:
            results["replace"] = generate_digest(thread_conn, wider, logger, force=True)
        except BaseException as e:
            results["replace"] = e
        finally:
            thread_conn.close()
            replace_done.set()
            second_reached.set()

    def lock_is_free() -> bool:
        fd = os.open(lock_path, os.O_WRONLY | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            return False
        finally:
            os.close(fd)

    delivering = threading.Thread(target=run_deliver, daemon=True)
    replacing = threading.Thread(target=run_replace, daemon=True)
    signal = LockWaitSignal()
    logger.addHandler(signal)
    with caplog.at_level(logging.INFO, logger="test-digest"):
        delivering.start()
        try:
            assert first_send.wait(timeout=hang_guard)
            assert not lock_is_free()  # 配信が送信の途中でロックを持っている
            replacing.start()
            assert second_reached.wait(timeout=hang_guard)
            # 置換は配信のロックで止まり、配信中の digest をまだ置き換えていない
            assert lock_wait.is_set()
            assert not replace_done.is_set()
            row = conn.execute("SELECT item_ids FROM digests").fetchone()
            assert json.loads(row["item_ids"]) == [a]
        finally:  # 検査が落ちてもスレッドを残さない
            release.set()
            delivering.join(timeout=hang_guard)
            if replacing.ident is not None:
                replacing.join(timeout=hang_guard)
            logger.removeHandler(signal)
    assert not delivering.is_alive() and not replacing.is_alive()
    assert lock_is_free()

    # 先の配信は旧い世代(ヘッダ + a)を送り終え、その後に置換が世代を切り替えた
    assert results == {"deliver": 2, "replace": digest_id}
    row = conn.execute("SELECT item_ids, delivery_status, sent_at FROM digests").fetchone()
    assert json.loads(row["item_ids"]) == [a, b]
    assert row["delivery_status"] == "pending"  # 新しい世代は未送信のまま(sent にならない)
    assert row["sent_at"] is None

    # 置換の後の配信は新しい世代を全部送る(設計 04 §2)
    assert deliver_digest(conn, wider, recorder.api(), digest_id, logger) == 3
    ledger = conn.execute(
        "SELECT item_id, message_id, superseded_at IS NOT NULL AS superseded "
        "FROM digest_messages ORDER BY id"
    ).fetchall()
    assert [tuple(r) for r in ledger] == [
        (None, 101, 1),
        (a, 102, 1),  # 前の世代(置換の印つき。混ざらない)
        (None, 103, 0),
        (a, 104, 0),
        (b, 105, 0),  # 今の世代
    ]
    assert conn.execute("SELECT delivery_status FROM digests").fetchone()[0] == "sent"


def test_no_qualified_items_produces_empty_ok_digest(conn, tmp_path) -> None:
    add_analyzed(conn, "https://a/1", relevance=10)  # min_score 未満
    digest_id = generate_digest(conn, make_config(tmp_path), logger)
    row = conn.execute("SELECT * FROM digests WHERE id = ?", (digest_id,)).fetchone()
    assert row["status"] == "ok"
    assert row["item_count"] == 0
    assert json.loads(row["item_ids"]) == []
    # min_score 未満の item は digested に遷移しない(analyzed のまま)
    assert conn.execute("SELECT status FROM items").fetchone()["status"] == "analyzed"


def test_hold_if_empty_does_not_finalize_empty_digest(conn, tmp_path) -> None:
    # 分析の段が失敗した日の空は「該当なし」として確定しない(行を作らない。GH#191)
    from app.digest.builder import DigestHeldError

    add_analyzed(conn, "https://a/1", relevance=10)  # min_score 未満
    config = make_config(tmp_path)
    with pytest.raises(DigestHeldError):
        generate_digest(conn, config, logger, hold_if_empty=True)
    assert conn.execute("SELECT count(*) FROM digests").fetchone()[0] == 0
    assert conn.execute("SELECT status FROM items").fetchone()["status"] == "analyzed"
    # 載せる記事があれば、分析の段が失敗した日でも作る(先の実行で分析を済ませた候補など)
    ok = add_analyzed(conn, "https://a/2", relevance=90)
    digest_id = generate_digest(conn, config, logger, hold_if_empty=True)
    row = conn.execute("SELECT item_ids FROM digests WHERE id = ?", (digest_id,)).fetchone()
    assert json.loads(row["item_ids"]) == [ok]


def test_hold_if_empty_on_force_keeps_existing_digest(conn, tmp_path) -> None:
    # --force の置換でも障害の空なら、旧採用 item の復帰と台帳の置換の印(GH#190)ごと戻し、
    # 既存の digest をそのまま残す(GH#191)
    from dataclasses import replace

    from app.config import RankingConfig
    from app.digest.builder import DigestHeldError

    item = add_analyzed(conn, "https://a/1", relevance=90)
    config = make_config(tmp_path)
    digest_id = generate_digest(conn, config, logger)
    conn.execute(
        "UPDATE digests SET delivery_status = 'sent', sent_at = 'x' WHERE id = ?", (digest_id,)
    )
    conn.execute(
        "INSERT INTO digest_messages (digest_id, item_id, message_id) VALUES (?, ?, 1)",
        (digest_id, item),
    )
    strict = replace(config, ranking=RankingConfig(min_score=101))  # 旧採用 item も載らない
    with pytest.raises(DigestHeldError):
        generate_digest(conn, strict, logger, force=True, hold_if_empty=True)
    row = conn.execute("SELECT id, item_ids, delivery_status FROM digests").fetchone()
    assert (row["id"], json.loads(row["item_ids"]), row["delivery_status"]) == (
        digest_id,
        [item],
        "sent",
    )
    assert conn.execute("SELECT status FROM items").fetchone()["status"] == "digested"
    ledger = conn.execute("SELECT superseded_at FROM digest_messages").fetchall()
    assert [r["superseded_at"] for r in ledger] == [None]  # 今の世代のまま


def test_all_degraded_produces_title_only_digest(conn, tmp_path, fixed_today) -> None:
    a = add_analyzed(conn, "https://a/1", relevance=0, degraded=1)
    b = add_analyzed(conn, "https://a/2", relevance=0, degraded=1)
    set_analyzed_at(conn, TODAY_AT, a, b)
    digest_id = generate_digest(conn, make_config(tmp_path), logger)
    row = conn.execute("SELECT * FROM digests WHERE id = ?", (digest_id,)).fetchone()
    assert row["status"] == "degraded"
    assert json.loads(row["item_ids"]) == [a, b]
    assert "degraded" in row["markdown"]
    assert "推薦理由" not in row["markdown"]  # タイトルのみ


def test_all_extraction_failed_today_is_not_full_degradation(conn, tmp_path, fixed_today) -> None:
    # GH#240: 当日の候補がすべて本文の抽出に失敗していても、LLM が答えていれば全滅(degraded
    # 配信)ではない。通常の digest にし、どの記事にも要約・推薦理由と印を残す
    a = add_analyzed(conn, "https://a/1", relevance=90)
    b = add_analyzed(conn, "https://a/2", relevance=80)
    conn.execute("UPDATE analyses SET extraction_failed = 1")
    set_analyzed_at(conn, TODAY_AT, a, b)

    digest_id = generate_digest(conn, make_config(tmp_path), logger)

    row = conn.execute("SELECT * FROM digests WHERE id = ?", (digest_id,)).fetchone()
    assert row["status"] == "ok"
    assert json.loads(row["item_ids"]) == [a, b]
    md = row["markdown"]
    assert "degraded" not in md  # 全滅の注記は付かない
    assert md.count("- ⚠️ 本文を読めていない(見出しなど限られた情報だけで分析)") == 2
    assert md.count("\n要約\n") == 2  # 要約はそのまま
    assert md.count("**推薦理由**: 理由") == 2  # 理由・示唆もそのまま


def test_source_line_shows_original_language_only_when_not_japanese(conn, tmp_path) -> None:
    # GH#439: Daily ノートの記事の行にも、日本語でない記事だけ元の言語を出す(Telegram と同じ印)
    en = add_analyzed(conn, "https://a/en", relevance=90)
    ja = add_analyzed(conn, "https://a/ja", relevance=80)
    conn.execute("UPDATE analyses SET source_language = 'en' WHERE item_id = ?", (en,))
    conn.execute("UPDATE analyses SET source_language = 'ja' WHERE item_id = ?", (ja,))

    digest_id = generate_digest(conn, make_config(tmp_path), logger)

    markdown = conn.execute("SELECT markdown FROM digests WHERE id = ?", (digest_id,)).fetchone()[0]
    first, second = markdown.split("## 2. ")
    assert "/ スコア: 90 / 🌐 英語\n" in first
    assert "🌐" not in second


def test_all_degraded_digest_keeps_original_language(conn, tmp_path, fixed_today) -> None:
    # LLM 全滅の日のタイトルのみの digest でも、元の言語は分析の行の値で出す(GH#439)
    a = add_analyzed(conn, "https://a/1", relevance=0, degraded=1)
    conn.execute("UPDATE analyses SET source_language = 'zh' WHERE item_id = ?", (a,))
    set_analyzed_at(conn, TODAY_AT, a)

    digest_id = generate_digest(conn, make_config(tmp_path), logger)

    row = conn.execute("SELECT status, markdown FROM digests WHERE id = ?", (digest_id,)).fetchone()
    assert row["status"] == "degraded"
    assert "/ 🌐 中国語\n" in row["markdown"]


def test_extraction_note_only_on_failed_item(conn, tmp_path) -> None:
    # 本文を読めた通常の記事の項目は変わらない(印は抽出に失敗した記事だけ。GH#240)
    failed = add_analyzed(conn, "https://a/failed", relevance=90)
    normal = add_analyzed(conn, "https://a/normal", relevance=80)
    conn.execute("UPDATE analyses SET extraction_failed = 1 WHERE item_id = ?", (failed,))

    digest_id = generate_digest(conn, make_config(tmp_path), logger)

    row = conn.execute("SELECT * FROM digests WHERE id = ?", (digest_id,)).fetchone()
    assert json.loads(row["item_ids"]) == [failed, normal]
    first, second = row["markdown"].split("## 2. ")
    assert "- ⚠️ 本文を読めていない(見出しなど限られた情報だけで分析)" in first
    assert "本文を読めていない" not in second
    assert "- カテゴリ: 課題直結\n\n要約\n" in second


def test_mixed_degraded_and_ok_is_normal_digest(conn, tmp_path) -> None:
    add_analyzed(conn, "https://a/1", relevance=0, degraded=1)
    ok = add_analyzed(conn, "https://a/2", relevance=90)
    digest_id = generate_digest(conn, make_config(tmp_path), logger)
    row = conn.execute("SELECT * FROM digests WHERE id = ?", (digest_id,)).fetchone()
    assert row["status"] == "ok"
    assert json.loads(row["item_ids"]) == [ok]


def test_degraded_judgement_ignores_bookmark_items(conn, tmp_path, fixed_today) -> None:
    # 非 degraded のブックマークが残っていても「候補全滅」の判定を歪めない(GH#99)
    conn.execute(
        """INSERT INTO sources (type, name, config, enabled)
           VALUES ('x', 'x:bookmark', '{"mode": "bookmark"}', 0)"""
    )
    bm_source = conn.execute("SELECT id FROM sources WHERE name = 'x:bookmark'").fetchone()["id"]
    bm = add_analyzed(conn, "https://a/bm", source_id=bm_source, relevance=90)  # 非 degraded
    conn.execute(
        "INSERT INTO x_signals (kind, tweet_id, item_id) VALUES ('bookmark', 't1', ?)",
        (bm,),
    )
    a = add_analyzed(conn, "https://a/1", relevance=0, degraded=1)
    set_analyzed_at(conn, TODAY_AT, bm, a)

    digest_id = generate_digest(conn, make_config(tmp_path), logger)
    row = conn.execute("SELECT * FROM digests WHERE id = ?", (digest_id,)).fetchone()
    assert row["status"] == "degraded"  # 通常候補は全滅 → degraded 配信
    assert json.loads(row["item_ids"]) == [a]  # ブックマークは載らない


def test_degraded_judgement_uses_latest_analysis(conn, tmp_path, fixed_today) -> None:
    # 全滅の判定はランキングと同じく最新の分析で行う(候補の条件は 1 か所。GH#112)。
    # 古い分析も当日の時刻にする(当日に分析された候補だけを見る判定で外れないように。GH#175)
    item = add_analyzed(conn, "https://a/1", relevance=0, degraded=1)
    set_analyzed_at(conn, TODAY_START, item)
    conn.execute(
        "INSERT INTO analyses (item_id, summary, category, relevance_score, novelty, "
        "negative_labels, recommendation_reason, implication, degraded, engine, model, "
        "prompt_version, input_hash, analyzed_at) "
        "VALUES (?, '要約', '課題直結', 90, 'new', '[]', '理由', '示唆', 0, 'codex-cli', 'm', "
        "'analyze-v001', 'sha256:re', ?)",
        (item, TODAY_AT),
    )

    digest_id = generate_digest(conn, make_config(tmp_path), logger)
    row = conn.execute("SELECT * FROM digests WHERE id = ?", (digest_id,)).fetchone()
    assert row["status"] == "ok"  # 古い degraded の分析で全滅と判定しない
    assert json.loads(row["item_ids"]) == [item]


def test_all_degraded_today_ignores_past_leftovers(conn, tmp_path, fixed_today) -> None:
    # 閾値に届かず analyzed のまま残った過去の記事(非 degraded も)があっても、当日の分析が
    # 全滅なら当日の分だけでタイトルのみの劣化配信にする(GH#175。設計 00 §6)
    past_ok = add_analyzed(conn, "https://a/past-ok", relevance=10)  # 非 degraded・選外
    past_degraded = add_analyzed(conn, "https://a/past-degraded", relevance=0, degraded=1)
    set_analyzed_at(conn, PAST, past_ok)
    set_analyzed_at(conn, JUST_BEFORE_TODAY, past_degraded)  # 当日の範囲の下限の外
    a = add_analyzed(conn, "https://a/1", relevance=0, degraded=1)
    b = add_analyzed(conn, "https://a/2", relevance=0, degraded=1)
    set_analyzed_at(conn, TODAY_START, a)  # 当日の範囲の下限ちょうど
    set_analyzed_at(conn, TODAY_AT, b)

    digest_id = generate_digest(conn, make_config(tmp_path), logger)
    row = conn.execute("SELECT * FROM digests WHERE id = ?", (digest_id,)).fetchone()
    assert row["status"] == "degraded"
    assert json.loads(row["item_ids"]) == [a, b]  # 当日の分だけ(過去の記事は載せない)
    assert "推薦理由" not in row["markdown"]  # タイトルのみ
    # 過去の記事は候補(analyzed)のまま残す(通常のランキングの日の扱いを変えない)
    statuses = {r["id"]: r["status"] for r in conn.execute("SELECT id, status FROM items")}
    assert statuses[past_ok] == statuses[past_degraded] == "analyzed"


def test_no_analysis_today_is_not_full_degradation(conn, tmp_path, fixed_today) -> None:
    # 当日に分析が無い朝は全滅ではない。過去に残った degraded の記事だけで劣化配信
    # (「LLM 分析が失敗した」の表示)にせず、通常のランキングに任せる(GH#175)
    past = add_analyzed(conn, "https://a/past", relevance=0, degraded=1)
    set_analyzed_at(conn, PAST, past)

    digest_id = generate_digest(conn, make_config(tmp_path), logger)
    row = conn.execute("SELECT * FROM digests WHERE id = ?", (digest_id,)).fetchone()
    assert row["status"] == "ok"
    assert row["item_count"] == 0  # min_score 未満は載せない(通常のランキング)
    assert conn.execute("SELECT status FROM items").fetchone()["status"] == "analyzed"


def test_partial_degradation_today_ranks_past_candidates_too(conn, tmp_path, fixed_today) -> None:
    # 当日が全滅でなければ従来どおり、過去の候補も含めて通常のランキング(GH#175 で変えない)
    past = add_analyzed(conn, "https://a/past", relevance=90)
    set_analyzed_at(conn, PAST, past)
    degraded = add_analyzed(conn, "https://a/1", relevance=0, degraded=1)
    ok = add_analyzed(conn, "https://a/2", relevance=80)
    set_analyzed_at(conn, TODAY_AT, degraded, ok)

    digest_id = generate_digest(conn, make_config(tmp_path), logger)
    row = conn.execute("SELECT * FROM digests WHERE id = ?", (digest_id,)).fetchone()
    assert row["status"] == "ok"
    assert json.loads(row["item_ids"]) == [past, ok]


def link_bookmark(conn, item_id: int, tweet_id: str, observed_at: str) -> None:
    conn.execute(
        "INSERT INTO x_signals (kind, tweet_id, item_id, observed_at) VALUES ('bookmark', ?, ?, ?)",
        (tweet_id, item_id, observed_at),
    )


def test_pending_bookmarks_match_previous_query_with_excluded_digest(conn) -> None:
    listed = add_analyzed(conn, "https://b/listed", title_ja="掲載済み")
    unlisted = add_analyzed(conn, "https://b/unlisted", title_ja="未掲載")
    excluded_only = add_analyzed(conn, "https://b/excluded", title_ja="置換対象")
    for item_id, day in ((listed, "01"), (unlisted, "02"), (excluded_only, "03")):
        link_bookmark(conn, item_id, f"t{item_id}", f"2026-07-{day}T00:00:00Z")
    conn.execute("UPDATE items SET status = 'digested' WHERE id = ?", (listed,))
    conn.execute(
        "INSERT INTO digests (digest_date, markdown, item_ids, item_count, bookmark_item_ids) "
        "VALUES ('2026-07-01', '# md', '[]', 0, NULL)"
    )
    conn.execute(
        "INSERT INTO digests (digest_date, markdown, item_ids, item_count, bookmark_item_ids) "
        "VALUES ('2026-07-02', '# md', '[]', 0, ?)",
        (json.dumps([listed]),),
    )
    excluded_digest = conn.execute(
        "INSERT INTO digests (digest_date, markdown, item_ids, item_count, bookmark_item_ids) "
        "VALUES ('2026-07-03', '# md', '[]', 0, ?)",
        (json.dumps([excluded_only, None]),),
    ).lastrowid

    old_sql = """
        SELECT items.id AS item_id, items.title, items.canonical_url,
               (SELECT a.title_ja FROM analyses AS a WHERE a.item_id = items.id
                ORDER BY a.analyzed_at DESC, a.id DESC LIMIT 1) AS title_ja,
               (SELECT MAX(observed_at) FROM x_signals
                WHERE x_signals.kind = 'bookmark' AND x_signals.item_id = items.id
               ) AS marked_at
        FROM items
        WHERE items.status IN ('analyzed', 'digested')
          AND EXISTS (
            SELECT 1 FROM x_signals
            WHERE x_signals.kind = 'bookmark' AND x_signals.item_id = items.id
          )
          AND NOT EXISTS (
            SELECT 1 FROM digests, json_each(digests.bookmark_item_ids) AS listed
            WHERE digests.bookmark_item_ids IS NOT NULL
              AND digests.id <> COALESCE(?, -1)
              AND listed.value = items.id
          )
        ORDER BY marked_at DESC, items.id DESC
    """
    for exclude_id, expected in ((None, [unlisted]), (excluded_digest, [excluded_only, unlisted])):
        previous = conn.execute(old_sql, (exclude_id,)).fetchall()
        statements = []
        conn.set_trace_callback(statements.append)
        try:
            current = _pending_bookmark_items(conn, exclude_digest_id=exclude_id)
        finally:
            conn.set_trace_callback(None)
        assert [tuple(row) for row in current] == [tuple(row) for row in previous]
        assert [row["item_id"] for row in current] == expected
        assert any(
            "NOT IN" in statement and "listed.value IS NOT NULL" in statement
            for statement in statements
        )


def test_bookmark_section_rendered_and_marked_digested(conn, tmp_path) -> None:
    # 🔖 保存節(GH#99): ランキング外の別枠として全件掲載・保存順(新しい順)・digested 化
    normal = add_analyzed(conn, "https://a/normal", relevance=90)
    bm_old = add_analyzed(conn, "https://b/old", relevance=10, title_ja="古い保存")
    bm_new = add_analyzed(conn, "https://b/new", relevance=10, title_ja="新しい保存")
    link_bookmark(conn, bm_old, "t1", "2026-07-10T00:00:00Z")
    link_bookmark(conn, bm_new, "t2", "2026-07-18T00:00:00Z")

    digest_id = generate_digest(conn, make_config(tmp_path), logger)
    row = conn.execute("SELECT * FROM digests WHERE id = ?", (digest_id,)).fetchone()
    assert json.loads(row["item_ids"]) == [normal]  # ランキングには混ざらない
    assert json.loads(row["bookmark_item_ids"]) == [bm_new, bm_old]  # 保存順(新しい順)
    assert "## 🔖 保存(2件)" in row["markdown"]
    assert "[新しい保存](https://b/new)" in row["markdown"]
    statuses = {r["status"] for r in conn.execute("SELECT status FROM items")}
    assert statuses == {"digested"}  # 節の掲載で digested(翌日は載らない)


def test_bookmark_section_caps_display_but_records_all(conn, tmp_path) -> None:
    ids = []
    for i in range(12):
        item = add_analyzed(conn, f"https://b/{i}", relevance=10)
        link_bookmark(conn, item, f"t{i}", f"2026-07-{i + 1:02d}T00:00:00Z")
        ids.append(item)

    digest_id = generate_digest(conn, make_config(tmp_path), logger)
    row = conn.execute("SELECT * FROM digests WHERE id = ?", (digest_id,)).fetchone()
    assert len(json.loads(row["bookmark_item_ids"])) == 12  # 記録は全件
    assert "…他 2 件" in row["markdown"]  # 表示は上限 10 + 件数


def test_force_replace_reincludes_bookmark_items(conn, tmp_path) -> None:
    bm = add_analyzed(conn, "https://b/1", relevance=10, title_ja="保存")
    link_bookmark(conn, bm, "t1", "2026-07-18T00:00:00Z")
    config = make_config(tmp_path)
    first = generate_digest(conn, config, logger)
    assert first is not None

    replaced = generate_digest(conn, config, logger, force=True)
    row = conn.execute("SELECT * FROM digests WHERE id = ?", (replaced,)).fetchone()
    assert json.loads(row["bookmark_item_ids"]) == [bm]  # 置換後も節から消えない


def test_bookmark_on_already_digested_item_still_listed(conn, tmp_path) -> None:
    # 合流ケース(GH#99 レビュー P2): 配信済み(digested)の既存 item に後から
    # ブックマークが付いても、保存節に一度は必ず載る(status 基準だと恒久に落ちる)
    config = make_config(tmp_path)
    old = add_analyzed(conn, "https://a/old", relevance=90)
    first = generate_digest(conn, config, logger)
    assert first is not None
    assert (
        conn.execute("SELECT status FROM items WHERE id = ?", (old,)).fetchone()["status"]
        == "digested"
    )

    link_bookmark(conn, old, "t1", "2026-07-18T00:00:00Z")  # 配信後にブックマーク
    conn.execute("DELETE FROM digests")  # 翌日相当(digest_date UNIQUE を回避)
    second = generate_digest(conn, config, logger)
    row = conn.execute("SELECT * FROM digests WHERE id = ?", (second,)).fetchone()
    assert json.loads(row["bookmark_item_ids"]) == [old]  # 保存節に載る

    conn.execute("DELETE FROM digests WHERE id <> ?", (second,))
    conn.execute("UPDATE digests SET digest_date = '2000-01-01'")  # さらに翌日相当
    third = generate_digest(conn, config, logger)
    row = conn.execute("SELECT * FROM digests WHERE id = ?", (third,)).fetchone()
    assert json.loads(row["bookmark_item_ids"]) == []  # 台帳掲載済み → 再掲しない


def test_bookmark_markdown_link_escapes_structure(conn, tmp_path) -> None:
    # 外部由来 title の []・URL の () で保存節の Markdown 構造を壊さない(レビュー P2)
    bm = add_analyzed(conn, "https://b/a_(1)", relevance=10, title_ja="題 [注記] あり")
    link_bookmark(conn, bm, "t1", "2026-07-18T00:00:00Z")
    digest_id = generate_digest(conn, make_config(tmp_path), logger)
    md = conn.execute("SELECT markdown FROM digests WHERE id = ?", (digest_id,)).fetchone()[0]
    assert "- [題 \\[注記\\] あり](https://b/a_%281%29)" in md


def news_section(*events):
    from app.models import NewsEvent, NewsLink, NewsSection

    return NewsSection(
        events=tuple(
            NewsEvent(
                label=label,
                summary=summary,
                links=tuple(NewsLink(item_id=i, url=url) for i, url in links),
            )
            for label, summary, links in events
        )
    )


def test_news_section_stored_with_links_and_rendered_in_markdown(conn, tmp_path) -> None:
    # GH#413: 冒頭の「今日の IT ニュース」は、出来事と記事の id を trend_json に、リンクの無い文を
    # trend_markdown に残す。Daily ノートの Markdown にはリンク(host 名。items の正規 URL)を出す
    add_analyzed(conn, "https://a/1", relevance=90)
    news = news_section(
        (
            "Microsoft 365 で長時間の障害",
            "メールに影響した。",
            [(41, "https://www.news.example/m365(1)"), (42, "https://x.com/i/web/status/1")],
        ),
        ("NVIDIA の人事", "辞任が報じられた。", [(43, "https://pc.example/n")]),
    )
    digest_id = generate_digest(conn, make_config(tmp_path), logger, news=news)
    row = conn.execute("SELECT * FROM digests WHERE id = ?", (digest_id,)).fetchone()

    assert json.loads(row["trend_json"]) == {
        "events": [
            {
                "label": "Microsoft 365 で長時間の障害",
                "summary": "メールに影響した。",
                "item_ids": [41, 42],
                "source_ids": [41, 42],
            },
            {
                "label": "NVIDIA の人事",
                "summary": "辞任が報じられた。",
                "item_ids": [43],
                "source_ids": [43],
            },
        ]
    }
    assert row["trend_markdown"] == (
        "📰 今日の IT ニュース\n"
        "・Microsoft 365 で長時間の障害 — メールに影響した。\n"
        "・NVIDIA の人事 — 辞任が報じられた。"
    )
    assert (
        "## 📰 今日の IT ニュース\n"
        "- Microsoft 365 で長時間の障害\n"
        "  メールに影響した。\n"
        "  [news.example](https://www.news.example/m365%281%29) / "
        "[x.com](https://x.com/i/web/status/1)\n"
        "- NVIDIA の人事\n"
        "  辞任が報じられた。\n"
        "  [pc.example](https://pc.example/n)\n"
    ) in row["markdown"]
    assert row["markdown"].index("今日の IT ニュース") < row["markdown"].index("## 1. ")


def test_news_section_omitted_on_degraded_digest(conn, tmp_path, fixed_today) -> None:
    item = add_analyzed(conn, "https://a/1", degraded=1)
    set_analyzed_at(conn, TODAY_AT, item)
    news = news_section(("出来事", "要約。", [(item, "https://a/1")]))
    digest_id = generate_digest(conn, make_config(tmp_path), logger, news=news)
    row = conn.execute("SELECT * FROM digests WHERE id = ?", (digest_id,)).fetchone()

    assert row["status"] == "degraded"
    assert row["trend_json"] is None and row["trend_markdown"] is None
    assert "今日の IT ニュース" not in row["markdown"]


def test_force_replace_rewrites_news_section(conn, tmp_path) -> None:
    add_analyzed(conn, "https://a/1", relevance=90)
    config = make_config(tmp_path)
    first = news_section(("前の出来事", "前。", [(1, "https://a/1")]))
    generate_digest(conn, config, logger, news=first)

    generate_digest(conn, config, logger, force=True, news=None)  # 置換で節が無くなった
    row = conn.execute("SELECT trend_json, trend_markdown, markdown FROM digests").fetchone()
    assert row["trend_json"] is None and row["trend_markdown"] is None
    assert "前の出来事" not in row["markdown"]

    second = news_section(("新しい出来事", "新。", [(1, "https://a/1")]))
    generate_digest(conn, config, logger, force=True, news=second)
    row = conn.execute("SELECT trend_json FROM digests").fetchone()
    assert json.loads(row["trend_json"])["events"][0]["label"] == "新しい出来事"


def test_focus_line_is_stored_and_rendered_even_on_degraded_digest(
    conn, tmp_path, fixed_today
) -> None:
    # GH#433: 今の重点は分析に依存しないので、degraded 配信でも冒頭に出す。--force の置換で
    # 重点が無くなれば、列も行も消える
    from app.models import FocusEntry, parse_focus_json

    a = add_analyzed(conn, "https://a/1", relevance=0, degraded=1)
    set_analyzed_at(conn, TODAY_AT, a)
    focus = [FocusEntry(3, "ソフトウェアファクトリー", 4), FocusEntry(7, "外部\nサンドボックス", 2)]
    config = make_config(tmp_path)

    generate_digest(conn, config, logger, focus=focus)

    row = conn.execute("SELECT status, focus_json, markdown FROM digests").fetchone()
    assert row["status"] == "degraded"
    assert parse_focus_json(row["focus_json"]) == focus
    assert "🎯 今の重点: ソフトウェアファクトリー・外部 サンドボックス\n" in row["markdown"]

    generate_digest(conn, config, logger, force=True, focus=[])
    row = conn.execute("SELECT focus_json, markdown FROM digests").fetchone()
    assert row["focus_json"] is None and "🎯" not in row["markdown"]


def test_digest_adds_focus_bonus_only_for_topics_of_the_digest(conn, tmp_path, fixed_today) -> None:
    # GH#433 の 4 本目: digest に出す今の重点の話題に当たる記事だけ、点を足して上げる。
    # 渡された当たりでも、digest の重点に無い話題(外した話題など)の記事は足さない
    from dataclasses import replace

    from app.config import FocusConfig
    from app.models import FocusEntry

    high = [add_analyzed(conn, f"https://a/{i}", relevance=90 - i) for i in range(2)]
    focused = add_analyzed(conn, "https://a/focus", relevance=80)
    other = add_analyzed(conn, "https://a/other", relevance=82)
    config = replace(make_config(tmp_path, max_items=2), focus=FocusConfig(enabled=True))

    generate_digest(
        conn,
        config,
        logger,
        focus=[FocusEntry(3, "重点", 2)],
        focus_items={focused: 3, other: 9},
    )
    row = conn.execute("SELECT item_ids FROM digests").fetchone()
    assert json.loads(row["item_ids"]) == [focused, high[0]]  # 80 + 15 = 95

    # 重点が無い(外した・[focus] が無効)ときは点の順だけ
    generate_digest(conn, config, logger, force=True, focus=None, focus_items={focused: 3})
    row = conn.execute("SELECT item_ids FROM digests").fetchone()
    assert json.loads(row["item_ids"]) == high
