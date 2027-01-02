import json
import logging
import sqlite3
import threading
from dataclasses import replace
from html.parser import HTMLParser
from pathlib import Path

import httpx
import pytest

from app.config import Config, DigConfig, TelegramConfig
from app.db import apply_migrations, connect
from app.delivery.telegram import (
    ITEM_TEXT_MAX_CHARS,
    DeliveryError,
    TelegramApi,
    create_api,
    deliver_digest,
    escape_attr,
    escape_text,
)
from app.http import MAX_RESPONSE_BYTES
from app.jst import today_jst

logger = logging.getLogger("test-delivery")

CHAT_ID = 777


@pytest.fixture
def conn(tmp_path: Path) -> sqlite3.Connection:
    db_path = tmp_path / "intel.db"
    conn = connect(db_path)
    apply_migrations(conn, db_path)
    conn.execute("INSERT INTO sources (type, name) VALUES ('rss', 'TechCrunch')")  # id=2
    yield conn
    conn.close()


def make_config(tmp_path: Path, *, chat_id: int | None = CHAT_ID) -> Config:
    return Config(config_dir=tmp_path, telegram=TelegramConfig(owner_chat_id=chat_id))


def add_item(
    conn,
    url,
    *,
    title="記事タイトル",
    title_ja=None,
    published_at="2026-07-04T10:00:00Z",
    summary="要約テキスト。",
    reason="理由",
    implication="示唆テキスト。",
    degraded=0,
    extraction_failed=0,
    source_language=None,
) -> int:
    item_id = conn.execute(
        "INSERT INTO items (source_id, url, canonical_url, title, published_at, content_hash, "
        "status) VALUES (2, ?, ?, ?, ?, 'sha256:x', 'digested')",
        (url, url, title, published_at),
    ).lastrowid
    conn.execute(
        "INSERT INTO analyses (item_id, title_ja, summary, category, relevance_score, novelty, "
        "recommendation_reason, implication, degraded, engine, model, prompt_version, "
        "input_hash, extraction_failed, source_language) "
        "VALUES (?, ?, ?, '課題直結', 80, 'new', ?, ?, ?, 'codex-cli', 'm', 'analyze-v001', "
        "?, ?, ?)",
        (
            item_id,
            title_ja,
            summary,
            reason,
            implication,
            degraded,
            f"sha256:{url}",
            extraction_failed,
            source_language,
        ),
    )
    return item_id


def add_corrected_analysis(conn, item_id, *, by: str) -> None:
    """別の AI の確認で直した分析を足す(設計 03 §3.6)。by は最新と決まる理由。

    time は時刻が新しく、id は時刻が同じで後から足した行。time では、足した順では最後になる
    古い行も置き、時刻で選ぶことを見る。id では索引の並びを変え、id で選ぶことを見る(元の索引を
    逆順に読むと、id を指定しなくても後の行が先に出る)。
    """
    rows = [("直した題", "直した要約", "+1 hour")] if by == "time" else []
    rows.append(("古い題", "古い要約", "-1 hour"))
    if by == "id":
        rows.append(("直した題", "直した要約", "+0 hours"))
        conn.execute("DROP INDEX ix_analyses_item")
        conn.execute("CREATE INDEX ix_analyses_item ON analyses(item_id, analyzed_at DESC, id)")
    for n, (title_ja, summary, shift) in enumerate(rows):
        conn.execute(
            "INSERT INTO analyses (item_id, title_ja, summary, category, relevance_score, novelty, "
            "recommendation_reason, implication, engine, model, prompt_version, input_hash, "
            "analyzed_at) SELECT item_id, ?, ?, category, relevance_score, novelty, "
            "recommendation_reason, implication, engine, model, prompt_version, ?, "
            "strftime('%Y-%m-%dT%H:%M:%SZ', analyzed_at, ?) "
            "FROM analyses WHERE id = (SELECT MIN(id) FROM analyses WHERE item_id = ?)",
            (title_ja, summary, f"sha256:corrected-{n}", shift, item_id),
        )


def add_digest(
    conn,
    item_ids,
    *,
    status="ok",
    trend_markdown=None,
    bookmark_item_ids=None,
    trend_json=None,
    focus_json=None,
) -> int:
    return conn.execute(
        "INSERT INTO digests (digest_date, markdown, item_ids, item_count, status, "
        "trend_markdown, bookmark_item_ids, trend_json, focus_json) "
        "VALUES (?, '# md', ?, ?, ?, ?, ?, ?, ?)",
        (
            today_jst(),
            json.dumps(item_ids),
            len(item_ids),
            status,
            trend_markdown,
            json.dumps(bookmark_item_ids) if bookmark_item_ids is not None else None,
            trend_json,
            focus_json,
        ),
    ).lastrowid


# sendMessage の本文の上限(Telegram Bot API: entity を解析した後で 1〜4096 字。設計 04 §2)
TELEGRAM_TEXT_MAX = 4096


class _VisibleText(HTMLParser):
    """parse_mode=HTML の本文からタグを除き、文字参照を戻した可視テキストを集める。"""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []

    def handle_data(self, data: str) -> None:
        self.parts.append(data)


def telegram_text_error(text: str) -> str | None:
    """sendMessage の本文が Telegram の長さの制約に反すれば、その 400 の説明を返す(GH#343)。

    数えるのは HTML を解析した後の可視テキスト(href の URL は数えない)。字数は UTF-16 の
    code unit で数える(entity の offset と同じ単位。app/delivery/poller.py の entity の読み方)。
    テストの送信の模型が持ち、上限を超える本文が配信の成功と台帳の更新まで進まないようにする。
    """
    parser = _VisibleText()
    parser.feed(text)
    parser.close()
    visible = "".join(parser.parts)
    if not visible.strip():
        return "Bad Request: message text is empty"
    if len(visible.encode("utf-16-le", "surrogatepass")) // 2 > TELEGRAM_TEXT_MAX:
        return "Bad Request: message is too long"
    return None


class ApiRecorder:
    """sendMessage への実 HTTP を MockTransport で受け、payload を記録する。

    本文が Telegram の長さの制約に反すれば、実 API と同じく 400 を返す(GH#343)。
    """

    def __init__(self, fail_statuses: list[int] | None = None, *, retry_after: int = 7):
        self.requests: list[dict] = []
        self._fail_statuses = fail_statuses or []
        self._retry_after = retry_after
        self._next_message_id = 100

    def handler(self, request: httpx.Request) -> httpx.Response:
        payload = dict(httpx.QueryParams(request.content.decode()))
        self.requests.append(payload)
        if self._fail_statuses:
            status = self._fail_statuses.pop(0)
            if status == 429:
                return httpx.Response(
                    429,
                    json={
                        "ok": False,
                        "description": "Too Many Requests",
                        "parameters": {"retry_after": self._retry_after},
                    },
                )
            return httpx.Response(status, json={"ok": False, "description": f"err {status}"})
        if request.url.path.endswith("/sendMessage"):
            error = telegram_text_error(payload.get("text", ""))
            if error is not None:
                return httpx.Response(400, json={"ok": False, "description": error})
        self._next_message_id += 1
        return httpx.Response(
            200, json={"ok": True, "result": {"message_id": self._next_message_id}}
        )

    def api(self, sleeps: list[float] | None = None) -> TelegramApi:
        sleep = sleeps.append if sleeps is not None else (lambda _s: None)
        return TelegramApi("test-token", transport=httpx.MockTransport(self.handler), sleep=sleep)

    def texts(self) -> list[str]:
        return [r["text"] for r in self.requests]


class AcceptedTimeoutRecorder:
    """受理後に応答だけを失う sendMessage の模型(設計 05 §8、GH#523)。"""

    def __init__(self, timeout_calls: set[int]) -> None:
        self.timeout_calls = timeout_calls
        self.accepted: list[dict[str, str]] = []
        self.sleeps: list[float] = []
        self.events: list[str] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/sendMessage")
        payload = dict(httpx.QueryParams(request.content.decode()))
        self.accepted.append(payload)
        self.events.append("accepted")
        message_id = 100 + len(self.accepted)
        if len(self.accepted) in self.timeout_calls:
            raise httpx.ReadTimeout("response lost after acceptance", request=request)
        return httpx.Response(200, json={"ok": True, "result": {"message_id": message_id}})

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.events.append("sleep")

    def api(self) -> TelegramApi:
        return TelegramApi(
            "test-token",
            transport=httpx.MockTransport(self.handler),
            sleep=self.sleep,
            clock=lambda: 0.0,
        )


def test_delivers_header_and_items_and_marks_sent(conn, tmp_path) -> None:
    a = add_item(conn, "https://a/1", title="タイトルA")
    b = add_item(conn, "https://a/2", title="タイトルB")
    digest_id = add_digest(conn, [a, b])
    recorder = ApiRecorder()

    sent = deliver_digest(conn, make_config(tmp_path), recorder.api(), digest_id, logger)

    assert sent == 3  # ヘッダ1 + アイテム2
    texts = recorder.texts()
    assert "のダイジェスト — 2件" in texts[0]
    assert "1. <b>タイトルA</b>" in texts[1]
    assert "2. <b>タイトルB</b>" in texts[2]
    assert all(r["chat_id"] == str(CHAT_ID) for r in recorder.requests)
    row = conn.execute("SELECT delivery_status, sent_at FROM digests").fetchone()
    assert row["delivery_status"] == "sent"
    assert row["sent_at"] is not None
    ledger = conn.execute("SELECT item_id, message_id FROM digest_messages ORDER BY id").fetchall()
    assert [(r["item_id"], r["message_id"]) for r in ledger] == [(None, 101), (a, 102), (b, 103)]


