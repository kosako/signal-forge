"""本文抽出 — items から documents(TTL 付き本文キャッシュ)を生成する。

- 対象: status='new' かつ documents 未生成の items(duplicate/skipped/error は対象外)
- raw_payload の raw_content(RSS 全文フィード等)から十分な本文が取れれば HTTP を
  節約する。取れないときのみ共通 HTTP クライアント(SSRF ガード付き)で取得し、HTTP の
  charset と HTML 内の meta の宣言を考慮して復号する(GH#187)。RSS の文は抜粋のことが
  多いので、2,000 字に届かなければページも見て、長い方を使う(GH#733)
- X のページ(x.com・twitter.com)は取りに行かず、API かフィードの本文だけを使う。x.com は
  投稿の中身を返さず、JavaScript の案内のページを返す(GH#717)。X の API の本文は HTML として
  読まない
- PDF・画像などの応答と、置換文字だらけの(文字コードの分からない)ページは、本文なしにして
  理由を extraction_error に残す(GH#729)。PDF から本文を取り出す機能は持たない
- failed も documents 行を作って黙って脱落させない(本文なしでタイトル+メタだけの分析に
  回り、配信とノートに「本文を読めていない」と出る。設計 00 §6・GH#240)
- expires_at は挿入時に確定: ソース別 TTL(RSS/manual 30日・X 7日。設計 01 §6)
- 段全体の時間の上限([extract].time_budget_s。GH#340): 新しい記事から処理し、次の記事に進む
  前に確かめる。残りは documents を作らず new のまま次の実行へ回す(事前選別は documents の
  行が無い記事を選ばないので、本文なしで分析されない。設計 03 §2)
"""

from __future__ import annotations

import codecs
import json
import logging
import re
import sqlite3
import time
import warnings
from collections.abc import Callable

import httpx
from urllib3.exceptions import DependencyWarning

from app.config import Config
from app.connectors.base import FatalError, RetryableError
from app.db import record_budget_cut
from app.http import HttpClient, is_slow_host
from app.models import FETCH_SKIPPED_PREFIX, body_unread
from app.normalize import is_x_url

with warnings.catch_warnings():
    warnings.filterwarnings(
        "ignore",
        message=r"^SOCKS support in urllib3 requires the installation of optional dependencies",
        category=DependencyWarning,
    )
    import trafilatura

# これ未満の抽出結果は partial(本文の体をなしていない可能性が高く、分析品質に注意が要る)
MIN_OK_CHARS = 200
# RSS の記事は、フィードに同梱の文がこの長さに届かなければ、抜粋かもしれないとみてページも取りに
# 行く(GH#733)。分析に渡す本文の長さ([analysis].body_max_chars の既定)と同じにする。抜粋は
# content と summary のどちらにも入るので、欄では見分けない
FULL_TEXT_CHARS = 2000
# 1 分に 1 回の host のページを取りに行かなかった記録(extraction_error。GH#424)
_SLOW_HOST_SKIPPED = f"{FETCH_SKIPPED_PREFIX}(フィードの中身だけを使う)"
# X のページを取りに行かなかった記録(extraction_error。GH#717)。x.com は名乗らない取得に
# 投稿の中身を返さず、JavaScript の案内のページを 200 で返す(その文で API の本文を上書きしていた)
_X_POST_SKIPPED = f"{FETCH_SKIPPED_PREFIX}(X の投稿は API かフィードの本文だけを使う)"
# ページは取れたが、その文を使わなかった記録(extraction_error。GH#729)
_EMPTY_PAGE = "ページに本文が無い"
_NOT_LONGER_PAGE = "ページの本文がフィードの説明文より長くない"

