import json
import logging
import sqlite3
import subprocess
import sys
from pathlib import Path

import httpx
import pytest

from app.config import Config
from app.db import apply_migrations, connect
from app.extraction import extract_pending, extractor
from app.http import MAX_RESPONSE_BYTES, HttpClient
from app.models import body_unread

logger = logging.getLogger("test-extract")

LONG_BODY = "本文の段落。" * 400  # 2,400 字。フィードに同梱なら全文とみなす長さ(GH#733)
ARTICLE_HTML = f"""<!doctype html><html><head><title>t</title></head>
<body><nav>menu menu</nav><article><h1>見出し</h1><p>{LONG_BODY}</p></article></body></html>"""


def test_extractor_import_suppresses_only_socks_warning() -> None:
    socks_warning = "SOCKS support in urllib3 requires the installation of optional dependencies"
    script = """
import sys
import warnings
from urllib3.exceptions import DependencyWarning
import app.extraction.extractor
print("after extractor import", file=sys.stderr)
warnings.warn("other dependency warning", DependencyWarning)
warnings.warn(
    "SOCKS support in urllib3 requires the installation of optional dependencies",
    DependencyWarning,
)
"""
    result = subprocess.run(
        [sys.executable, "-W", "default", "-c", script],
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    import_stderr, later_stderr = result.stderr.split("after extractor import\n", 1)
    assert socks_warning not in import_stderr
    assert "other dependency warning" in later_stderr
    assert socks_warning in later_stderr


@pytest.fixture
def conn(tmp_path: Path) -> sqlite3.Connection:
    db_path = tmp_path / "intel.db"
    conn = connect(db_path)
    apply_migrations(conn, db_path)
    conn.execute("INSERT INTO sources (type, name) VALUES ('rss', 'feed-a')")  # id=2
    conn.execute("INSERT INTO sources (type, name) VALUES ('x', 'home-tl')")  # id=3
    yield conn
    conn.close()


def add_item(conn, *, source_id=2, url="https://example.com/1", raw_content=None, status="new"):
    payload = json.dumps({"raw_content": raw_content}) if raw_content else None
    cursor = conn.execute(
        "INSERT INTO items (source_id, url, canonical_url, content_hash, raw_payload, status) "
        "VALUES (?, ?, ?, 'sha256:x', ?, ?)",
        (source_id, url, url, payload, status),
    )
    return cursor.lastrowid


def make_http(handler, calls=None):
    def counting_handler(request: httpx.Request) -> httpx.Response:
        if calls is not None:
            # 接続は検証済み IP にピン留めされるため、記録は Host ヘッダ基準で行う
            host = request.headers["host"]
            calls.append(f"{request.url.scheme}://{host}{request.url.path}")
        return handler(request)

    return HttpClient(
        transport=httpx.MockTransport(counting_handler),
        resolve_host=lambda host: ["93.184.216.34"],
        sleep=lambda _s: None,
    )


def config(tmp_path: Path) -> Config:
    return Config(config_dir=tmp_path)


class AfterCandidatesConnection:
    def __init__(self, conn: sqlite3.Connection, after_fetch):
        self.conn = conn
        self.after_fetch = after_fetch

    def execute(self, sql, parameters=()):
        cursor = self.conn.execute(sql, parameters)
        if "ORDER BY coalesce(items.published_at, items.fetched_at)" not in sql:
            return cursor

        class CandidateCursor:
            def fetchall(inner_self):
                rows = cursor.fetchall()
                self.after_fetch()
                return rows

        return CandidateCursor()


def test_raw_content_sufficient_skips_http(conn, tmp_path) -> None:
    add_item(conn, raw_content=ARTICLE_HTML)
    calls: list[str] = []
    http = make_http(lambda request: httpx.Response(200, text=ARTICLE_HTML), calls)

    counts = extract_pending(conn, config(tmp_path), http, logger)
    assert counts == {"ok": 1, "partial": 0, "failed": 0}
    assert calls == []  # HTTP 節約
    doc = conn.execute("SELECT * FROM documents").fetchone()
    assert doc["extraction_status"] == "ok"
    assert "本文の段落。" in doc["extracted_text"]
    assert "menu" not in doc["extracted_text"]  # nav は除去される


def test_short_raw_content_falls_back_to_http(conn, tmp_path) -> None:
    add_item(conn, raw_content="<p>短い要約</p>")
    calls: list[str] = []
    http = make_http(lambda request: httpx.Response(200, text=ARTICLE_HTML), calls)

    counts = extract_pending(conn, config(tmp_path), http, logger)
    assert counts == {"ok": 1, "partial": 0, "failed": 0}
    assert calls == ["https://example.com/1"]


def test_slow_host_uses_only_feed_content(conn, tmp_path) -> None:
    # Reddit のスレッドのページは 1 分に 1 回しか受けないので取りに行かない(GH#424)。
    # 十分な本文のある投稿も、短い投稿も、フィードの中身だけを使う
    add_item(conn, url="https://www.reddit.com/r/a/comments/1/long/", raw_content=ARTICLE_HTML)
    short_url = "https://www.reddit.com/r/a/comments/2/short/"
    add_item(conn, url=short_url, raw_content="<p>短い投稿</p>")
    add_item(conn, url="https://old.reddit.com/r/a/comments/3/none/")
    calls: list[str] = []
    http = make_http(lambda request: httpx.Response(200, text=ARTICLE_HTML), calls)

    counts = extract_pending(conn, config(tmp_path), http, logger)

    assert calls == []
    assert counts == {"ok": 1, "partial": 1, "failed": 1}
    docs = {
        row["url"]: row
        for row in conn.execute(
            "SELECT items.url, d.* FROM documents AS d JOIN items ON items.id = d.item_id"
        )
    }
    assert docs["https://www.reddit.com/r/a/comments/1/long/"]["extraction_error"] is None
    short = docs[short_url]
    assert short["extracted_text"] == "短い投稿"
    assert short["extraction_error"] == "取得しない host(フィードの中身だけを使う)"
    assert docs["https://old.reddit.com/r/a/comments/3/none/"]["extraction_status"] == "failed"


# x.com が名乗らない取得に返す案内のページ(GH#717)。抽出すると API の短い本文より長くなる
X_JS_WALL_HTML = (
    "<!doctype html><html><body><noscript><h1>JavaScript is not available.</h1><p>"
    + "We've detected that JavaScript is disabled in this browser. " * 5
    + "</p></noscript></body></html>"
)


def test_x_pages_are_not_fetched_and_api_text_is_kept(conn, tmp_path) -> None:
    # X のページは取りに行かず、API かフィードの本文だけを使う(GH#717)。取りに行くと案内のページの
    # 文が API の本文より長く、本文がそれで上書きされていた
    short_post = "https://x.com/i/web/status/101"
    add_item(conn, source_id=3, url=short_post, raw_content="短い投稿の本文 https://t.co/abc")
    long_post = "https://x.com/i/web/status/102"
    add_item(conn, source_id=3, url=long_post, raw_content="長文ポストの全文。" * 30)
    # RSS の記事が X の投稿を指すとき(本文が無い)と、X の domain の subdomain・大文字・末尾のドット
    rss_to_x = "https://twitter.com/someone/status/103"
    add_item(conn, source_id=2, url=rss_to_x)
    add_item(conn, source_id=2, url="https://MOBILE.X.COM./someone/status/104")
    calls: list[str] = []
    http = make_http(lambda request: httpx.Response(200, text=X_JS_WALL_HTML), calls)

    counts = extract_pending(conn, config(tmp_path), http, logger)

    assert calls == []
    assert counts == {"ok": 1, "partial": 1, "failed": 2}
    docs = {
        row["url"]: row
        for row in conn.execute(
            "SELECT items.url, d.* FROM documents AS d JOIN items ON items.id = d.item_id"
        )
    }
    short = docs[short_post]
    assert short["extracted_text"] == "短い投稿の本文 https://t.co/abc"
    assert short["extraction_status"] == "partial"
    assert short["extraction_error"] == extractor._X_POST_SKIPPED
    assert docs[long_post]["extraction_status"] == "ok"
    assert docs[long_post]["extraction_error"] is None  # 十分な本文はもともと取りに行かない
    assert docs[rss_to_x]["extraction_status"] == "failed"
    assert docs[rss_to_x]["extraction_error"] == extractor._X_POST_SKIPPED
    assert not any("JavaScript" in (row["extracted_text"] or "") for row in docs.values())


def test_x_api_text_is_not_parsed_as_html(conn, tmp_path) -> None:
    # X の API の本文は HTML として読まず、手を加えない(GH#717)。HTML として読むと <repo> が
    # 消え、改行もつぶれていた。text の &amp; などは収集のとき tweet_full_text が戻してある
    note_tweet = (
        "npx skills add <repo> -g\n\n&lt;p&gt; と <p>\n" + "<p>コード例</p> の段落。\n" * 20
    )
    long_post = "https://x.com/i/web/status/201"
    add_item(conn, source_id=3, url=long_post, raw_content=note_tweet)
    short_post = "https://x.com/i/web/status/202"
    short_text = "S&P500 +1.3%\ni want >my< software\n\n書いた &lt; はそのまま"
    add_item(conn, source_id=3, url=short_post, raw_content=short_text)
    calls: list[str] = []
    http = make_http(lambda request: httpx.Response(200, text=X_JS_WALL_HTML), calls)

    counts = extract_pending(conn, config(tmp_path), http, logger)

    assert calls == []
    assert counts == {"ok": 1, "partial": 1, "failed": 0}
    texts = {
        row["url"]: row["extracted_text"]
        for row in conn.execute(
            "SELECT items.url, d.extracted_text FROM documents AS d "
            "JOIN items ON items.id = d.item_id"
        )
    }
    assert texts[long_post] == note_tweet.strip()
    assert texts[short_post] == short_text


def test_redirect_to_x_page_is_not_followed(conn, tmp_path, caplog) -> None:
    # X 以外の記事の転送先が X のページでも、そのホップは送らない(GH#717)。短い本文は残る
    add_item(conn, url="https://example.com/r", raw_content="<p>フィード同梱の短い本文</p>")
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.headers["host"] == "example.com":
            return httpx.Response(302, headers={"location": "https://x.com/i/web/status/1"})
        return httpx.Response(200, text=X_JS_WALL_HTML)

    counts = extract_pending(conn, config(tmp_path), make_http(handler, calls), logger)

    assert calls == ["https://example.com/r"]
    assert counts == {"ok": 0, "partial": 1, "failed": 0}
    doc = conn.execute("SELECT * FROM documents").fetchone()
    assert doc["extracted_text"] == "フィード同梱の短い本文"
    # 取りに行かない決まりの host と同じく、「本文を読めていない」には数えない(GH#729)
    assert doc["extraction_error"].startswith("FatalError: 取りに行かない URL")
    assert not body_unread(doc["extraction_status"], doc["extraction_error"])
    assert "本文を読めなかった記事" not in caplog.text


def test_no_raw_content_fetches_http(conn, tmp_path) -> None:
    add_item(conn)
    calls: list[str] = []
    http = make_http(lambda request: httpx.Response(200, text=ARTICLE_HTML), calls)
    extract_pending(conn, config(tmp_path), http, logger)
    assert calls == ["https://example.com/1"]


def test_fetch_failure_creates_failed_row(conn, tmp_path) -> None:
    add_item(conn)
    http = make_http(lambda request: httpx.Response(404))
    counts = extract_pending(conn, config(tmp_path), http, logger)
    assert counts == {"ok": 0, "partial": 0, "failed": 1}
    doc = conn.execute("SELECT * FROM documents").fetchone()
    assert doc["extraction_status"] == "failed"
    assert doc["extracted_text"] is None
    assert "404" in doc["extraction_error"]


def test_oversized_response_fails_item_and_rest_continue(conn, tmp_path) -> None:
    # 上限を超える応答の記事は failed にし、次の記事の抽出は続ける(GH#203)
    add_item(conn, url="https://example.com/huge")
    add_item(conn, url="https://example.com/2")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/huge":
            return httpx.Response(200, content=b"x" * (MAX_RESPONSE_BYTES + 1))
        return httpx.Response(200, text=ARTICLE_HTML)

    counts = extract_pending(conn, config(tmp_path), make_http(handler), logger)
    assert counts == {"ok": 1, "partial": 0, "failed": 1}
    docs = conn.execute(
        "SELECT extraction_status, extraction_error FROM documents ORDER BY item_id"
    ).fetchall()
    assert docs[0]["extraction_status"] == "failed"
    assert "ResponseTooLargeError" in docs[0]["extraction_error"]
    assert docs[1]["extraction_status"] == "ok"


def test_short_result_is_partial_and_short_raw_survives_fetch_failure(conn, tmp_path) -> None:
    add_item(conn, raw_content="<p>フィード同梱の短い本文だけが取れたケース</p>")
    http = make_http(lambda request: httpx.Response(500))
    counts = extract_pending(conn, config(tmp_path), http, logger)
    assert counts == {"ok": 0, "partial": 1, "failed": 0}
    doc = conn.execute("SELECT * FROM documents").fetchone()
    assert doc["extraction_status"] == "partial"
    assert "短い本文" in doc["extracted_text"]


def test_partial_from_fetch_failure_records_error(conn, tmp_path) -> None:
    add_item(conn, raw_content="<p>フィード同梱の短い本文だけが取れたケース</p>")
    http = make_http(lambda request: httpx.Response(500))
    extract_pending(conn, config(tmp_path), http, logger)
    doc = conn.execute("SELECT * FROM documents").fetchone()
    assert doc["extraction_status"] == "partial"
    assert doc["extraction_error"] is not None  # 「短い記事」と「取得失敗」を区別できる


SUMMARY = "フィードの説明文です。" * 5  # 55 字


@pytest.mark.parametrize(
    ("page", "error"),
    [
        ("", "ページに本文が無い"),
        ("<html><body><script>render()</script></body></html>", "ページに本文が無い"),
        (f"<p>{SUMMARY[:54]}</p>", "ページの本文がフィードの説明文より長くない"),
        # 同じ長さの別の文(ログインの案内など)も、読めた本文ではない
        (f"<p>{'会員だけが読めるページ' * 5}</p>", "ページの本文がフィードの説明文より長くない"),
    ],
)
def test_page_without_usable_body_records_reason(conn, tmp_path, page, error) -> None:
    # 200 でも、ページの文を使わずにフィードの説明文で済ませたなら、理由を残す(GH#729)
    add_item(conn, raw_content=f"<p>{SUMMARY}</p>")
    extract_pending(
        conn, config(tmp_path), make_http(lambda r: httpx.Response(200, html=page)), logger
    )
    doc = conn.execute("SELECT * FROM documents").fetchone()
    assert (doc["extraction_status"], doc["extraction_error"]) == ("partial", error)
    assert doc["extracted_text"] == SUMMARY


@pytest.mark.parametrize("extra", ["", "続きの文。"], ids=["same", "longer"])
def test_short_page_body_is_used_without_reason(conn, tmp_path, extra) -> None:
    # 短くてもページの文を読めた記事(フィードの説明文と同じ文のページを含む)には、理由を残さない
    page = f"<html><body><p>{SUMMARY}{extra}</p></body></html>"
    add_item(conn, raw_content=f"<p>{SUMMARY}</p>")
    extract_pending(
        conn, config(tmp_path), make_http(lambda r: httpx.Response(200, html=page)), logger
    )
    doc = conn.execute("SELECT * FROM documents").fetchone()
    assert (doc["extraction_status"], doc["extraction_error"]) == ("partial", None)
    assert doc["extracted_text"] == SUMMARY + extra


def test_page_with_same_text_in_other_whitespace_is_read(conn, tmp_path) -> None:
    # 改行の入り方だけが違う同じ文のページは、本文を読めている
    add_item(conn, raw_content="<p>First sentence. Second sentence.</p>")
    page = "<html><body><p>First sentence.<br>Second sentence.</p></body></html>"
    extract_pending(
        conn, config(tmp_path), make_http(lambda r: httpx.Response(200, html=page)), logger
    )
    doc = conn.execute("SELECT * FROM documents").fetchone()
    assert (doc["extraction_status"], doc["extraction_error"]) == ("partial", None)


def feed_text(length: int) -> str:
    """フィードに同梱の抜粋。length 字ちょうど。"""
    return ("抜粋の文。" * (length // 5 + 1))[:length]


def extract_one(conn, tmp_path, *, page=None, status=200, calls=None, **item):
    add_item(conn, **item)
    http = make_http(lambda r: httpx.Response(status, html=page or ""), calls)
    extract_pending(conn, config(tmp_path), http, logger)
    return conn.execute("SELECT * FROM documents").fetchone()


@pytest.mark.parametrize("length", [259, 1999])
def test_feed_excerpt_is_replaced_by_longer_page(conn, tmp_path, length) -> None:
    # 200 字以上でも 2,000 字に届かないフィードの文は抜粋かもしれないので、ページを読む(GH#733)
    calls: list[str] = []
    doc = extract_one(
        conn, tmp_path, raw_content=f"<p>{feed_text(length)}</p>", page=ARTICLE_HTML, calls=calls
    )
    assert len(calls) == 1
    assert (doc["extraction_status"], doc["extraction_error"]) == ("ok", None)
    assert LONG_BODY in doc["extracted_text"]


def test_feed_text_of_full_length_skips_http(conn, tmp_path) -> None:
    calls: list[str] = []
    doc = extract_one(conn, tmp_path, raw_content=f"<p>{feed_text(2000)}</p>", calls=calls)
    assert calls == []
    assert (doc["extraction_status"], doc["extracted_text"]) == ("ok", feed_text(2000))


@pytest.mark.parametrize(
    "item",
    [
        {"source_id": 3, "url": "https://example.com/from-x"},
        {"url": "https://x.com/someone/status/1"},
        {"url": "https://www.reddit.com/r/a/comments/1/"},
    ],
    ids=["x-source", "x-page", "slow-host"],
)
def test_excerpt_length_rule_keeps_pages_never_fetched(conn, tmp_path, item) -> None:
    # X の投稿と、取りに行かない決まりの host は、200 字あれば今どおり足りたものとする
    calls: list[str] = []
    doc = extract_one(
        conn, tmp_path, raw_content=feed_text(259), page=ARTICLE_HTML, calls=calls, **item
    )
    assert calls == []
    assert (doc["extraction_status"], doc["extraction_error"]) == ("ok", None)


def test_excerpt_with_failed_page_is_marked_unread(conn, tmp_path) -> None:
    # 抜粋が 200 字以上でも、ページを読めなければ ok にしない。理由を残し、表示の対象にする
    excerpt = feed_text(259)
    doc = extract_one(conn, tmp_path, raw_content=f"<p>{excerpt}</p>", status=403)
    assert doc["extraction_status"] == "partial"
    assert "403" in doc["extraction_error"]
    assert doc["extracted_text"] == excerpt
    assert body_unread(doc["extraction_status"], doc["extraction_error"])


@pytest.mark.parametrize(
    ("url", "error"),
    [
        ("https://example.com/broken-gzip", "DecodingError"),
        ("https://日本語.example/1", "UnicodeEncodeError"),
    ],
)
def test_unexpected_page_error_keeps_excerpt(conn, tmp_path, url, error) -> None:
    # 取得が想定外の例外で落ちても、手元の抜粋は失わない(GH#733)
    excerpt = feed_text(259)
    add_item(conn, url=url, raw_content=f"<p>{excerpt}</p>")
    http = make_http(
        lambda r: httpx.Response(
            200, headers={"content-encoding": "gzip"}, stream=httpx.ByteStream(b"not gzip")
        )
    )
    assert extract_pending(conn, config(tmp_path), http, logger)["partial"] == 1
    doc = conn.execute("SELECT * FROM documents").fetchone()
    assert doc["extracted_text"] == excerpt
    assert doc["extraction_error"].startswith(error)
    assert body_unread(doc["extraction_status"], doc["extraction_error"])


@pytest.mark.parametrize("target", ["https://www.reddit.com/r/a/comments/1/", "https://x.com/a/1"])
def test_excerpt_page_redirected_to_never_fetched_host(conn, tmp_path, target) -> None:
    # 転送先が取りに行かない決まりの host なら、そこへは送らずに抜粋を使う(GH#733)
    excerpt = feed_text(259)
    add_item(conn, raw_content=f"<p>{excerpt}</p>")
    calls: list[str] = []
    http = make_http(lambda r: httpx.Response(302, headers={"location": target}), calls)
    extract_pending(conn, config(tmp_path), http, logger)
    assert len(calls) == 1
    doc = conn.execute("SELECT * FROM documents").fetchone()
    assert (doc["extraction_status"], doc["extracted_text"]) == ("partial", excerpt)
    assert doc["extraction_error"].startswith("FatalError: 取りに行かない URL")
    assert not body_unread(doc["extraction_status"], doc["extraction_error"])


def test_page_shorter_than_excerpt_keeps_excerpt_as_ok(conn, tmp_path) -> None:
    # ページにも 200 字以上の本文があるなら、記事は読めている。長い方の抜粋を使う
    excerpt = feed_text(900)
    page = f"<html><body><p>{'ページの本文。' * 40}</p></body></html>"
    doc = extract_one(conn, tmp_path, raw_content=f"<p>{excerpt}</p>", page=page)
    assert (doc["extraction_status"], doc["extraction_error"]) == ("ok", None)
    assert doc["extracted_text"] == excerpt


NOTICE = "この記事を読むには会員登録とログインが必要です。" * 5  # 120 字。SUMMARY より長い


def test_short_unrelated_page_is_added_to_summary(conn, tmp_path) -> None:
    # 短いページの文は、短い記事のことも案内文のこともある。説明文を消さずに両方を残す(GH#733)。
    # 足して 200 字を超えても、本文が足りたとはしない
    summary = "正しい要約の文。" * 14  # 112 字
    page = f"<html><body><p>{NOTICE}</p></body></html>"
    doc = extract_one(conn, tmp_path, raw_content=f"<p>{summary}</p>", page=page)
    assert doc["extracted_text"] == f"{summary}\n\n{NOTICE}"
    assert len(doc["extracted_text"]) > 200
    assert (doc["extraction_status"], doc["extraction_error"]) == ("partial", None)


def test_short_page_does_not_make_long_excerpt_ok(conn, tmp_path) -> None:
    # 抜粋が 200 字以上でも、ページが短い案内文だけなら、記事を読めたことにしない
    excerpt = feed_text(259)
    page = f"<html><body><p>{NOTICE}</p></body></html>"
    doc = extract_one(conn, tmp_path, raw_content=f"<p>{excerpt}</p>", page=page)
    assert doc["extracted_text"] == excerpt
    assert (doc["extraction_status"], doc["extraction_error"]) == (
        "partial",
        "ページの本文がフィードの説明文より長くない",
    )


def test_unread_pages_are_counted_in_one_warning(conn, tmp_path, caplog) -> None:
    # 取得が全滅した朝に気付けるよう、説明文で済ませた記事も数えて 1 行で残す(GH#729)。
    # 取りに行かない決まりの host と、読めた記事は数えない
    for n in range(3):
        add_item(conn, url=f"https://example.com/{n}", raw_content=f"<p>{SUMMARY}</p>")
    add_item(conn, url="https://example.com/none")
    add_item(conn, url="https://example.com/full", raw_content=ARTICLE_HTML)
    add_item(conn, url="https://www.reddit.com/r/a/1/", raw_content=f"<p>{SUMMARY}</p>")
    add_item(conn, source_id=3, url="https://x.com/i/web/status/1", raw_content="短い投稿")
    with caplog.at_level(logging.WARNING, logger=logger.name):
        extract_pending(conn, config(tmp_path), make_http(lambda r: httpx.Response(403)), logger)
    [record] = [r for r in caplog.records if "本文を読めなかった記事" in r.getMessage()]
    assert "4 件ある(抽出した 7 件のうち)" in record.getMessage()


def test_no_unread_warning_when_every_page_is_read(conn, tmp_path, caplog) -> None:
    add_item(conn)
    with caplog.at_level(logging.WARNING, logger=logger.name):
        extract_pending(
            conn,
            config(tmp_path),
            make_http(lambda r: httpx.Response(200, html=ARTICLE_HTML)),
            logger,
        )
    assert not [r for r in caplog.records if r.name == logger.name]


def test_broken_raw_payload_isolated_and_rest_processed(conn, tmp_path) -> None:
    # json_valid は通るが object でない raw_payload(_raw_content で例外)
    conn.execute(
        "INSERT INTO items (source_id, url, canonical_url, content_hash, raw_payload) "
        "VALUES (2, 'https://example.com/broken', 'https://example.com/broken', 'sha256:b', '[]')"
    )
    add_item(conn, url="https://example.com/fine")
    http = make_http(lambda request: httpx.Response(200, text=ARTICLE_HTML))

    counts = extract_pending(conn, config(tmp_path), http, logger)
    assert counts == {"ok": 1, "partial": 0, "failed": 1}
    rows = {
        r["canonical_url"]: r["extraction_status"]
        for r in conn.execute(
            "SELECT canonical_url, extraction_status FROM documents "
            "JOIN items ON items.id = documents.item_id"
        )
    }
    assert rows["https://example.com/broken"] == "failed"
    assert rows["https://example.com/fine"] == "ok"


def test_expires_at_by_source_type(conn, tmp_path) -> None:
    add_item(conn, source_id=2, url="https://example.com/rss")
    add_item(conn, source_id=3, url="https://example.com/x", raw_content="ツイート全文 " * 30)
    http = make_http(lambda request: httpx.Response(200, text=ARTICLE_HTML))
    extract_pending(conn, config(tmp_path), http, logger)

    rows = conn.execute(
        """
        SELECT sources.type AS t,
               CAST(julianday(expires_at) - julianday(extracted_at) AS INTEGER) AS days
        FROM documents JOIN items ON items.id = documents.item_id
        JOIN sources ON sources.id = items.source_id
        """
    ).fetchall()
    by_type = {r["t"]: r["days"] for r in rows}
    assert by_type == {"rss": 30, "x": 7}


def test_already_extracted_and_non_new_items_skipped(conn, tmp_path) -> None:
    done = add_item(conn, url="https://example.com/done")
    conn.execute(
        "INSERT INTO documents (item_id, extraction_status, expires_at) "
        "VALUES (?, 'ok', '2026-08-01T00:00:00Z')",
        (done,),
    )
    add_item(conn, url="https://example.com/dup", status="duplicate")
    add_item(conn, url="https://example.com/err", status="error")

    http = make_http(lambda r: httpx.Response(200))
    counts = extract_pending(conn, config(tmp_path), http, logger)
    assert counts == {"ok": 0, "partial": 0, "failed": 0}
    assert conn.execute("SELECT count(*) FROM documents").fetchone()[0] == 1


# --- 取得した本文の復号(GH#187) ---
# ①・㈱ は Shift_JIS の Windows の拡張(cp932)にだけある文字。Python の shift_jis では読めない
SJIS_BODY = "本文の段落。①㈱" * 60


def legacy_html(meta: str, body: str) -> str:
    return (
        f"<!doctype html><html><head>{meta}<title>t</title></head>"
        f"<body><article><h1>見出し</h1><p>{body}</p></article></body></html>"
    )


def fetch_text(conn, tmp_path, content: bytes, content_type: str) -> str:
    add_item(conn)
    http = make_http(
        lambda request: httpx.Response(200, headers={"Content-Type": content_type}, content=content)
    )
    counts = extract_pending(conn, config(tmp_path), http, logger)
    assert counts == {"ok": 1, "partial": 0, "failed": 0}
    return conn.execute("SELECT extracted_text FROM documents").fetchone()[0]


@pytest.mark.parametrize(
    ("meta", "encoding", "body"),
    [
        ('<meta charset="Shift_JIS">', "cp932", SJIS_BODY),
        (
            '<meta http-equiv="Content-Type" content="text/html; charset=Shift_JIS">',
            "cp932",
            SJIS_BODY,
        ),
        ("<META HTTP-EQUIV='Content-Type' CONTENT='text/html;charset=x-sjis'>", "cp932", SJIS_BODY),
        (
            '<meta http-equiv="Content-Type" content="text/html; charset=EUC-JP">',
            "euc_jp",
            LONG_BODY,
        ),
        # 全バイトが ASCII の範囲になる文字コード(UTF-8 としても正しく読めてしまう)
        ('<meta charset="ISO-2022-JP">', "iso2022_jp", LONG_BODY),
        # コメントの中の宣言・別の属性の値の charset=・使えないラベルは使わず、次の宣言を使う
        ('<!-- a > b <meta charset="UTF-8"> --><meta charset="Shift_JIS">', "cp932", SJIS_BODY),
        (
            '<meta name="description" content="charset=utf-8" data-charset="utf-8">'
            '<meta charset="Shift_JIS">',
            "cp932",
            SJIS_BODY,
        ),
        ('<meta charset="no-such-charset"><meta charset="Shift_JIS">', "cp932", SJIS_BODY),
        ('<meta charset="idna"><meta charset="Shift_JIS">', "cp932", SJIS_BODY),
        ('<meta charset="utf-16"><meta charset="Shift_JIS">', "cp932", SJIS_BODY),
        # 属性の値の中の "<!--" や "<meta ...>" はコメントやタグではない
        ('<meta name="description" content="<!--"><meta charset="Shift_JIS">', "cp932", SJIS_BODY),
        (
            """<link title='a > <meta charset="utf-8">'><meta charset="Shift_JIS">""",
            "cp932",
            SJIS_BODY,
        ),
    ],
    ids=[
        "meta-charset-sjis",
        "http-equiv-sjis",
        "x-sjis",
        "euc-jp",
        "iso-2022-jp",
        "commented-out-meta",
        "other-attributes",
        "unknown-label-then-sjis",
        "idna-then-sjis",
        "utf16-then-sjis",
        "comment-start-in-attribute",
        "meta-in-attribute",
    ],
)
def test_meta_declared_charset_used_without_header_charset(
    conn, tmp_path, meta, encoding, body
) -> None:
    # ヘッダに charset が無く HTML の meta だけで宣言したページを UTF-8 で読んで化けさせない
    content = legacy_html(meta, body).encode(encoding)
    text = fetch_text(conn, tmp_path, content, "text/html")
    assert body in text
    assert "\ufffd" not in text  # 置換文字(読めなかったバイト)が無い


@pytest.mark.parametrize(
    "meta",
    ["", '<meta charset="utf-8">', '<meta charset="Shift_JIS">'],
    ids=["no-meta", "meta-utf8", "meta-sjis-misdeclared"],
)
def test_utf8_page_without_header_charset(conn, tmp_path, meta) -> None:
    # 正しい UTF-8 のバイト列は、宣言の有無・誤りにかかわらず従来どおり UTF-8 で読む
    content = legacy_html(meta, LONG_BODY).encode("utf-8")
    text = fetch_text(conn, tmp_path, content, "text/html")
    assert LONG_BODY in text


def test_header_charset_takes_precedence_over_meta(conn, tmp_path) -> None:
    # HTTP の charset が HTML 内の宣言より優先する。Shift_JIS は cp932 として読む
    content = legacy_html('<meta charset="utf-8">', SJIS_BODY).encode("cp932")
    text = fetch_text(conn, tmp_path, content, "text/html; charset=Shift_JIS")
    assert SJIS_BODY in text


@pytest.mark.parametrize("label", ["utf-16", "utf-32", "cp037", "idna", "rot13", "utf\x008"])
def test_unusable_meta_declaration_falls_back_to_utf8(conn, tmp_path, label) -> None:
    # 宣言そのもの(ASCII)を読めない codec(UTF-16 等)・置換つきで復号できない codec・NUL を
    # 含むラベルの宣言は使わず、UTF-8 として置換つきで読む(例外で failed にしない)
    content = legacy_html(f'<meta charset="{label}">', LONG_BODY).encode("utf-8") + b"\xff"
    text = fetch_text(conn, tmp_path, content, "text/html")
    assert LONG_BODY in text


@pytest.mark.parametrize("label", ["no-such-charset", "rot13", "idna"])
def test_unusable_header_charset_falls_back_to_utf8(conn, tmp_path, label) -> None:
    # 未知のラベル・テキスト用でない codec の宣言は使わない(例外で failed にしない)
    content = ARTICLE_HTML.encode("utf-8")
    text = fetch_text(conn, tmp_path, content, f"text/html; charset={label}")
    assert LONG_BODY in text


def binary(head: bytes) -> bytes:
    """署名の後ろに、UTF-8 として読めないバイトが続く中身(長さは ok の基準を超える)。"""
    return head + bytes(range(256)) * 20


def fetch_document(conn, tmp_path, content: bytes, content_type: str | None, *, summary=None):
    add_item(conn, raw_content=summary)
    headers = {} if content_type is None else {"Content-Type": content_type}
    http = make_http(lambda request: httpx.Response(200, headers=headers, content=content))
    extract_pending(conn, config(tmp_path), http, logger)
    return conn.execute(
        "SELECT extraction_status, extraction_error, extracted_text FROM documents"
    ).fetchone()


@pytest.mark.parametrize(
    ("head", "content_type", "kind"),
    [
        (b"%PDF-1.7\n", "application/pdf", "PDF"),
        (b"%PDF-1.7\n", "text/html; charset=utf-8", "PDF"),
        (b"\r\n%PDF-1.7\n", None, "PDF"),
        (b"\x89PNG\r\n\x1a\n", "text/html", "PNG"),
        (b"\xff\xd8\xff\xe0", "text/html", "JPEG"),
        (b"GIF89a", "text/html", "GIF"),
        (b"PK\x03\x04", "application/octet-stream", "zip"),
        (b"PK\x05\x06", "application/octet-stream", "zip"),
        (b"\x00\x00\x00\x20ftypisom", "text/html", "mp4 など"),
    ],
)
def test_binary_signature_is_not_stored_as_body(conn, tmp_path, head, content_type, kind) -> None:
    # PDF や画像の中身を、本文として ok にしない(GH#729)。種類が HTML でも、先頭の署名で見分ける
    doc = fetch_document(conn, tmp_path, binary(head), content_type)
    assert tuple(doc) == ("failed", f"本文として読めない応答({kind})", None)


@pytest.mark.parametrize(
    ("content_type", "kind"),
    [
        ("application/pdf", "PDF"),
        ("Application/PDF; qs=0.001", "PDF"),
        ("application/zip", "zip"),
        ("image/webp", "画像"),
        ("audio/mpeg", "音声"),
        ("video/webm", "動画"),
    ],
)
def test_binary_content_type_is_not_stored_as_body(conn, tmp_path, content_type, kind) -> None:
    # 署名の表に無い形は、応答の種類で見分ける。中身が文字として読めても本文にしない
    doc = fetch_document(conn, tmp_path, LONG_BODY.encode(), content_type)
    assert tuple(doc) == ("failed", f"本文として読めない応答({kind})", None)


@pytest.mark.parametrize("encoding", ["cp932", "euc_jp"])
def test_garbled_page_is_not_stored_as_body(conn, tmp_path, encoding) -> None:
    # 宣言の無い Shift_JIS・EUC-JP のページは置換文字だらけになる。長さだけで ok にしない
    doc = fetch_document(conn, tmp_path, legacy_html("", LONG_BODY).encode(encoding), "text/html")
    assert tuple(doc) == ("failed", "本文として読めない応答(文字化け)", None)


@pytest.mark.parametrize(
    ("replaced", "status"), [(1, "ok"), (99, "ok"), (100, "failed")], ids=["one", "under", "limit"]
)
def test_garbled_limit_is_a_tenth_of_the_text(conn, tmp_path, replaced, status) -> None:
    # 読めないバイトが少し混じるだけのページは今までどおり読む。境は、取り出した文の 1 割
    content = b"<html><body><p>" + b"\xff" * replaced + b"a" * (1000 - replaced)
    doc = fetch_document(conn, tmp_path, content + b"</p></body></html>", "text/html")
    assert doc["extraction_status"] == status
    if status == "ok":
        assert doc["extracted_text"].count("\ufffd") == replaced


@pytest.mark.parametrize("head", ["", "<h1>ftype コマンドの使い方</h1>"], ids=["article", "ftype"])
def test_html_without_content_type_is_read(conn, tmp_path, head) -> None:
    # 応答の種類を書かないサイトのページは、今までどおり読む(読める種類の一覧にはしない)。
    # mp4 の署名(5 バイト目からの ftyp)と同じ位置に同じ字が来るだけの HTML も、動画と誤らない
    doc = fetch_document(conn, tmp_path, (head + ARTICLE_HTML).encode(), None)
    assert doc["extraction_status"] == "ok"
    assert doc["extraction_error"] is None


def test_unreadable_page_keeps_feed_summary_and_reason(conn, tmp_path) -> None:
    # フィードの説明文があれば、それだけを残し、ページを読めなかった理由も残す
    doc = fetch_document(
        conn, tmp_path, binary(b"%PDF-1.7\n"), "application/pdf", summary="<p>短い説明</p>"
    )
    assert tuple(doc) == ("partial", "本文として読めない応答(PDF)", "短い説明")


def test_time_budget_processes_newest_first_and_defers_rest(conn, tmp_path) -> None:
    # 段全体の時間の上限(GH#340)。新しい記事(公開日時、無ければ取得日時)から処理し、
    # 上限に達したら残りは documents を作らず new のまま次の実行へ回す
    def add(url: str, published: str | None, fetched: str) -> int:
        item_id = add_item(conn, url=url, raw_content=ARTICLE_HTML)
        conn.execute(
            "UPDATE items SET published_at = ?, fetched_at = ? WHERE id = ?",
            (published, fetched, item_id),
        )
        return item_id

    oldest = add("https://example.com/old", "2026-10-01T00:00:00Z", "2026-10-30T00:00:00Z")
    newest = add("https://example.com/new", "2026-10-29T00:00:00Z", "2026-10-29T00:00:00Z")
    undated = add("https://example.com/undated", None, "2026-10-28T00:00:00Z")
    ticks = iter([0.0, 0.0, 0.0, 600.0])  # 開始・1 件目・2 件目の前・3 件目の前(上限ちょうど)
    http = make_http(lambda request: httpx.Response(404))

    counts = extract_pending(
        conn, config(tmp_path), http, logger, run_id="run-1", clock=lambda: next(ticks)
    )

    assert counts == {"ok": 2, "partial": 0, "failed": 0}
    extracted = {r[0] for r in conn.execute("SELECT item_id FROM documents")}
    assert extracted == {newest, undated}
    cuts = conn.execute("SELECT run_id, kind, source_id, deferred FROM budget_cuts").fetchall()
    assert [tuple(r) for r in cuts] == [("run-1", "extract_time", None, 1)]
    assert conn.execute("SELECT status FROM items WHERE id = ?", (oldest,)).fetchone()[0] == "new"

    # 次の実行で残りを処理する
    counts = extract_pending(conn, config(tmp_path), http, logger)
    assert counts == {"ok": 1, "partial": 0, "failed": 0}
    assert conn.execute("SELECT count(*) FROM documents").fetchone()[0] == 3


def test_document_added_after_candidate_query_is_skipped(conn, tmp_path) -> None:
    first = add_item(conn, url="https://example.com/first", raw_content=ARTICLE_HTML)
    second = add_item(conn, url="https://example.com/second", raw_content=ARTICLE_HTML)

    def add_competing_document() -> None:
        conn.execute(
            "INSERT INTO documents (item_id, extraction_status, expires_at) "
            "VALUES (?, 'ok', '2027-01-01')",
            (second,),
        )

    counts = extract_pending(
        AfterCandidatesConnection(conn, add_competing_document),
        config(tmp_path),
        make_http(lambda request: httpx.Response(404)),
        logger,
    )

    assert counts == {"ok": 1, "partial": 0, "failed": 0}
    assert [
        tuple(row)
        for row in conn.execute("SELECT item_id, extraction_status FROM documents ORDER BY item_id")
    ] == [(first, "ok"), (second, "ok")]


def test_item_no_longer_new_after_candidate_query_is_skipped(conn, tmp_path) -> None:
    first = add_item(conn, url="https://example.com/first", raw_content=ARTICLE_HTML)
    second = add_item(conn, url="https://example.com/second", raw_content=ARTICLE_HTML)

    def skip_competing_item() -> None:
        conn.execute("UPDATE items SET status = 'skipped' WHERE id = ?", (second,))

    counts = extract_pending(
        AfterCandidatesConnection(conn, skip_competing_item),
        config(tmp_path),
        make_http(lambda request: httpx.Response(404)),
        logger,
    )

    assert counts == {"ok": 1, "partial": 0, "failed": 0}
    assert [row[0] for row in conn.execute("SELECT item_id FROM documents")] == [first]
    status = conn.execute("SELECT status FROM items WHERE id = ?", (second,)).fetchone()[0]
    assert status == "skipped"


def test_document_added_during_extraction_is_not_counted(conn, tmp_path, monkeypatch) -> None:
    first = add_item(conn, url="https://example.com/first", raw_content=ARTICLE_HTML)
    second = add_item(conn, url="https://example.com/second", raw_content=ARTICLE_HTML)
    original_extract_text = extractor._extract_text

    def extract_with_race(html):
        existing = conn.execute(
            "SELECT count(*) FROM documents WHERE item_id = ?", (second,)
        ).fetchone()[0]
        if existing == 0:
            conn.execute(
                "INSERT INTO documents (item_id, extraction_status, expires_at) "
                "VALUES (?, 'ok', '2027-01-01')",
                (second,),
            )
        return original_extract_text(html)

    monkeypatch.setattr(extractor, "_extract_text", extract_with_race)
    counts = extract_pending(
        conn, config(tmp_path), make_http(lambda request: httpx.Response(404)), logger
    )

    assert counts == {"ok": 1, "partial": 0, "failed": 0}
    assert [row[0] for row in conn.execute("SELECT item_id FROM documents ORDER BY item_id")] == [
        first,
        second,
    ]


def test_exception_after_competing_document_does_not_stop_loop(conn, tmp_path, monkeypatch) -> None:
    first = add_item(conn, url="https://example.com/first", raw_content=ARTICLE_HTML)
    second = add_item(conn, url="https://example.com/second", raw_content=ARTICLE_HTML)
    original_extract = extractor._extract_item

    def extract_with_race(connection, cfg, http, row):
        if row["id"] == second:
            conn.execute(
                "INSERT INTO documents (item_id, extraction_status, expires_at) "
                "VALUES (?, 'ok', '2027-01-01')",
                (second,),
            )
            raise ValueError("late extraction failure")
        return original_extract(connection, cfg, http, row)

    monkeypatch.setattr(extractor, "_extract_item", extract_with_race)
    counts = extract_pending(
        conn, config(tmp_path), make_http(lambda request: httpx.Response(404)), logger
    )

    assert counts == {"ok": 1, "partial": 0, "failed": 0}
    assert [row[0] for row in conn.execute("SELECT item_id FROM documents ORDER BY item_id")] == [
        first,
        second,
    ]


def test_candidate_query_is_inside_stage_budget(conn, tmp_path) -> None:
    add_item(conn, raw_content=ARTICLE_HTML)
    now = 0.0

    def advance_clock() -> None:
        nonlocal now
        now = 601.0

    counts = extract_pending(
        AfterCandidatesConnection(conn, advance_clock),
        config(tmp_path),
        make_http(lambda request: httpx.Response(404)),
        logger,
        clock=lambda: now,
    )

    assert counts == {"ok": 0, "partial": 0, "failed": 0}
    assert conn.execute("SELECT count(*) FROM documents").fetchone()[0] == 0
    assert [tuple(row) for row in conn.execute("SELECT kind, deferred FROM budget_cuts")] == [
        ("extract_time", 1)
    ]


def test_many_candidates_fetch_full_rows_one_at_a_time(conn, tmp_path) -> None:
    for index in range(30):
        add_item(conn, url=f"https://example.com/{index}", raw_content=ARTICLE_HTML * 10)
    queries = []
    conn.set_trace_callback(queries.append)
    try:
        counts = extract_pending(
            conn, config(tmp_path), make_http(lambda request: httpx.Response(404)), logger
        )
    finally:
        conn.set_trace_callback(None)

    assert counts == {"ok": 30, "partial": 0, "failed": 0}
    candidates = [sql for sql in queries if "ORDER BY coalesce(items.published_at" in sql]
    assert len(candidates) == 1
    assert "SELECT items.id FROM items" in candidates[0]
    full_rows = [sql for sql in queries if "SELECT items.*" in sql]
    assert len(full_rows) == 30
    assert all("WHERE items.id = " in sql for sql in full_rows)


def test_run_deadline_cuts_extract_before_stage_budget(conn, tmp_path) -> None:
    first = add_item(conn, url="https://example.com/first", raw_content=ARTICLE_HTML)
    second = add_item(conn, url="https://example.com/second", raw_content=ARTICLE_HTML)
    ticks = iter([0.0, 0.0, 60.0])
    counts = extract_pending(
        conn,
        config(tmp_path),
        make_http(lambda request: httpx.Response(404)),
        logger,
        run_id="run-1",
        clock=lambda: next(ticks),
        pre_delivery_deadline=30.0,
    )
    assert counts == {"ok": 1, "partial": 0, "failed": 0}
    assert conn.execute("SELECT count(*) FROM documents").fetchone()[0] == 1
    assert conn.execute("SELECT status FROM items WHERE id = ?", (first,)).fetchone()[0] == "new"
    assert conn.execute("SELECT status FROM items WHERE id = ?", (second,)).fetchone()[0] == "new"
    assert [tuple(r) for r in conn.execute("SELECT kind, deferred FROM budget_cuts")] == [
        ("extract_deadline", 1)
    ]