def test_item_message_format_source_link_date_summary_implication(conn, tmp_path) -> None:
    a = add_item(
        conn,
        "https://a/1",
        title="タイトル",
        published_at="2026-07-04T10:00:00Z",
        summary="要約1文目。",
        implication="再提案の材料になる。",
    )
    digest_id = add_digest(conn, [a])
    recorder = ApiRecorder()
    deliver_digest(conn, make_config(tmp_path), recorder.api(), digest_id, logger)

    text = recorder.texts()[1]
    assert '<a href="https://a/1">TechCrunch</a> ・7/4' in text
    assert "要約1文目。" in text
    assert text.endswith("💡 再提案の材料になる。")
    # 4ボタン InlineKeyboard(callback_data は設計 04 §3 の形式・64バイト以内)
    markup = json.loads(recorder.requests[1]["reply_markup"])
    buttons = markup["inline_keyboard"][0]
    assert [b["callback_data"] for b in buttons] == [
        f"s:{a}:up",
        f"s:{a}:dig",
        f"s:{a}:knw",
        f"s:{a}:no",
    ]
    assert all(len(b["callback_data"].encode()) <= 64 for b in buttons)


DIG_BODY = "本文の段落です。" * 50  # 調査段の材料(既定 200 字)に足りる


def add_document(conn, item_id: int, text: str) -> None:
    conn.execute(
        "INSERT INTO documents (item_id, extracted_text, language, extraction_status,"
        " expires_at) VALUES (?, ?, 'ja', 'ok', '2099-01-01T00:00:00Z')",
        (item_id, text),
    )


@pytest.mark.parametrize("daily_cap", [2, 0])
def test_item_message_has_dig_now_button_when_body_is_enough(conn, tmp_path, daily_cap) -> None:
    # 今すぐの深掘りのボタン(GH#388)は、深掘りの段が動いていて本文が足りる記事にだけ 2 行目に付ける
    enough = add_item(conn, "https://a/1")
    short = add_item(conn, "https://a/2")
    no_body = add_item(conn, "https://a/3")
    add_document(conn, enough, DIG_BODY)
    add_document(conn, short, "短い")
    digest_id = add_digest(conn, [enough, short, no_body])
    config = replace(make_config(tmp_path), dig=DigConfig(daily_cap=daily_cap))
    recorder = ApiRecorder()
    deliver_digest(conn, config, recorder.api(), digest_id, logger)

    markups = [json.loads(r["reply_markup"]) for r in recorder.requests[1:4]]
    rows = [m["inline_keyboard"] for m in markups]
    assert all(len(row[0]) == 4 for row in rows)  # 反応の 4 ボタンは今までどおり
    if daily_cap > 0:
        assert rows[0][1][0] == {"text": "⚡ 今すぐ深掘り", "callback_data": f"g:{enough}:n"}
        assert len(f"g:{2**63 - 1}:n".encode()) <= 64
    # ⭐ 保存版(GH#757)はどの記事にも付け、今すぐと同じ行に並べる
    assert [[b["callback_data"][-1] for b in row[1]] for row in rows] == [
        ["n", "k"] if daily_cap > 0 else ["k"],
        ["k"],
        ["k"],
    ]
    assert [len(row) for row in rows] == [2, 2, 2]


def test_item_message_marks_kept_item_when_sent(conn, tmp_path) -> None:
    # GH#757: 送り直しや、前に別のメッセージで付けた記事は、⭐ に ✓ を付けて送る
    kept, other = add_item(conn, "https://a/1"), add_item(conn, "https://a/2")
    conn.execute("INSERT INTO item_keeps (item_id) VALUES (?)", (kept,))
    digest_id = add_digest(conn, [kept, other])
    recorder = ApiRecorder()
    deliver_digest(conn, make_config(tmp_path), recorder.api(), digest_id, logger)

    markups = [json.loads(r["reply_markup"]) for r in recorder.requests[1:3]]
    assert [m["inline_keyboard"][-1] for m in markups] == [
        [{"text": "⭐ 保存版 ✓", "callback_data": f"g:{kept}:o"}],
        [{"text": "⭐ 保存版", "callback_data": f"g:{other}:k"}],
    ]


ENGLISH_BODY = "The company said that sales rose in the quarter. " * 10


@pytest.mark.parametrize(("daily_cap", "translation_cap"), [(2, 20), (0, 20), (2, 0)])
def test_item_message_has_translation_button_only_for_foreign_web_articles(
    conn, tmp_path, daily_cap, translation_cap
) -> None:
    # 和訳のボタン(GH#719)は、本文のある日本語以外の Web の記事にだけ付ける。X の投稿には付けない
    english = add_item(conn, "https://a/1")
    japanese = add_item(conn, "https://a/2")
    x_post = add_item(conn, "https://x.com/i/web/status/9")
    no_body = add_item(conn, "https://a/3")
    add_document(conn, english, ENGLISH_BODY)
    add_document(conn, japanese, DIG_BODY)
    add_document(conn, x_post, ENGLISH_BODY)
    digest_id = add_digest(conn, [english, japanese, x_post, no_body])
    dig = DigConfig(daily_cap=daily_cap, translation_daily_cap=translation_cap)
    recorder = ApiRecorder()
    deliver_digest(conn, replace(make_config(tmp_path), dig=dig), recorder.api(), digest_id, logger)

    markups = [json.loads(r["reply_markup"]) for r in recorder.requests[1:5]]
    second = [
        [b["callback_data"] for row in m["inline_keyboard"][1:] for b in row] for m in markups
    ]
    now = [[f"g:{i}:n"] if daily_cap else [] for i in (english, japanese, x_post)]
    translation = [f"g:{english}:j"] if translation_cap else []
    keep = [[f"g:{i}:k"] for i in (english, japanese, x_post, no_body)]  # GH#757。どの記事にも
    assert second == [now[0] + translation + keep[0], now[1] + keep[1], now[2] + keep[2], keep[3]]
    # 1 行に 2 つまで(3 つ並べると、携帯の幅で文言が切れる)
    assert all(len(row) <= 2 for m in markups for row in m["inline_keyboard"][1:])
    assert len(f"g:{2**63 - 1}:j".encode()) <= 64


def test_html_escaping_of_title_and_url(conn, tmp_path) -> None:
    a = add_item(
        conn,
        'https://a/1?q="x"&y=<z>',
        title="<b>タグ入り & タイトル</b>",
        summary="要約 <s>",
        implication="示唆 & 例",
    )
    digest_id = add_digest(conn, [a])
    recorder = ApiRecorder()
    deliver_digest(conn, make_config(tmp_path), recorder.api(), digest_id, logger)

    text = recorder.texts()[1]
    assert "&lt;b&gt;タグ入り &amp; タイトル&lt;/b&gt;" in text
    assert 'href="https://a/1?q=&quot;x&quot;&amp;y=&lt;z&gt;"' in text
    assert "要約 &lt;s&gt;" in text
    assert "💡 示唆 &amp; 例" in text


def test_title_ja_preferred_in_item_text(conn, tmp_path) -> None:
    a = add_item(conn, "https://a/en", title="English Title", title_ja="日本語の見出し")
    digest_id = add_digest(conn, [a])
    recorder = ApiRecorder()
    deliver_digest(conn, make_config(tmp_path), recorder.api(), digest_id, logger)

    text = recorder.texts()[1]
    assert "<b>日本語の見出し</b>" in text
    assert "English Title" not in text


@pytest.mark.parametrize("by", ["time", "id"])
def test_digest_uses_the_latest_analysis(conn, tmp_path, by) -> None:
    # 直した分析があるのに、直す前の要約を送らない。記事の 1 通と 🔖 保存節の両方で見る(GH#857)
    item = add_item(conn, "https://a/1", title_ja="直す前の題", summary="直す前の要約")
    saved = add_item(conn, "https://a/2", title_ja="直す前の題", summary="直す前の要約")
    for item_id in (item, saved):
        add_corrected_analysis(conn, item_id, by=by)
    digest_id = add_digest(conn, [item], bookmark_item_ids=[saved])
    recorder = ApiRecorder()
    deliver_digest(conn, make_config(tmp_path), recorder.api(), digest_id, logger)

    header, card = recorder.texts()
    assert "直した題" in header.split("🔖")[1]
    assert "直した題" in card and "直した要約" in card
    for text in (header, card):
        assert "直す前" not in text and "古い" not in text


def test_recommendation_reason_shown_between_summary_and_implication(conn, tmp_path) -> None:
    # どの角度で推薦したか(analyses.recommendation_reason)を 🎯 行で出す(GH#90)
    a = add_item(
        conn,
        "https://a/1",
        summary="要約。",
        reason="すぐ試せる <Tips> & 手順",
        implication="示唆。",
    )
    digest_id = add_digest(conn, [a])
    recorder = ApiRecorder()
    deliver_digest(conn, make_config(tmp_path), recorder.api(), digest_id, logger)

    lines = recorder.texts()[1].splitlines()
    assert lines[2:] == ["要約。", "🎯 すぐ試せる &lt;Tips&gt; &amp; 手順", "💡 示唆。"]