# 本文として読めない応答(GH#729)。中身を文字にしても長さだけは足りるので、読む前に見分ける。
# 読める種類の一覧にはしない: 種類を書かない・誤って書くサイトの、読めている記事まで落とすため。
# 理由(extraction_error)は下の表の語だけで作り、応答から取った文字列を入れない
_UNREADABLE = "本文として読めない応答({kind})"
# 先頭の署名と種類の名前。種類を text/html と書いた PDF なども見分ける
_BINARY_SIGNATURES = (
    (b"%PDF-", "PDF"),
    (b"\x89PNG\r\n\x1a\n", "PNG"),
    (b"\xff\xd8\xff", "JPEG"),
    (b"GIF87a", "GIF"),
    (b"GIF89a", "GIF"),
    (b"PK\x03\x04", "zip"),
    (b"PK\x05\x06", "zip"),  # 中身の無い zip
)
_BINARY_TYPES = {"application/pdf": "PDF", "application/zip": "zip"}
_BINARY_TYPE_PREFIXES = (("image/", "画像"), ("audio/", "音声"), ("video/", "動画"))
# 取り出した文に占める置換文字の割合が、これ以上なら文字化けとみなす。PDF・画像・宣言の無い
# Shift_JIS のページは 5 割前後かそれ以上、読めている記事は多くても数 % だった(2026-12-23 に実測)
_GARBLED_SHARE = 0.1

# HTML 内の文字コード宣言。宣言は <head> の冒頭に置かれるので先頭だけを、WHATWG の prescan と
# 同じく先頭から順に、コメント・タグ(引用符の中の値は値として読み飛ばす)・<! や <? の区切りに
# 分けて読む。<meta> の charset 属性か、http-equiv="Content-Type" の content 属性の charset=
# だけを使う(コメントの中・別の属性の値に含まれる宣言は使わない)
_META_SCAN_BYTES = 4096
_PRESCAN_RE = re.compile(
    rb"""<!--.*?(?:-->|\Z)"""
    rb"""|<(/?)([A-Za-z][^\s/>]*)((?:[^>"']|"[^"]*"|'[^']*')*)>?"""
    rb"""|<[!/?][^>]*>?""",
    re.DOTALL,
)
_ATTR_RE = re.compile(rb"""([^\s"'=/>]+)(?:\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'>]*)))?""")
_CONTENT_CHARSET_RE = re.compile(rb"""charset\s*=\s*["']?\s*([^\s"';]+)""", re.IGNORECASE)
# 宣言は ASCII で書かれている。これを同じ文字として読めない codec(UTF-16/32・EBCDIC など)や
# 置換つきで復号できない codec(idna など)の宣言は誤りとして、次の宣言を見る(WHATWG が meta
# の UTF-16 の宣言を UTF-8 として扱うのと同じ考え)
_ASCII_PROBE = b'<meta charset="">'
# ラベルの読み替え(ブラウザが従う WHATWG Encoding に合わせる): Shift_JIS は Windows の拡張
# (①・㈱ など)を含む cp932 として読む。x-sjis / x-euc-jp は Python の codecs が知らない古いラベル
_LEGACY_LABELS = {"x-sjis": "cp932", "x-euc-jp": "euc_jp"}
_CODEC_OVERRIDES = {"shift_jis": "cp932"}