@pytest.mark.parametrize(
    ("reason", "degraded"),
    [
        ("", 0),  # 理由が空なら行ごと省く
        ("LLM 分析失敗のため degraded 記録", 1),  # degraded の理由欄は記録用の定型文
    ],
)
def test_recommendation_reason_line_omitted(conn, tmp_path, reason, degraded) -> None:
    a = add_item(
        conn,
        "https://a/1",
        summary="要約。",
        reason=reason,
        implication="示唆。",
        degraded=degraded,
    )
    digest_id = add_digest(conn, [a])
    recorder = ApiRecorder()
    deliver_digest(conn, make_config(tmp_path), recorder.api(), digest_id, logger)

    text = recorder.texts()[1]
    assert "🎯" not in text
    assert text.splitlines()[2:] == ["要約。", "💡 示唆。"]


def test_long_summary_truncated_but_title_url_implication_kept(conn, tmp_path) -> None:
    a = add_item(
        conn,
        "https://a/1",
        summary="あ" * 3000,
        reason="理由は残る。",
        implication="示唆は残る。",
    )
    digest_id = add_digest(conn, [a])
    recorder = ApiRecorder()
    deliver_digest(conn, make_config(tmp_path), recorder.api(), digest_id, logger)

    text = recorder.texts()[1]
    assert len(text.removeprefix("1. ")) <= ITEM_TEXT_MAX_CHARS
    assert "…" in text  # 要約が切り詰められた
    assert text.endswith("🎯 理由は残る。\n💡 示唆は残る。")  # 推薦の理由と示唆は削らない
    assert '<a href="https://a/1">' in text  # URL も削らない


def test_extraction_failed_item_shows_note_and_keeps_reason(conn, tmp_path) -> None:
    # GH#240: 本文を読めず見出しだけで作った分析は、ソース行の次に印を出す。LLM は正常に
    # 答えているので degraded ではなく、🎯 の行(GH#90)はそのまま出す。ヘッダは通常のまま
    a = add_item(
        conn,
        "https://a/1",
        summary="見出しからの要約。",
        reason="理由。",
        implication="示唆。",
        extraction_failed=1,
    )
    digest_id = add_digest(conn, [a])
    recorder = ApiRecorder()
    deliver_digest(conn, make_config(tmp_path), recorder.api(), digest_id, logger)

    assert "⚠️" not in recorder.texts()[0]
    lines = recorder.texts()[1].splitlines()
    assert lines[2:] == [
        "⚠️ 本文を読めていない(見出しなど限られた情報だけで分析)",
        "見出しからの要約。",
        "🎯 理由。",
        "💡 示唆。",
    ]


def test_source_line_shows_original_language_only_when_not_japanese(conn, tmp_path) -> None:
    # GH#439: 見出しと要約は日本語にして出すので、元の記事が日本語でないときだけ、出典の行の
    # 最後に元の言語を出す。日本語・未判定(NULL)の記事には出さない
    en = add_item(conn, "https://a/en", title_ja="見出し", source_language="en")
    other = add_item(conn, "https://a/other", title_ja="見出し", source_language="other")
    ja = add_item(conn, "https://a/ja", source_language="ja")
    unknown = add_item(conn, "https://a/unknown")
    digest_id = add_digest(conn, [en, other, ja, unknown])
    recorder = ApiRecorder()
    deliver_digest(conn, make_config(tmp_path), recorder.api(), digest_id, logger)

    source_lines = [text.splitlines()[1] for text in recorder.texts()[1:]]
    assert source_lines[0].endswith(" ・🌐 英語")
    assert source_lines[1].endswith(" ・🌐 外国語")
    assert all("🌐" not in line for line in source_lines[2:])
    # 見出しは今のまま
    assert all("🌐" not in text.splitlines()[0] for text in recorder.texts()[1:])


def test_normal_item_has_no_extraction_note(conn, tmp_path) -> None:
    # 本文を読めた通常の項目は従来どおり(印の行は出ない。GH#240)
    a = add_item(conn, "https://a/1", summary="要約。", reason="理由。", implication="示唆。")
    digest_id = add_digest(conn, [a])
    recorder = ApiRecorder()
    deliver_digest(conn, make_config(tmp_path), recorder.api(), digest_id, logger)

    text = recorder.texts()[1]
    assert "本文を読めていない" not in text
    assert text.splitlines()[2:] == ["要約。", "🎯 理由。", "💡 示唆。"]


def test_extraction_note_not_on_degraded_item(conn, tmp_path) -> None:
    # degraded(LLM の失敗でタイトルのみ)は分析が無いので、本文の印も 🎯 も出さない(GH#240)
    a = add_item(
        conn,
        "https://a/1",
        summary="タイトル",
        reason="LLM 分析失敗のため degraded 記録",
        implication="分析なし(タイトルのみ)",
        degraded=1,
        extraction_failed=1,
    )
    digest_id = add_digest(conn, [a], status="degraded")
    recorder = ApiRecorder()
    deliver_digest(conn, make_config(tmp_path), recorder.api(), digest_id, logger)

    assert recorder.texts()[1].splitlines()[2:] == ["タイトル", "💡 分析なし(タイトルのみ)"]


def test_long_summary_with_extraction_note_stays_within_limit(conn, tmp_path) -> None:
    # 印の行も削らない行として予算に入れ、超過は要約で吸収する(1 通 1000 字。設計 04 §2)
    a = add_item(
        conn,
        "https://a/1",
        summary="あ" * 3000,
        reason="理由は残る。",
        implication="示唆は残る。",
        extraction_failed=1,
    )
    digest_id = add_digest(conn, [a])
    recorder = ApiRecorder()
    deliver_digest(conn, make_config(tmp_path), recorder.api(), digest_id, logger)

    text = recorder.texts()[1]
    # 番号を除いて、上限ちょうどまで要約で埋まる
    assert len(text.removeprefix("1. ")) == ITEM_TEXT_MAX_CHARS
    assert "…" in text
    assert text.splitlines()[2] == "⚠️ 本文を読めていない(見出しなど限られた情報だけで分析)"
    assert text.endswith("🎯 理由は残る。\n💡 示唆は残る。")


def test_truncation_never_splits_html_entity(conn, tmp_path) -> None:
    # 切り詰め境界に & が来るよう、エスケープで膨らむ文字を敷き詰める
    # (エスケープ後 slice だと末尾が「&am…」等の壊れた entity になる)
    a = add_item(conn, "https://a/1", summary="&" * 2000, implication="示唆。")
    digest_id = add_digest(conn, [a])
    recorder = ApiRecorder()
    deliver_digest(conn, make_config(tmp_path), recorder.api(), digest_id, logger)

    text = recorder.texts()[1]
    assert len(text.removeprefix("1. ")) <= ITEM_TEXT_MAX_CHARS
    # 出現する & はすべて完全な entity(&amp;)である
    stripped = text.replace("&amp;", "").replace("&lt;", "").replace("&gt;", "")
    assert "&" not in stripped
    assert "…" in text


@pytest.mark.parametrize("boundary_char", ["&", "<", ">"])
def test_truncation_boundary_chars_stay_wellformed(conn, tmp_path, boundary_char) -> None:
    # budget 境界の直前に entity 化される文字を1つ置く
    a = add_item(
        conn,
        "https://a/1",
        summary="あ" * 890 + boundary_char + "い" * 200,
        implication="",
    )
    digest_id = add_digest(conn, [a])
    recorder = ApiRecorder()
    deliver_digest(conn, make_config(tmp_path), recorder.api(), digest_id, logger)

    text = recorder.texts()[1]
    assert len(text.removeprefix("1. ")) <= ITEM_TEXT_MAX_CHARS
    # 要約行(タイトル・ソース行の次)は生の & < > を含まない(entity のみ)
    summary_line = text.splitlines()[2]
    stripped = summary_line.replace("&amp;", "").replace("&lt;", "").replace("&gt;", "")
    assert not any(c in stripped for c in "&<>")


def test_degraded_digest_header_has_warning(conn, tmp_path) -> None:
    a = add_item(conn, "https://a/1", summary="", implication="")
    digest_id = add_digest(conn, [a], status="degraded")
    recorder = ApiRecorder()
    deliver_digest(conn, make_config(tmp_path), recorder.api(), digest_id, logger)

    # 全滅(LLM の失敗)の劣化配信。本文の抽出の失敗は記事ごとに出すので、ここでは言わない(GH#240)
    assert "⚠️ 分析縮退あり(LLM の失敗でタイトルのみ)" in recorder.texts()[0]
    assert "本文" not in recorder.texts()[0]
    # summary/implication 空でもタイトル+ソース行のメッセージは成立する
    assert "1. <b>" in recorder.texts()[1]
    assert "💡" not in recorder.texts()[1]


def test_header_includes_trend_summary_html_escaped(conn, tmp_path) -> None:
    # trend_json の無い前の digest は「今日のトレンド」の文をヘッダ(冒頭)メッセージに同梱し、
    # parse_mode=HTML 用に escape する(LLM 生成の <>& で配信全体が 400 で落ちないこと。GH#75)
    a = add_item(conn, "https://a/1")
    trend = "今日のトレンド\n・A<B>&C — 権限と秘匿が話題。"
    digest_id = add_digest(conn, [a], trend_markdown=trend)
    recorder = ApiRecorder()
    deliver_digest(conn, make_config(tmp_path), recorder.api(), digest_id, logger)

    header = recorder.texts()[0]
    assert "のダイジェスト" in header  # 通常のヘッダ行
    assert "今日のトレンド" in header  # トレンド節が冒頭メッセージに載る
    assert "A&lt;B&gt;&amp;C" in header  # <>& が escape されている
    assert "A<B>&C" not in header  # 生の HTML 特殊文字は残さない


def news_json(*events) -> str:
    return json.dumps(
        {"events": [{"label": a, "summary": b, "item_ids": ids} for a, b, ids in events]},
        ensure_ascii=False,
    )


def test_header_news_section_links_reports_by_host(conn, tmp_path) -> None:
    # GH#413: 今日の IT ニュースは出来事ごとに見出し・要約・報道元のリンク(items の正規 URL、
    # 文字は host 名)を出す。見出しと要約は escape し、URL は属性として escape する
    a = add_item(conn, "https://a/1")
    report = add_item(conn, 'https://www.news.example/m365?a=1&b="2"')
    post = add_item(conn, "https://x.com/i/web/status/1")
    digest_id = add_digest(
        conn,
        [a],
        trend_markdown="📰 今日の IT ニュース\n・文だけの写し — 使わない。",
        trend_json=news_json(
            ("Microsoft 365 で<障害>&", "メールに影響した。", [report, post]),
            ("NVIDIA の人事", "辞任が報じられた。", [post]),
        ),
    )
    recorder = ApiRecorder()
    deliver_digest(conn, make_config(tmp_path), recorder.api(), digest_id, logger)

    header = recorder.texts()[0]
    assert (
        "📰 今日の IT ニュース\n1. <b>Microsoft 365 で&lt;障害&gt;&amp;</b>\nメールに影響した。\n"
    ) in header
    assert (
        '<a href="https://www.news.example/m365?a=1&amp;b=&quot;2&quot;">news.example</a>'
        ' / <a href="https://x.com/i/web/status/1">x.com</a>'
    ) in header
    # 出来事の間は 1 行あける。番号はヘッダの「🔎 N」のボタンと同じ(GH#415)
    assert "\n\n2. <b>NVIDIA の人事</b>\n辞任が報じられた。\n" in header
    assert "文だけの写し" not in header  # trend_json があれば文の写しは使わない


def test_header_news_drops_links_of_missing_items(conn, tmp_path) -> None:
    # 記事が消えて引けない id はリンクを外す。出来事の見出しと要約は残す
    a = add_item(conn, "https://a/1")
    digest_id = add_digest(conn, [a], trend_json=news_json(("消えた記事", "要約。", [999999])))
    recorder = ApiRecorder()
    deliver_digest(conn, make_config(tmp_path), recorder.api(), digest_id, logger)

    header = recorder.texts()[0]
    assert "1. <b>消えた記事</b>\n要約。" in header and "<a " not in header