def extract_pending(
    conn: sqlite3.Connection,
    config: Config,
    http: HttpClient,
    logger: logging.Logger,
    *,
    run_id: str | None = None,
    clock: Callable[[], float] = time.monotonic,
    pre_delivery_deadline: float | None = None,
) -> dict[str, int]:
    """未抽出の items を新しい記事から処理し、status 別件数を返す。アイテム単位でエラー隔離する。"""
    counts = {"ok": 0, "partial": 0, "failed": 0}
    unread = 0  # 本文を読めないまま分析に回る記事(failed と、説明文で済ませた partial)
    stage_deadline = clock() + config.extract.time_budget_s
    deadline = (
        min(stage_deadline, pre_delivery_deadline)
        if pre_delivery_deadline is not None
        else stage_deadline
    )
    cut_kind = (
        "extract_deadline"
        if pre_delivery_deadline is not None and pre_delivery_deadline <= stage_deadline
        else "extract_time"
    )
    limit_label = (
        "通算期限"
        if cut_kind == "extract_deadline"
        else f"時間の上限({config.extract.time_budget_s} 秒)"
    )
    # 新しい記事 = 公開日時(無ければ取得日時)の新しい順。時間の上限で打ち切ったとき、鮮度の
    # 規則(設計 03 §2 規則2)で落ちにくい記事の本文を先に読む
    item_ids = conn.execute(
        """
        SELECT items.id FROM items
        JOIN sources ON sources.id = items.source_id
        WHERE items.status = 'new'
          AND NOT EXISTS (SELECT 1 FROM documents WHERE documents.item_id = items.id)
        ORDER BY coalesce(items.published_at, items.fetched_at) DESC, items.id DESC
        """
    ).fetchall()

    for index, item_id in enumerate(item_ids):
        if clock() >= deadline:
            deferred = len(item_ids) - index
            logger.warning(
                f"extract の段が{limit_label}に達した。残りの {deferred} 件は次の実行へ回す",
                extra={"run_id": run_id, "stage": "extract", "extra": {"deferred": deferred}},
            )
            record_budget_cut(conn, cut_kind, deferred=deferred, run_id=run_id)
            break
        row = conn.execute(
            """
            SELECT items.*, sources.type AS source_type FROM items
            JOIN sources ON sources.id = items.source_id
            WHERE items.id = ? AND items.status = 'new'
              AND NOT EXISTS (SELECT 1 FROM documents WHERE documents.item_id = items.id)
            """,
            (item_id[0],),
        ).fetchone()
        if row is None:
            continue
        try:
            outcome = _extract_item(conn, config, http, row)
        except Exception as e:  # 予期しない例外(壊れた raw_payload 等)も隔離して続行
            error = f"{type(e).__name__}: {e}"
            inserted = _insert_document(conn, config, row, text=None, status="failed", error=error)
            outcome = ("failed", error) if inserted else None
        if outcome is None:
            continue
        status, error = outcome
        counts[status] += 1
        unread += body_unread(status, error)
        if status == "failed":
            logger.warning(
                "本文抽出に失敗(本文なしで分析に回る)",
                extra={"run_id": run_id, "stage": "extract", "item_id": row["id"]},
            )
    if unread:
        # 取得が全滅しても、説明文があれば partial になり、上の WARNING が出ない。件数で気付けるよう
        # 1 行で残す(GH#729)。記事ごとの理由は documents.extraction_error にある
        logger.warning(
            f"本文を読めなかった記事が {unread} 件ある(抽出した {sum(counts.values())} 件のうち)",
            extra={"run_id": run_id, "stage": "extract", "extra": {"unread": unread}},
        )
    logger.info(
        "extract 完了",
        extra={"run_id": run_id, "stage": "extract", "extra": counts},
    )
    return counts