def test_header_news_bounds_fields_and_counts_in_utf16(conn, tmp_path) -> None:
    # trend_json は自前の値だが、ヘッダ 1 通の上限を中身に頼らない。出来事は 6 件、リンクは 3 本
    # まで。見出し・要約・リンクの文字は UTF-16 の単位の上限で切る(絵文字は 1 字で 2)
    from app.delivery.telegram import (
        NEWS_LABEL_MAX_CHARS,
        NEWS_LINK_LABEL_MAX_CHARS,
        NEWS_SUMMARY_MAX_CHARS,
    )

    a = add_item(conn, "https://a/1")
    links = [add_item(conn, f"https://{'h' * 50}{i}.example/") for i in range(5)]
    events = [("😀" * 40, "😀" * 200, links) for _ in range(8)]
    digest_id = add_digest(conn, [a], trend_json=news_json(*events))
    recorder = ApiRecorder()
    deliver_digest(conn, make_config(tmp_path), recorder.api(), digest_id, logger)

    header = recorder.texts()[0]
    assert [n for n in range(1, 9) if f"\n{n}. <b>" in header] == [1, 2, 3, 4, 5, 6]
    assert header.count("<a href=") == 6 * 3
    label = "😀" * ((NEWS_LABEL_MAX_CHARS - 1) // 2) + "…"
    summary = "😀" * ((NEWS_SUMMARY_MAX_CHARS - 1) // 2) + "…"
    assert f"6. <b>{label}</b>\n{summary}\n" in header
    assert f">{'h' * (NEWS_LINK_LABEL_MAX_CHARS - 1)}…</a>" in header


def test_header_falls_back_to_trend_text_when_news_json_unreadable(conn, tmp_path) -> None:
    a = add_item(conn, "https://a/1")
    digest_id = add_digest(
        conn, [a], trend_markdown="今日のトレンド\n・文 — 写し。", trend_json='{"events": [1]}'
    )
    recorder = ApiRecorder()
    deliver_digest(conn, make_config(tmp_path), recorder.api(), digest_id, logger)

    assert "今日のトレンド\n・文 — 写し。" in recorder.texts()[0]


def test_empty_digest_sends_header_only(conn, tmp_path) -> None:
    digest_id = add_digest(conn, [])
    recorder = ApiRecorder()
    sent = deliver_digest(conn, make_config(tmp_path), recorder.api(), digest_id, logger)
    assert sent == 1
    assert "0件" in recorder.texts()[0]
    assert conn.execute("SELECT delivery_status FROM digests").fetchone()[0] == "sent"


def test_already_sent_digest_is_skipped(conn, tmp_path) -> None:
    a = add_item(conn, "https://a/1")
    digest_id = add_digest(conn, [a])
    conn.execute("UPDATE digests SET delivery_status = 'sent' WHERE id = ?", (digest_id,))
    recorder = ApiRecorder()
    assert deliver_digest(conn, make_config(tmp_path), recorder.api(), digest_id, logger) == 0
    assert recorder.requests == []


def test_partial_resend_sends_only_missing_messages(conn, tmp_path) -> None:
    a = add_item(conn, "https://a/1")
    b = add_item(conn, "https://a/2", title="未送信タイトル")
    digest_id = add_digest(conn, [a, b])
    # 前回: ヘッダ + item a まで送信済みで失敗した状態
    conn.execute(
        "INSERT INTO digest_messages (digest_id, item_id, message_id) VALUES (?, NULL, 1)",
        (digest_id,),
    )
    conn.execute(
        "INSERT INTO digest_messages (digest_id, item_id, message_id) VALUES (?, ?, 2)",
        (digest_id, a),
    )
    conn.execute("UPDATE digests SET delivery_status = 'failed' WHERE id = ?", (digest_id,))
    recorder = ApiRecorder()

    sent = deliver_digest(conn, make_config(tmp_path), recorder.api(), digest_id, logger)

    assert sent == 1  # item b のみ
    assert len(recorder.requests) == 1
    assert "未送信タイトル" in recorder.texts()[0]
    assert "2. <b>" in recorder.texts()[0]  # 順位は digest 内の位置を維持
    assert conn.execute("SELECT delivery_status FROM digests").fetchone()[0] == "sent"


def test_partial_resend_ignores_superseded_generation(conn, tmp_path) -> None:
    # GH#190: --force の置換で印を付けた前の世代の行は、送り直しの判定に使わない。
    # 今の世代はヘッダ + item a まで送信済みで失敗した状態。前の世代には b の行もあるが、
    # 今の世代では未送信なので b だけを送る(ヘッダと a は今の世代の行で送信済み)
    a = add_item(conn, "https://a/1")
    b = add_item(conn, "https://a/2", title="未送信タイトル")
    digest_id = add_digest(conn, [a, b])
    for item_id, message_id, superseded_at in (
        (None, 1, "2026-07-06T00:00:00Z"),
        (a, 2, "2026-07-06T00:00:00Z"),
        (b, 3, "2026-07-06T00:00:00Z"),
        (None, 4, None),
        (a, 5, None),
    ):
        conn.execute(
            "INSERT INTO digest_messages (digest_id, item_id, message_id, superseded_at) "
            "VALUES (?, ?, ?, ?)",
            (digest_id, item_id, message_id, superseded_at),
        )
    conn.execute("UPDATE digests SET delivery_status = 'failed' WHERE id = ?", (digest_id,))
    recorder = ApiRecorder()

    sent = deliver_digest(conn, make_config(tmp_path), recorder.api(), digest_id, logger)

    assert sent == 1  # item b のみ
    assert "未送信タイトル" in recorder.texts()[0]
    current = conn.execute(
        "SELECT item_id, message_id FROM digest_messages WHERE superseded_at IS NULL ORDER BY id"
    ).fetchall()
    assert [tuple(r) for r in current] == [(None, 4), (a, 5), (b, 101)]
    assert conn.execute("SELECT count(*) FROM digest_messages").fetchone()[0] == 6  # 前の世代も残る


def test_midway_failure_marks_failed_and_keeps_ledger(conn, tmp_path) -> None:
    a = add_item(conn, "https://a/1")
    b = add_item(conn, "https://a/2")
    digest_id = add_digest(conn, [a, b])
    # 3通目(item b)だけ恒久 4xx で失敗させる
    recorder = ApiRecorder()
    calls = {"n": 0}

    def failing_handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 3:
            return httpx.Response(400, json={"ok": False, "description": "Bad Request"})
        return recorder.handler(request)

    api = TelegramApi(
        "test-token", transport=httpx.MockTransport(failing_handler), sleep=lambda _s: None
    )
    with pytest.raises(DeliveryError):
        deliver_digest(conn, make_config(tmp_path), api, digest_id, logger)

    assert conn.execute("SELECT delivery_status FROM digests").fetchone()[0] == "failed"
    ledger = conn.execute("SELECT item_id FROM digest_messages ORDER BY id").fetchall()
    assert [r["item_id"] for r in ledger] == [None, a]  # ヘッダ + a は記録済み


def test_concurrent_deliveries_send_each_message_once(conn, tmp_path, caplog) -> None:
    # 朝バッチと手動の intel deliver が重なっても 1 回だけ送る(GH#192)。flock は開いた
    # ファイルごとに効くので、同じプロセスの 2 スレッド(別々の接続)で 2 プロセスを模す
    a = add_item(conn, "https://a/1")
    b = add_item(conn, "https://a/2")
    digest_id = add_digest(conn, [a, b])
    db_path = tmp_path / "intel.db"
    recorder = ApiRecorder()
    guard = threading.Lock()
    first_send = threading.Event()  # 先の配信が 1 通目を送り始めた
    release = threading.Event()  # 先の配信の 1 通目を返す
    send_while_held = threading.Event()  # 先の配信が止まっている間に別の送信が来た
    lock_wait = threading.Event()  # 後の配信がロックで待ち始めた
    second_reached = threading.Event()  # 上の 2 つのどちらか(後の配信が判断の所まで来た)

    def handler(request: httpx.Request) -> httpx.Response:
        with guard:
            response = recorder.handler(request)
            count = len(recorder.requests)
        if count == 1:
            first_send.set()
            release.wait(timeout=10)
        elif not release.is_set():
            send_while_held.set()
            second_reached.set()
        return response

    class LockWaitSignal(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            if record.getMessage() == "別の配信が実行中のため、終わるのを待つ":
                lock_wait.set()
                second_reached.set()

    results: dict[str, int] = {}
    errors: list[BaseException] = []

    def run(name: str) -> None:
        thread_conn = connect(db_path)
        api = TelegramApi(
            "test-token", transport=httpx.MockTransport(handler), sleep=lambda _s: None
        )
        try:
            results[name] = deliver_digest(
                thread_conn, make_config(tmp_path), api, digest_id, logger
            )
        except BaseException as e:  # スレッドの例外は本体で検査する
            errors.append(e)
        finally:
            thread_conn.close()

    first = threading.Thread(target=run, args=("first",))
    second = threading.Thread(target=run, args=("second",))
    signal = LockWaitSignal()
    logger.addHandler(signal)
    with caplog.at_level(logging.INFO, logger="test-delivery"):
        first.start()
        try:
            assert first_send.wait(timeout=10)
            second.start()
            # 後の配信がロックで待ち始めるまで(ロックが無ければ、台帳を読んで送るまで)待つ。
            # 時間で区切らないので、後の配信の起動が遅くても結果は変わらない
            assert second_reached.wait(timeout=10)
        finally:  # 検査が落ちてもスレッドを残さない
            release.set()
            first.join(timeout=10)
            if second.ident is not None:
                second.join(timeout=10)
            logger.removeHandler(signal)

    # 後の配信は、先の配信が台帳に書き終えるまで台帳を読まずに待った
    assert not send_while_held.is_set()
    assert lock_wait.is_set()
    assert errors == []
    assert results == {"first": 3, "second": 0}
    assert len(recorder.requests) == 3  # ヘッダ + 2 件。二重に送らない
    ledger = conn.execute("SELECT item_id, message_id FROM digest_messages ORDER BY id").fetchall()
    assert [(r["item_id"], r["message_id"]) for r in ledger] == [(None, 101), (a, 102), (b, 103)]
    assert (tmp_path / "intel.db.deliver.lock").exists()  # ロックは DB の隣


class FlakyLedgerConn:
    """digest_messages への INSERT を先頭から fail 回だけ失敗させる接続の代理(GH#225)。"""

    def __init__(self, conn: sqlite3.Connection, fail: int, error=sqlite3.OperationalError):
        self._conn = conn
        self._fail = fail
        self._error = error
        self.inserts = 0

    def execute(self, sql: str, params=()):
        if sql.startswith("INSERT INTO digest_messages"):
            self.inserts += 1
            if self._fail > 0:
                self._fail -= 1
                raise self._error("disk I/O error")
        return self._conn.execute(sql, params)


def test_ledger_write_failure_retries_record_without_resending(conn, tmp_path) -> None:
    # 送信の後の記帳が一時的に失敗しても、送り直さず記帳だけをやり直す(GH#225)
    a = add_item(conn, "https://a/1")
    digest_id = add_digest(conn, [a])
    recorder = ApiRecorder()
    sleeps: list[float] = []

    sent = deliver_digest(
        FlakyLedgerConn(conn, fail=2),
        make_config(tmp_path),
        recorder.api(),
        digest_id,
        logger,
        sleep=sleeps.append,
    )

    assert sent == 2
    assert len(recorder.requests) == 2  # ヘッダを送り直していない
    assert sleeps == [1.0, 2.0]
    ledger = conn.execute("SELECT item_id, message_id FROM digest_messages ORDER BY id").fetchall()
    assert [(r["item_id"], r["message_id"]) for r in ledger] == [(None, 101), (a, 102)]
    # 再走しても二重に送らない
    assert deliver_digest(conn, make_config(tmp_path), recorder.api(), digest_id, logger) == 0
    assert len(recorder.requests) == 2


@pytest.mark.parametrize(
    ("error", "inserts"),
    [
        (sqlite3.OperationalError, 4),  # 初回 + やり直し 3 回
        (sqlite3.IntegrityError, 1),  # 制約違反はやり直しても通らない
    ],
)
def test_ledger_write_failure_that_persists_logs_message_id_and_stops(
    conn, tmp_path, caplog, error, inserts
) -> None:
    # やり直しても記帳できなければ、送信済みの message_id をログに残して止める(GH#225)
    a = add_item(conn, "https://a/1")
    b = add_item(conn, "https://a/2")
    digest_id = add_digest(conn, [a, b])
    recorder = ApiRecorder()
    flaky = FlakyLedgerConn(conn, fail=99, error=error)

    with (
        caplog.at_level(logging.ERROR, logger="test-delivery"),
        pytest.raises(DeliveryError, match="message_id=101"),
    ):
        deliver_digest(
            flaky,
            make_config(tmp_path),
            recorder.api(),
            digest_id,
            logger,
            sleep=lambda _s: None,
        )

    assert len(recorder.requests) == 1  # 記帳できないまま先へ送らない
    assert flaky.inserts == inserts
    assert conn.execute("SELECT delivery_status FROM digests").fetchone()[0] == "failed"
    record = next(r for r in caplog.records if "台帳に記帳できない" in r.getMessage())
    assert record.item_id is None  # ヘッダ
    assert record.extra["digest_id"] == digest_id
    assert record.extra["message_id"] == 101
    # 復旧(runbook §15): ログの message_id を台帳に入れてから再走すると、ヘッダを送り直さない
    conn.execute(
        "INSERT INTO digest_messages (digest_id, item_id, message_id) VALUES (?, ?, ?)",
        (record.extra["digest_id"], record.item_id, record.extra["message_id"]),
    )
    assert deliver_digest(conn, make_config(tmp_path), recorder.api(), digest_id, logger) == 2
    assert len(recorder.requests) == 3
    assert all("のダイジェスト" not in text for text in recorder.texts()[1:])


def test_retry_on_429_honors_retry_after_then_succeeds(conn, tmp_path) -> None:
    a = add_item(conn, "https://a/1")
    digest_id = add_digest(conn, [a])
    recorder = ApiRecorder(fail_statuses=[429])
    sleeps: list[float] = []

    sent = deliver_digest(conn, make_config(tmp_path), recorder.api(sleeps), digest_id, logger)

    assert sent == 2
    assert 7 in sleeps  # retry_after 尊重
    assert conn.execute("SELECT delivery_status FROM digests").fetchone()[0] == "sent"


def test_retry_on_429_above_cap_fails_without_sleep(conn, tmp_path) -> None:
    digest_id = add_digest(conn, [])
    recorder = ApiRecorder(fail_statuses=[429], retry_after=31)
    sleeps: list[float] = []

    with pytest.raises(DeliveryError) as exc_info:
        deliver_digest(conn, make_config(tmp_path), recorder.api(sleeps), digest_id, logger)

    assert "sendMessage" in str(exc_info.value)
    assert "31" in str(exc_info.value)
    assert "30" in str(exc_info.value)
    assert "test-token" not in str(exc_info.value)
    assert sleeps == []
    assert len(recorder.requests) == 1
    assert conn.execute("SELECT delivery_status FROM digests").fetchone()[0] == "failed"


def test_retry_on_429_at_cap_waits_then_succeeds(conn, tmp_path) -> None:
    digest_id = add_digest(conn, [])
    recorder = ApiRecorder(fail_statuses=[429], retry_after=30)
    sleeps: list[float] = []

    sent = deliver_digest(conn, make_config(tmp_path), recorder.api(sleeps), digest_id, logger)

    assert sent == 1
    assert sleeps == [30]
    assert len(recorder.requests) == 2
    assert conn.execute("SELECT delivery_status FROM digests").fetchone()[0] == "sent"


def test_retry_on_429_at_last_attempt_gives_up_without_wait(conn, tmp_path) -> None:
    digest_id = add_digest(conn, [])
    recorder = ApiRecorder(fail_statuses=[500, 500, 500, 429], retry_after=31)
    sleeps: list[float] = []

    with pytest.raises(DeliveryError, match="リトライ上限"):
        deliver_digest(conn, make_config(tmp_path), recorder.api(sleeps), digest_id, logger)

    assert len(recorder.requests) == 4
    assert len(sleeps) == 3
    assert conn.execute("SELECT delivery_status FROM digests").fetchone()[0] == "failed"


def test_retry_on_5xx_then_gives_up_after_limit(conn, tmp_path) -> None:
    a = add_item(conn, "https://a/1")
    digest_id = add_digest(conn, [a])
    recorder = ApiRecorder(fail_statuses=[500, 502, 503, 500])  # 初回+リトライ3回 全滅

    with pytest.raises(DeliveryError, match="リトライ上限"):
        deliver_digest(conn, make_config(tmp_path), recorder.api(), digest_id, logger)
    assert len(recorder.requests) == 4
    assert conn.execute("SELECT delivery_status FROM digests").fetchone()[0] == "failed"


def test_read_timeout_after_acceptance_retries_same_message() -> None:
    """設計 05 §8: 稀な二重送信を許容し、取りこぼしを避ける(GH#523)。"""
    recorder = AcceptedTimeoutRecorder({1})

    message_id = recorder.api().send_message(CHAT_ID, "本文")

    assert message_id == 102
    assert len(recorder.accepted) == 2
    assert recorder.accepted[0] == recorder.accepted[1]
    assert recorder.accepted[0]["text"] == "本文"
    assert recorder.events == ["accepted", "sleep", "accepted"]
    assert len(recorder.sleeps) == 1
    assert 1.0 <= recorder.sleeps[0] < 2.0


def test_digest_read_timeout_after_acceptance_records_retry_response(conn, tmp_path) -> None:
    a = add_item(conn, "https://a/1")
    b = add_item(conn, "https://a/2")
    digest_id = add_digest(conn, [a, b])
    recorder = AcceptedTimeoutRecorder({2})

    sent = deliver_digest(conn, make_config(tmp_path), recorder.api(), digest_id, logger)

    assert sent == 3
    assert conn.execute("SELECT delivery_status FROM digests").fetchone()[0] == "sent"
    assert len(recorder.accepted) == sent + 1
    assert recorder.accepted[1] == recorder.accepted[2]
    assert recorder.accepted[0]["text"] != recorder.accepted[1]["text"]
    assert recorder.accepted[3]["text"] != recorder.accepted[1]["text"]
    assert recorder.events == ["accepted", "accepted", "sleep", "accepted", "accepted"]
    ledger = conn.execute("SELECT item_id, message_id FROM digest_messages ORDER BY id").fetchall()
    assert [tuple(row) for row in ledger] == [(None, 101), (a, 103), (b, 104)]


def test_digest_accepted_read_timeouts_exhaust_retries_without_ledger_row(conn, tmp_path) -> None:
    a = add_item(conn, "https://a/1")
    digest_id = add_digest(conn, [a])
    recorder = AcceptedTimeoutRecorder({2, 3, 4, 5})

    with pytest.raises(DeliveryError, match="リトライ上限"):
        deliver_digest(conn, make_config(tmp_path), recorder.api(), digest_id, logger)

    assert conn.execute("SELECT delivery_status FROM digests").fetchone()[0] == "failed"
    assert len(recorder.accepted) == 5
    assert all(payload == recorder.accepted[1] for payload in recorder.accepted[2:])
    assert len(recorder.sleeps) == 3
    ledger = conn.execute("SELECT item_id, message_id FROM digest_messages ORDER BY id").fetchall()
    assert [tuple(row) for row in ledger] == [(None, 101)]

    # 台帳に無い通は再走で送られる。先に届いた 4 通は取り消せない。
    retry = AcceptedTimeoutRecorder(set())
    assert deliver_digest(conn, make_config(tmp_path), retry.api(), digest_id, logger) == 1
    assert retry.accepted == [recorder.accepted[1]]


def test_permanent_4xx_does_not_retry(conn, tmp_path) -> None:
    a = add_item(conn, "https://a/1")
    digest_id = add_digest(conn, [a])
    recorder = ApiRecorder(fail_statuses=[403])

    with pytest.raises(DeliveryError, match="403"):
        deliver_digest(conn, make_config(tmp_path), recorder.api(), digest_id, logger)
    assert len(recorder.requests) == 1


@pytest.mark.parametrize("slow", [False, True])
def test_telegram_response_bounds_stop_one_send_without_token(slow: bool) -> None:
    now = [0.0]
    calls = []

    class UnendingStream(httpx.SyncByteStream):
        sent = 0

        def __iter__(self):
            while True:
                self.sent += 1
                if slow:
                    now[0] += 25
                yield b"x" if slow else bytes(1024 * 1024)

    stream = UnendingStream()

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, stream=stream)

    api = TelegramApi(
        "private-bot-token", transport=httpx.MockTransport(handler), clock=lambda: now[0]
    )
    with pytest.raises(DeliveryError) as excinfo:
        api.get_me()
    expected = "FetchDeadlineError" if slow else "ResponseTooLargeError"
    assert expected in str(excinfo.value)
    assert stream.sent == (3 if slow else MAX_RESPONSE_BYTES // (1024 * 1024) + 1)
    assert len(calls) == 1
    assert "private-bot-token" not in str(excinfo.value)
    assert "api.telegram.org" not in str(excinfo.value)


def test_telegram_long_poll_has_90_second_send_deadline() -> None:
    now = [0.0]
    calls = []

    class SlowStream(httpx.SyncByteStream):
        sent = 0

        def __iter__(self):
            while True:
                self.sent += 1
                now[0] += 31
                yield b" "

    stream = SlowStream()

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, stream=stream)

    api = TelegramApi("token", transport=httpx.MockTransport(handler), clock=lambda: now[0])
    with pytest.raises(DeliveryError, match="FetchDeadlineError"):
        api.get_updates(None)
    assert stream.sent == 3
    assert len(calls) == 1
    assert calls[0].extensions["timeout"]["read"] == 60


def test_missing_chat_id_fails_fast(conn, tmp_path) -> None:
    digest_id = add_digest(conn, [])
    with pytest.raises(DeliveryError, match="owner_chat_id"):
        deliver_digest(
            conn, make_config(tmp_path, chat_id=None), ApiRecorder().api(), digest_id, logger
        )


def test_create_api_requires_token() -> None:
    with pytest.raises(DeliveryError, match="TELEGRAM_BOT_TOKEN"):
        create_api({})


def test_invalid_published_at_drops_date_but_delivers(conn, tmp_path) -> None:
    a = add_item(conn, "https://a/1", published_at="not-a-date")
    digest_id = add_digest(conn, [a])
    recorder = ApiRecorder()
    deliver_digest(conn, make_config(tmp_path), recorder.api(), digest_id, logger)
    assert "・" not in recorder.texts()[1].splitlines()[1]  # 日付表示なし


def test_escape_helpers() -> None:
    assert escape_text("a<b>&c") == "a&lt;b&gt;&amp;c"
    assert escape_attr("a\"b'c&") == "a&quot;b&#x27;c&amp;"


def test_huge_title_is_truncated_and_delivery_succeeds(conn, tmp_path) -> None:
    # RSS 由来の異常に長いタイトル1件で Telegram の 4096 字上限を踏んで
    # 配信全体が failed にならない(タイトルにも上限。監査対応)
    a = add_item(conn, "https://a/1", title="長" * 5000, summary="要約。", implication="示唆。")
    digest_id = add_digest(conn, [a])
    recorder = ApiRecorder()

    sent = deliver_digest(conn, make_config(tmp_path), recorder.api(), digest_id, logger)

    assert sent == 2
    text = recorder.texts()[1]
    assert len(text) <= ITEM_TEXT_MAX_CHARS + 400  # タイトル上限 300 + 構造分で十分小さい
    assert "…" in text.splitlines()[0]  # タイトルが切り詰められている
    assert text.endswith("💡 示唆。")  # 示唆は残る
    assert conn.execute("SELECT delivery_status FROM digests").fetchone()[0] == "sent"


@pytest.mark.parametrize(
    ("text", "error"),
    [
        ("あ" * 4096, None),  # 上限ちょうどは受ける
        ("あ" * 4097, "too long"),
        ("<b>" + "あ" * 4096 + "</b>", None),  # タグは数えない
        ("<b>" + "あ" * 4097 + "</b>", "too long"),
        ('<a href="https://a/' + "x" * 5000 + '">リンク</a>', None),  # href の URL は数えない
        ("&amp;" * 4096, None),  # 文字参照は戻した 1 字で数える
        ("&amp;" * 4097, "too long"),
        ("😀" * 2048, None),  # 絵文字は UTF-16 の 2 単位
        ("😀" * 2048 + "あ", "too long"),
        ("", "empty"),
        ("<b> </b>", "empty"),
    ],
    ids=[
        "4096-ok",
        "4097-long",
        "tag-4096-ok",
        "tag-4097-long",
        "href-not-counted",
        "charref-4096-ok",
        "charref-4097-long",
        "emoji-4096-units-ok",
        "emoji-4097-units-long",
        "empty",
        "blank-in-tag",
    ],
)
def test_telegram_text_error_bounds(text, error) -> None:
    # GH#343: 送信の模型が持つ sendMessage の本文の制約(HTML を解析した後で 1〜4096 字)
    result = telegram_text_error(text)
    if error is None:
        assert result is None
    else:
        assert error in result


def test_recorder_rejects_text_over_telegram_limit() -> None:
    # GH#343: 模型は上限を超える本文に 400 を返す。TelegramApi は恒久の失敗として送出する
    recorder = ApiRecorder()
    api = recorder.api()

    assert api.send_message(CHAT_ID, "あ" * 4096) == 101
    with pytest.raises(DeliveryError, match="HTTP 400: Bad Request: message is too long"):
        api.send_message(CHAT_ID, "あ" * 4097)
    assert len(recorder.requests) == 2  # 400 はリトライしない


def test_header_with_every_section_full_stays_within_telegram_limit(conn, tmp_path) -> None:
    # GH#343: ヘッダ 1 通に縮退の印・ニュース節・🔖 保存節を同梱する。どれも上限いっぱいでも
    # 4096 字に収まる(各欄の上限の組み合わせの境界。模型が上限を超える本文を 400 にする)。
    # ニュース節の見出し・要約(LLM の出力)とリンクの文字(host 名)は長さを検証していない。字数は
    # UTF-16 の単位で数えるので、絵文字(1 字で 2)で埋める(GH#413・GH#394)
    from app.analysis.trend import TrendSummary, TrendTheme, _section

    links = [
        add_item(conn, f"https://{'h' * 60}.{'d' * 60}.{i}.example/" + "p" * 1800) for i in range(5)
    ]
    rows = {
        row["id"]: {"item_id": row["id"], "canonical_url": row["canonical_url"]}
        for row in conn.execute("SELECT id, canonical_url FROM items")
    }
    news = _section(
        TrendSummary(
            themes=[
                TrendTheme(label="😀" * 40, summary="😀" * 300, item_ids=links) for _ in range(10)
            ]
        ),
        rows,
    )
    trend = news.plain_text()
    # 保存節のタイトルはエスケープ後の長さで切るので、エスケープの無い字が可視の字数の最大
    bookmarks = [
        add_item(conn, f"https://b/{i}?q=" + "x" * 2000, title="保" * 500) for i in range(12)
    ]
    # 今の重点(GH#433)の名前も LLM の出力で長さを検証していない。上限の 5 個を絵文字で埋める
    from app.models import FocusEntry, focus_to_json

    focus = focus_to_json([FocusEntry(i, "😀" * 200, 1) for i in range(8)])
    digest_id = add_digest(
        conn,
        [],
        status="degraded",
        trend_markdown=trend,
        bookmark_item_ids=bookmarks,
        trend_json=news.to_json(),
        focus_json=focus,
    )
    recorder = ApiRecorder()

    assert deliver_digest(conn, make_config(tmp_path), recorder.api(), digest_id, logger) == 1
    header = recorder.texts()[0]
    assert "📰 今日の IT ニュース" in header and "🔖 保存(12件)" in header
    assert header.count("<b>😀") == 5 + 6  # 重点 5 + 出来事の見出し 6
    assert header.count("<a href=") == 6 * 3 + 10  # 出来事 6 × リンク 3 + 保存節 10
    assert conn.execute("SELECT delivery_status FROM digests").fetchone()[0] == "sent"


def test_huge_source_name_keeps_item_within_telegram_limit(conn, tmp_path) -> None:
    # GH#343・GH#356: sources.name は運用者が手で入れる値で長さを検証していない(README のソースの
    # 追加)。異常に長い名前 1 件でアイテムが Telegram の 4096 字を超え、配信全体が failed に
    # ならない(タイトルの上限と同じ考え。設計 04 §2)
    conn.execute("UPDATE sources SET name = ? WHERE id = 2", ("長" * 5000,))
    a = add_item(conn, "https://a/1", summary="要約。", implication="示唆。")
    digest_id = add_digest(conn, [a])
    recorder = ApiRecorder()

    sent = deliver_digest(conn, make_config(tmp_path), recorder.api(), digest_id, logger)

    assert sent == 2
    assert recorder.texts()[1].endswith("💡 示唆。")
    assert ">" + "長" * 79 + "…</a>" in recorder.texts()[1]  # ソース名は 80 字で切る(GH#356)
    assert conn.execute("SELECT delivery_status FROM digests").fetchone()[0] == "sent"


def test_overlong_url_is_sent_without_a_link(conn, tmp_path) -> None:
    # URL の長さは配信元が決める。上限(2,048 字)を超える 1 件があっても、題名とソース名だけを出し、
    # 後ろの記事まで届ける
    base = "https://long.example/"
    fits = add_item(conn, base + "a" * (2048 - len(base)), title="ちょうど")
    long_url = base + "b" * (2049 - len(base))
    over = add_item(conn, long_url, title="長すぎる")
    last = add_item(conn, "https://a/last", title="最後の記事")
    news = news_json(("出来事", "要約。", [over, last]))
    digest_id = add_digest(conn, [fits, over, last], bookmark_item_ids=[over], trend_json=news)
    recorder = ApiRecorder()

    sent = deliver_digest(conn, make_config(tmp_path), recorder.api(), digest_id, logger)

    header, first, second, third = recorder.texts()
    assert sent == 4
    assert "bbb" not in header + second
    assert 'long.example / <a href="https://a/last">a</a>' in header
    assert "\n1. 長すぎる" in header  # 🔖 保存の行
    assert f'<a href="{base}aaa' in first and ">TechCrunch</a>" in first
    assert second.startswith("2. <b>長すぎる</b>\nTechCrunch ・7/4\n")
    assert '<a href="https://a/last">TechCrunch</a>' in third


def test_header_includes_bookmark_section_with_escaped_links(conn, tmp_path) -> None:
    # 🔖 保存節(GH#99)はヘッダ 1 通に同梱。リンクは属性エスケープ・表示は上限つき
    a = add_item(conn, "https://a/1")
    bm = add_item(conn, "https://blog.example/a?x=1&y=2", title=None, title_ja="保存記事<A>")
    digest_id = add_digest(conn, [a], bookmark_item_ids=[bm])
    recorder = ApiRecorder()
    deliver_digest(conn, make_config(tmp_path), recorder.api(), digest_id, logger)

    header = recorder.texts()[0]
    assert "🔖 保存(1件)" in header
    assert '<a href="https://blog.example/a?x=1&amp;y=2">' in header  # 属性エスケープ
    assert "保存記事&lt;A&gt;" in header  # テキストノードもエスケープ
    assert "件のダイジェスト" not in header.split("🔖")[1]  # 節はヘッダ末尾に付く


def test_header_bookmark_section_caps_display(conn, tmp_path) -> None:
    ids = [add_item(conn, f"https://b/{i}", title=f"保存{i}") for i in range(12)]
    digest_id = add_digest(conn, [], bookmark_item_ids=ids)
    recorder = ApiRecorder()
    deliver_digest(conn, make_config(tmp_path), recorder.api(), digest_id, logger)

    header = recorder.texts()[0]
    assert "🔖 保存(12件)" in header
    assert "(他 2 件は Items ノートへ)" in header
    assert "保存11" not in header  # 11・12 件目は表示しない(保存0〜9 の 10 件)


def test_send_message_reply_target(tmp_path) -> None:
    # 質問への返事(GH#126)は質問のリプライへの返信で送る。返信先が消えていても送る
    recorder = ApiRecorder()
    api = recorder.api()

    assert api.send_message(CHAT_ID, "返事", reply_to_message_id=55) == 101
    assert api.send_message(CHAT_ID, "通常") == 102

    assert json.loads(recorder.requests[0]["reply_parameters"]) == {
        "message_id": 55,
        "allow_sending_without_reply": True,
    }
    assert "reply_parameters" not in recorder.requests[1]


def test_send_message_always_disables_link_preview(tmp_path) -> None:
    # GH#377: 本文は任意の URL を含みうるので、どの送信でもリンクプレビューを止める
    recorder = ApiRecorder()
    api = recorder.api()

    api.send_message(CHAT_ID, "通常 https://example.com/a")
    api.send_message(CHAT_ID, "返事", reply_to_message_id=55)
    api.send_message(
        CHAT_ID,
        "ボタン付き",
        reply_markup={"inline_keyboard": [[{"text": "x", "url": "https://b/"}]]},
    )

    assert len(recorder.requests) == 3
    for payload in recorder.requests:
        assert json.loads(payload["link_preview_options"]) == {"is_disabled": True}
        assert "disable_web_page_preview" not in payload


def test_digest_delivery_disables_link_preview_on_every_message(conn, tmp_path) -> None:
    # GH#377: digest のヘッダもアイテムも、送信の payload で必ずプレビューを止める
    a = add_item(conn, "https://a/1", title="タイトルA")
    b = add_item(conn, "https://a/2", title="タイトルB")
    digest_id = add_digest(conn, [a, b])
    recorder = ApiRecorder()

    deliver_digest(conn, make_config(tmp_path), recorder.api(), digest_id, logger)

    assert len(recorder.requests) == 3
    for payload in recorder.requests:
        assert json.loads(payload["link_preview_options"]) == {"is_disabled": True}


# --- ヘッダの出来事の調査のボタン(GH#415 の 4 本目) ---


def header_row(conn, digest_id: int) -> sqlite3.Row:
    return conn.execute(
        "SELECT message_id, news_json FROM digest_messages WHERE digest_id = ? AND item_id IS NULL",
        (digest_id,),
    ).fetchone()


def test_header_has_investigate_buttons_and_keeps_the_news_snapshot(conn, tmp_path) -> None:
    a = add_item(conn, "https://a/1")
    report = add_item(conn, "https://news.example/1")
    trend = json.dumps(
        {
            "events": [
                {
                    "label": f"出来事 {n}",
                    "summary": "s",
                    "item_ids": [report],
                    "source_ids": [report],
                }
                for n in range(1, 6)
            ]
            + [{"label": "材料なし", "summary": "s", "item_ids": [], "source_ids": []}]
        },
        ensure_ascii=False,
    )
    digest_id = add_digest(conn, [a], trend_json=trend)
    recorder = ApiRecorder()
    deliver_digest(conn, make_config(tmp_path), recorder.api(), digest_id, logger)

    keyboard = json.loads(recorder.requests[0]["reply_markup"])
    assert keyboard == {
        "inline_keyboard": [
            [{"text": f"🔎 {n}", "callback_data": f"e:{digest_id}:{n}"} for n in (1, 2, 3)],
            [{"text": f"🔎 {n}", "callback_data": f"e:{digest_id}:{n}"} for n in (4, 5)],
        ]
    }  # 材料の記事の無い 6 件目には付けない。1 行に 3 つまで
    assert "\n6. <b>材料なし</b>" in recorder.texts()[0]  # 番号はボタンの N と同じ
    # 押したときに読む出来事の写し(--force で trend_json が変わっても、押したメッセージの出来事)
    assert header_row(conn, digest_id)["news_json"] == trend
    items = conn.execute(
        "SELECT news_json FROM digest_messages WHERE item_id IS NOT NULL"
    ).fetchall()
    assert [row["news_json"] for row in items] == [None]


@pytest.mark.parametrize("case", ["dig_off", "no_news", "trend_text_only"])
def test_header_without_investigate_buttons(conn, tmp_path, case) -> None:
    from dataclasses import replace

    from app.config import DigConfig

    a = add_item(conn, "https://a/1")
    config = make_config(tmp_path)
    trend = news_json(("出来事", "s", [a]))
    if case == "dig_off":  # 深掘りの段が止まっている(⚡ と同じ)
        config = replace(config, dig=DigConfig(daily_cap=0))
        digest_id = add_digest(conn, [a], trend_json=trend)
    elif case == "no_news":
        digest_id = add_digest(conn, [a])
    else:  # trend_json の無い前の digest
        digest_id = add_digest(conn, [a], trend_markdown="トレンドの文")
    recorder = ApiRecorder()
    deliver_digest(conn, config, recorder.api(), digest_id, logger)
    assert "reply_markup" not in recorder.requests[0]
    assert header_row(conn, digest_id)["news_json"] is None


def test_investigate_keyboard_marks_requested_events() -> None:
    from app.delivery.telegram import investigate_keyboard
    from app.models import NewsEntry

    entries = [
        NewsEntry("A", "s", (1,), (1,)),
        NewsEntry("B", "s", (2,), (2,)),
        NewsEntry("C", "s", (), ()),
    ]
    keyboard = investigate_keyboard(7, entries, marked={2, 3})
    assert keyboard == {
        "inline_keyboard": [
            [
                {"text": "🔎 1", "callback_data": "e:7:1"},
                {"text": "🔎 2 ✓", "callback_data": "e:7:2"},
            ]
        ]
    }
    assert investigate_keyboard(7, [entries[2]]) is None


def test_header_shows_focus_names_escaped_and_bounded(conn, tmp_path) -> None:
    # GH#433: 今の重点は日付の行の次に出す。名前は LLM の出力なので escape し、UTF-16 で切る。
    # 形の壊れた focus_json は行ごと出さない
    from app.models import FocusEntry, focus_to_json

    focus = focus_to_json([FocusEntry(1, "A<b>&B", 3), FocusEntry(2, "長" * 40, 2)])
    digest_id = add_digest(conn, [], trend_markdown="傾向。", focus_json=focus)
    recorder = ApiRecorder()
    deliver_digest(conn, make_config(tmp_path), recorder.api(), digest_id, logger)
    header = recorder.texts()[0]
    first, second = header.split("\n")[:2]
    assert first.startswith("📡 ")
    long_name = "長" * 29 + "…"  # 名前の上限の 30 字で切る(Telegram の上限にも収まる)
    assert second == f"🎯 今の重点: <b>A&lt;b&gt;&amp;B</b>・<b>{long_name}</b>"

    conn.execute("DELETE FROM digest_messages")
    conn.execute("UPDATE digests SET focus_json = '{\"topics\": [1]}', delivery_status = 'pending'")
    recorder = ApiRecorder()
    deliver_digest(conn, make_config(tmp_path), recorder.api(), digest_id, logger)
    assert "🎯" not in recorder.texts()[0]


def add_focus_topics(conn, *names: str, dismissed: tuple[str, ...] = ()) -> list[int]:
    ids = []
    for name in names:
        ids.append(
            conn.execute(
                "INSERT INTO focus_topics (name, status, dismissed_at) VALUES (?, ?, ?)",
                (
                    name,
                    "dismissed" if name in dismissed else "active",
                    "2026-11-20T00:00:00Z" if name in dismissed else None,
                ),
            ).lastrowid
        )
    return ids


def test_header_has_focus_buttons_after_investigate_buttons(conn, tmp_path) -> None:
    # GH#433 の 3 本目: 今の重点を外すボタンを、出来事の調査のボタンの後ろの行に付け、写しを台帳の
    # ヘッダの行に残す。名前は 12 字で切る。外した話題は「戻す」にする
    from app.models import FocusEntry, focus_to_json

    report = add_item(conn, "https://news.example/1")
    trend = json.dumps(
        {
            "events": [
                {"label": "出来事", "summary": "s", "item_ids": [report], "source_ids": [report]}
            ]
        },
        ensure_ascii=False,
    )
    ids = add_focus_topics(conn, "A", "とても長い話題の名前ですよ", "C", dismissed=("C",))
    focus = focus_to_json(
        [
            FocusEntry(ids[0], "A", 3),
            FocusEntry(ids[1], "とても長い話題の名前ですよ", 2),
            FocusEntry(ids[2], "C", 2),
        ]
    )
    digest_id = add_digest(conn, [report], trend_json=trend, focus_json=focus)
    recorder = ApiRecorder()
    deliver_digest(conn, make_config(tmp_path), recorder.api(), digest_id, logger)

    assert json.loads(recorder.requests[0]["reply_markup"]) == {
        "inline_keyboard": [
            [{"text": "🔎 1", "callback_data": f"e:{digest_id}:1"}],
            [
                {"text": "🎯 外す: A", "callback_data": f"t:{digest_id}:1"},
                {"text": "🎯 外す: とても長い話題の名前で…", "callback_data": f"t:{digest_id}:2"},
            ],
            [{"text": "↩️ 戻す: C", "callback_data": f"u:{digest_id}:3"}],
        ]
    }
    row = conn.execute(
        "SELECT news_json, focus_json FROM digest_messages WHERE item_id IS NULL"
    ).fetchone()
    assert (row["news_json"], row["focus_json"]) == (trend, focus)


def test_header_focus_buttons_without_investigate_buttons(conn, tmp_path) -> None:
    # 深掘りの段が止まっていても、今の重点のボタンは付ける(調査のボタンと写しは付けない)
    from app.models import FocusEntry, focus_to_json

    (topic,) = add_focus_topics(conn, "A")
    focus = focus_to_json([FocusEntry(topic, "A", 3)])
    digest_id = add_digest(conn, [], trend_markdown="傾向。", focus_json=focus)
    recorder = ApiRecorder()
    config = replace(make_config(tmp_path), dig=DigConfig(daily_cap=0))
    deliver_digest(conn, config, recorder.api(), digest_id, logger)

    assert json.loads(recorder.requests[0]["reply_markup"]) == {
        "inline_keyboard": [[{"text": "🎯 外す: A", "callback_data": f"t:{digest_id}:1"}]]
    }
    row = conn.execute("SELECT news_json, focus_json FROM digest_messages").fetchone()
    assert (row["news_json"], row["focus_json"]) == (None, focus)


def test_item_without_analysis_stops_delivery(conn, tmp_path) -> None:
    present = add_item(conn, "https://a/present")
    missing = add_item(conn, "https://a/missing")
    conn.execute("DELETE FROM analyses WHERE item_id = ?", (missing,))
    digest_id = add_digest(conn, [present, missing])

    with pytest.raises(DeliveryError, match=rf"items/analyses に無い: \[{missing}\]"):
        deliver_digest(conn, make_config(tmp_path), ApiRecorder().api(), digest_id, logger)