def _extract_item(
    conn: sqlite3.Connection, config: Config, http: HttpClient, row: sqlite3.Row
) -> tuple[str, str | None] | None:
    """1 件を抽出して documents に残す。(extraction_status, extraction_error)。別の実行が先に
    残していたら None。"""
    text: str | None = None
    page_text: str | None = None
    error: str | None = None

    raw_content = _raw_content(row)
    if raw_content:
        # 全文フィード等の同梱本文から先に試み、十分ならネットワークに出ない。X の API の本文は
        # HTML でないので、HTML として読まない(GH#717)
        text = (
            _x_post_text(raw_content) if row["source_type"] == "x" else _extract_text(raw_content)
        )

    feed_text = text
    if _needs_page(row, feed_text):
        if is_slow_host(row["canonical_url"]):
            # 1 分に 1 回しか受けない host(Reddit。GH#424)のページは記事ごとに取りに行かない
            # (段の時間を使い切る)。フィードの中身だけで、足りなければ短いまま分析に回す
            error = _SLOW_HOST_SKIPPED
        elif is_x_url(row["canonical_url"]):
            # X のページ(X の API の投稿と、RSS の記事が指す x.com の投稿)は取りに行かない(GH#717)
            error = _X_POST_SKIPPED
        else:
            page_text, error = _fetch_page(http, row["canonical_url"])
            # HTTP 側が失敗しても raw_content 由来の本文があればそちらを使う
            if error is None:
                text, error = _choose_body(feed_text, page_text)

    # ページを読めずに抜粋で済ませた記事は、抜粋が長くても ok にしない(GH#733)。長さはフィードの
    # 文とページの文を別々に見る。短い文を 2 つ並べて 200 字を超えても、本文が足りたとはしない
    if not text:
        status = "failed"
    elif error is None and (_is_sufficient(feed_text) or _is_sufficient(page_text)):
        status = "ok"
    else:
        status = "partial"
    # partial でも HTTP 失敗の経緯は記録する(「短い記事」と「取得失敗して raw_content に
    # 劣化」を DB 上で区別できるようにする)
    inserted = _insert_document(conn, config, row, text=text, status=status, error=error)
    return (status, error) if inserted else None


def _needs_page(row: sqlite3.Row, text: str | None) -> bool:
    """記事のページも見るか。text はフィードや API に同梱の文。"""
    if not _is_sufficient(text):
        return True
    # 200 字以上あっても、RSS の文は抜粋かもしれない(GH#733)。取りに行かない決まりの host では、
    # 今どおり同梱の文で足りたものとする
    return (
        row["source_type"] == "rss"
        and len(text) < FULL_TEXT_CHARS
        and _may_fetch(row["canonical_url"])
    )


def _fetch_page(http: HttpClient, url: str) -> tuple[str | None, str | None]:
    """記事のページの (本文, 読めなかった理由)。例外を送出しない。

    転送先が取りに行かない決まりの host なら、送らずに FatalError になる。想定外の例外(壊れた
    圧縮の応答・日本語の domain など)も理由にして返す。ページ側の失敗で、手元のフィードの文まで
    失わないため(GH#733)。
    """
    try:
        return _fetch_and_extract(http, url, allow_url=_may_fetch)
    except Exception as e:
        return None, f"{type(e).__name__}: {e}"


def _choose_body(feed_text: str | None, page_text: str | None) -> tuple[str | None, str | None]:
    """フィードの文と、取れたページの文から、(使う本文, 読めなかった理由)を決める。

    ページの文が 200 字以上あるか、フィードの文を含んでいれば、記事を読めたとみて長い方を使う。
    どちらでもない短いページは、短い記事のことも、案内文(ログイン・JavaScript など)のことも
    ある。長さでは見分けられないので、フィードの文より長ければ両方を残す(GH#733)。長くなければ
    フィードの文だけを使い、理由を残す(GH#729)。
    """
    if page_text is None:
        return feed_text, _EMPTY_PAGE
    if feed_text is None:
        return page_text, None
    longer = len(page_text) > len(feed_text)
    if _is_sufficient(page_text) or _squash(feed_text) in _squash(page_text):
        return (page_text if longer else feed_text), None
    if longer:
        return f"{feed_text}\n\n{page_text}", None
    return feed_text, _NOT_LONGER_PAGE


def _squash(text: str) -> str:
    """空白と改行の違いを無くした文(同じ文かを比べるため)。"""
    return "".join(text.split())


def _x_post_text(raw_content: str) -> str | None:
    """X の API の投稿の本文(GH#717)。HTML として読まず、そのまま使う。

    HTML として読むと、`<repo>` のような文字列が消え、改行もつぶれる。text が置き換える
    `&amp;` `&lt;` `&gt;` は、収集のときに tweet_full_text が戻してある。
    """
    return raw_content.strip() or None


def _may_fetch(url: str) -> bool:
    """本文抽出が取りに行ってよい URL か。最初の URL と、転送先のどのホップにも当てる。"""
    return not is_x_url(url) and not is_slow_host(url)


def _insert_document(
    conn: sqlite3.Connection,
    config: Config,
    row: sqlite3.Row,
    *,
    text: str | None,
    status: str,
    error: str | None,
) -> bool:
    ttl_days = (
        config.retention.x_cache_ttl_days
        if row["source_type"] == "x"
        else config.retention.cache_ttl_days
    )
    cursor = conn.execute(
        """
        INSERT INTO documents (item_id, extracted_text, extraction_status, extraction_error,
                               expires_at)
        VALUES (?, ?, ?, ?, strftime('%Y-%m-%dT%H:%M:%SZ', 'now', ?))
        ON CONFLICT(item_id) DO NOTHING
        """,
        (row["id"], text, status, error, f"+{ttl_days} days"),
    )
    return cursor.rowcount == 1


def _raw_content(row: sqlite3.Row) -> str | None:
    if not row["raw_payload"]:
        return None
    return json.loads(row["raw_payload"]).get("raw_content")


def _extract_text(html: str) -> str | None:
    # 本文抽出(boilerplate 除去)を先に試み、短い断片や平文で None になったら
    # タグ除去の全文テキスト化(html2txt)、素の平文はそのまま本文扱いにする
    # (X の full_text・短い RSS summary を黙って落とさない)
    extracted = trafilatura.extract(html, include_comments=False)
    if extracted and extracted.strip():
        return extracted.strip()
    # html2txt は断片(<p>…</p> のみ等)だと空を返すため、完全な文書に包んで渡す
    stripped = trafilatura.html2txt(f"<html><body>{html}</body></html>")
    if stripped and stripped.strip():
        return stripped.strip()
    if "<" not in html:
        return html.strip() or None
    return None


def _is_sufficient(text: str | None) -> bool:
    return text is not None and len(text) >= MIN_OK_CHARS


def fetch_article_text(
    http: HttpClient, url: str, *, allow_url: Callable[[str], bool] | None = None
) -> str | None:
    """記事の URL から本文を取り出す。取れなければ None(失敗の理由は返さない)。

    出来事の調査が、検索で見つけた報道の本文を取るのに使う(GH#415)。取り方(SSRF の守り・
    リトライ・受信量の上限・文字コードの判定・本文の抽出)は記事の抽出と同じ。allow_url は、
    最初の URL と転送先のどのホップも確かめる条件(HttpClient.get。今すぐの深掘りの取り直し。
    GH#446)。PDF などの読めない応答も、取れなかったものとして None にする(GH#729)。
    """
    text, _error = _fetch_and_extract(http, url, allow_url=allow_url)
    return text


def _fetch_and_extract(
    http: HttpClient, url: str, *, allow_url: Callable[[str], bool] | None = None
) -> tuple[str | None, str | None]:
    """(抽出テキスト, エラー文字列)。失敗は握りつぶさず文字列で返して呼び出し側が記録する。"""
    try:
        fetched = http.get(url) if allow_url is None else http.get(url, allow_url=allow_url)
    except (RetryableError, FatalError) as e:
        return None, f"{type(e).__name__}: {e}"
    response = fetched.response
    if response.status_code != 200:
        return None, f"HTTP {response.status_code}"
    kind = _binary_kind(response)
    if kind is not None:
        return None, _UNREADABLE.format(kind=kind)
    text = _extract_text(_decode_html(response))
    if text is not None and text.count("\ufffd") >= len(text) * _GARBLED_SHARE:
        return None, _UNREADABLE.format(kind="文字化け")
    return text, None


def _binary_kind(response: httpx.Response) -> str | None:
    """本文として読めない応答の種類の名前(PDF・画像など)。HTML や平文とみてよければ None。"""
    head = response.content[:1024].lstrip()  # PDF は、署名の前に改行の入ったものがある
    for signature, kind in _BINARY_SIGNATURES:
        if head.startswith(signature):
            return kind
    # mp4 の仲間は、4 バイトの大きさの後ろに ftyp が来る。大きさ(数十バイト)の上位は 0 なので、
    # それも見る(ftyp の位置だけでは、<h1>ftype … で始まる HTML も当たる)
    if head.startswith(b"\0\0") and head[4:8] == b"ftyp":
        return "mp4 など"
    content_type = response.headers.get("content-type", "").split(";")[0].strip().lower()
    for prefix, kind in _BINARY_TYPE_PREFIXES:
        if content_type.startswith(prefix):
            return kind
    return _BINARY_TYPES.get(content_type)


def _decode_html(response: httpx.Response) -> str:
    """本文のバイト列を、HTTP の charset と HTML 内の宣言を考慮して復号する(GH#187)。

    response.text はヘッダに charset が無いと UTF-8 で復号するため、meta だけで Shift_JIS 等を
    宣言したページが U+FFFD だらけになり、それでも長さで ok と判定されていた。
    順序: HTTP の charset → (ヘッダに無ければ)非 ASCII を含む正しい UTF-8 ならそのまま(従来と
    同じ結果。ほかの文字コードの本文が偶然 UTF-8 として正しくなることはまず無く、宣言の誤りより
    確か)→ HTML 内の meta の宣言(全バイトが ASCII の ISO-2022-JP もここで読む)→ 従来どおり
    UTF-8(読めないバイトは置換)
    """
    content = response.content
    codec = _codec(response.charset_encoding)
    if codec is None:
        if not content.isascii():
            try:
                return content.decode("utf-8")
            except UnicodeDecodeError:
                pass
        codec = _meta_codec(content[:_META_SCAN_BYTES])
    decoded = _decode(content, codec) if codec is not None else None
    return decoded if decoded is not None else content.decode("utf-8", errors="replace")


def _meta_codec(head: bytes) -> str | None:
    """HTML の先頭にある、使える最初の文字コード宣言の codec 名。無ければ None。"""
    for token in _PRESCAN_RE.finditer(head):
        end_tag, name, attr_text = token.groups()
        if name is None or end_tag or name.lower() != b"meta":
            continue
        attrs: dict[bytes, bytes] = {}
        for attr in _ATTR_RE.finditer(attr_text):
            value = attr.group(2) or attr.group(3) or attr.group(4) or b""
            attrs.setdefault(attr.group(1).lower(), value)  # 同じ名前は最初を使う(WHATWG と同じ)
        label = attrs.get(b"charset")
        if not label and attrs.get(b"http-equiv", b"").strip().lower() == b"content-type":
            match = _CONTENT_CHARSET_RE.search(attrs.get(b"content", b""))
            label = match.group(1) if match else None
        codec = _codec(label.decode("latin-1")) if label else None
        if codec is not None and _decode(_ASCII_PROBE, codec) == _ASCII_PROBE.decode("ascii"):
            return codec
    return None


def _codec(label: str | None) -> str | None:
    """文字コードのラベルを復号に使う codec 名にする。ラベルが無い・未知なら None。"""
    if not label:
        return None
    label = label.strip().lower()
    try:
        name = codecs.lookup(_LEGACY_LABELS.get(label, label)).name
    except (LookupError, ValueError):  # ValueError: NUL を含むラベル
        return None
    return _CODEC_OVERRIDES.get(name, name)


def _decode(content: bytes, codec: str) -> str | None:
    """読めないバイトは置換して復号する。この使い方ができない codec(rot13・idna 等)なら None。"""
    try:
        return content.decode(codec, errors="replace")
    except (LookupError, UnicodeError):
        return None
