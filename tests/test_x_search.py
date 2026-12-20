import logging
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from app.config import X_SEARCH_QUERY_SUFFIX
from app.connectors.base import FatalError, RetryableError
from app.connectors.x import XApiSession, XCredentials
from app.connectors.x_search import (
    XPost,
    XPostsError,
    XPostsResult,
    XSearchConnector,
    _snowflake_time,
    _split_budget,
    search_posts,
)
from app.models import Source

CREDS = XCredentials(api_key="ck", api_secret="cs", access_token="at", access_token_secret="ats")
# 小さい id("900" 等)の snowflake 時刻 = 基準時刻
SNOWFLAKE_EPOCH = datetime(2010, 11, 4, 1, 42, 54, 657000, tzinfo=UTC)
# connector_from の既定の時計。基準時刻の 1 時間後に置き、小さい id の since_id を「新しい」
# 扱いにしつつ、その start_time(基準時刻の秒)を end_time(この 30 秒前)より前に保つ(GH#343。
# 基準時刻そのものに置くと start_time が end_time より後の、API が 400 を返す要求になる)。
# 7 日窓の判定は実時刻の id を使うテストで別に検証する
DEFAULT_NOW = SNOWFLAKE_EPOCH + timedelta(hours=1)
NOW = datetime(2026, 10, 17, 13, 49, tzinfo=UTC)
X_TIME_FORMAT = "%Y-%m-%dT%H:%M:%SZ"


def snowflake_at(when: datetime) -> str:
    """その時刻に生成された tweet id(下位 22 ビットは 0)。"""
    return str((int(when.timestamp() * 1000) - 1288834974657) << 22)


def make_source(**overrides) -> Source:
    values = dict(
        id=2,
        type="x",
        name="x:search",
        config='{"mode": "search"}',
        cursor=None,
        enabled=1,
        last_success_at=None,
        last_error_at=None,
        last_error=None,
        consecutive_failures=0,
        created_at="2026-07-11T00:00:00Z",
    )
    values.update(overrides)
    return Source(**values)


def tweet(tid: str, text: str = "t", *, author="a1", created="2026-07-11T06:00:00.000Z") -> dict:
    return {"id": tid, "text": text, "author_id": author, "created_at": created}


def page(tweets: list[dict], *, next_token=None, users=None) -> dict:
    body: dict = {"data": tweets}
    if next_token:
        body["meta"] = {"next_token": next_token}
    if users:
        body["includes"] = {"users": [{"id": uid, "username": name} for uid, name in users.items()]}
    return body


def mixes_id_and_time(query: dict[str, list[str]]) -> bool:
    """search/recent は since_id・until_id を start_time・end_time と同じ要求に入れると 400 を返す
    (実 API の応答で確認。GH#319)。テストの模型も同じ制約を持ち、併用の退行を捉える。"""
    return bool({"since_id", "until_id"} & query.keys()) and bool(
        {"start_time", "end_time"} & query.keys()
    )


def invalid_time_window(query: dict[str, list[str]], requested: datetime) -> bool:
    """search/recent の時刻の範囲の制約。違反した要求に API は 400 を返す(GH#343)。

    - end_time は要求の時刻より 10 秒以上前(無ければ API は要求の 30 秒前を上限にする)
    - start_time は直近 7 日の中
    - start_time は end_time より前(同じ時刻も受け付けない)

    テストの模型も同じ制約を持ち、時刻の範囲が逆転した要求で成功系のテストが通らないようにする。
    """
    if "end_time" in query:
        end = datetime.strptime(query["end_time"][0], X_TIME_FORMAT).replace(tzinfo=UTC)
        if end > requested - timedelta(seconds=10):
            return True
    else:
        end = requested - timedelta(seconds=30)
    if "start_time" not in query:
        return False
    start = datetime.strptime(query["start_time"][0], X_TIME_FORMAT).replace(tzinfo=UTC)
    return start < requested - timedelta(days=7) or start >= end


def connector_from(
    pages: dict[str, list[tuple]],
    *,
    slots,
    daily_read_cap=35,
    unit_price=0.004,
    seen=None,
    now=DEFAULT_NOW,
    reads_used_today=0,
) -> XSearchConnector:
    """pages[slot] = [(status, body, headers), ...](ページ順)。リクエストの next_token で
    ページ index を引く(リトライで同 token を再送しても同じ応答 = リトライ安全)。
    200 応答は max_results で data を切り詰めて実 API の挙動を模す。expansions を要求しない
    応答に includes は付けない(実 API と同じ。GH#386)。status に例外を置くと、
    そのページの要求で送出する(通信の失敗。GH#182)。id と時刻の併用は 400(GH#319)。
    時刻の範囲の違反(逆転・同値・7 日窓の外・end_time が新しすぎる)も 400(GH#343)。
    要求の時刻は now(この模型では時計は進まない)。"""
    token_index: dict[str, int] = {}
    for series in pages.values():
        for i, (_s, body, _h) in enumerate(series):
            tok = body.get("meta", {}).get("next_token")
            if tok:
                token_index[tok] = i + 1

    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request)
        query = parse_qs(urlsplit(str(request.url)).query)
        raw_query = query["query"][0]
        # 演算子の自動付加: スロットを括弧で囲んでから除外句を付ける(GH#230)
        assert raw_query.startswith("(") and raw_query.endswith(f") {X_SEARCH_QUERY_SUFFIX}")
        slot = raw_query.removeprefix("(").removesuffix(f") {X_SEARCH_QUERY_SUFFIX}")
        if mixes_id_and_time(query) or invalid_time_window(query, now):
            return httpx.Response(400, json={})
        token = query.get("next_token", [None])[0]
        status, body, headers = pages[slot][0 if token is None else token_index[token]]
        if isinstance(status, Exception):
            raise status
        if status == 200:
            limit = int(query["max_results"][0])
            body = {**body, "data": body.get("data", [])[:limit]}
            if "expansions" not in query:
                body = {k: v for k, v in body.items() if k != "includes"}
        return httpx.Response(status, json=body, headers=headers)

    return XSearchConnector(
        client=httpx.Client(transport=httpx.MockTransport(handler)),
        credentials=CREDS,
        slots=tuple(slots),
        daily_read_cap=daily_read_cap,
        unit_price_usd=unit_price,
        reads_used_today=reads_used_today,
        sleep=lambda _s: None,
        now=lambda: now,
    )


def test_three_slots_fetch_parse_and_cost() -> None:
    seen: list[httpx.Request] = []
    pages = {
        "ai agents": [(200, page([tweet("300", "こんにちは")], users={"a1": "alice"}), {})],
        "llm": [(200, page([tweet("299", author="a2")], users={"a2": "bob"}), {})],
        "mcp": [(200, page([]), {})],
    }
    result = connector_from(pages, slots=("ai agents", "llm", "mcp"), seen=seen).fetch(
        make_source(), {}
    )
    assert result.stats.items_fetched == 2
    assert result.stats.api_reads == 2
    assert result.stats.estimated_cost_usd == pytest.approx(2 * 0.004)
    first, second = result.items
    assert first.external_id == "300"
    assert first.url == "https://x.com/i/web/status/300"
    assert first.author is None  # username は includes にしか無い。要求しない(GH#386)
    assert first.raw_content == "こんにちは"
    assert first.title is None
    assert first.published_at.isoformat() == "2026-07-11T06:00:00+00:00"
    assert first.meta == {"query": "ai agents"}
    assert second.author is None
    assert second.meta == {"query": "llm"}
    assert result.next_cursor == {"since_id": "300"}  # 全スロット横断の最大 tweet id
    # 予算はスロット数で均等割・端数は先頭から(35 → 12/12/11)
    limits = [parse_qs(urlsplit(str(r.url)).query)["max_results"][0] for r in seen]
    assert limits == ["12", "12", "11"]
    # expansions は送らない(GH#386。includes の物が課金対象になるため)。author_id は
    # tweet.fields のまま(ポストの一部で追加の課金はない)
    for request in seen:
        query = parse_qs(urlsplit(str(request.url)).query)
        assert "expansions" not in query
        assert "user.fields" not in query
        assert "author_id" in query["tweet.fields"][0].split(",")


def test_or_slot_is_grouped_so_exclusions_cover_every_branch() -> None:
    # X の検索は AND を OR より先に結び付ける。括弧なしの `ai OR llm -is:retweet -is:reply` では
    # 除外が llm の枝にしか掛からないため、スロット全体を括弧で囲んで送る(GH#230)
    seen: list[httpx.Request] = []
    pages = {"ai OR llm": [(200, page([tweet("300")]), {})]}
    result = connector_from(pages, slots=("ai OR llm",), seen=seen).fetch(make_source(), {})
    assert [parse_qs(urlsplit(str(r.url)).query)["query"] for r in seen] == [
        ["(ai OR llm) -is:retweet -is:reply"]
    ]
    assert result.items[0].meta == {"query": "ai OR llm"}  # meta は括弧を付けないスロットのまま


def test_since_id_sent_as_start_time_and_kept_when_no_results() -> None:
    # GH#319: since_id は end_time(GH#184 の共通の上限)と同じ要求に入れると 400。watermark の
    # snowflake の時刻を秒に切り捨てた start_time(含む)にして、end_time と一緒に送る
    seen: list[httpx.Request] = []
    since_id = snowflake_at(datetime(2026, 10, 17, 12, 49, 0, 789000, tzinfo=UTC))
    pages = {"ai": [(200, page([]), {})]}
    result = connector_from(pages, slots=("ai",), seen=seen, now=NOW).fetch(
        make_source(), {"since_id": since_id}
    )
    assert result.items == []
    assert result.stats.api_reads == 0
    assert result.next_cursor == {"since_id": since_id}  # 取得ゼロなら据え置き
    query = parse_qs(urlsplit(str(seen[0].url)).query)
    assert "since_id" not in query
    assert query["start_time"] == ["2026-10-17T12:49:00Z"]  # 秒に切り捨て
    assert query["end_time"] == ["2026-10-17T13:48:30Z"]


def test_stale_since_id_is_dropped_and_cursor_advances(caplog) -> None:
    # 停止明け(GH#121): 50 日前の since_id を送ると search/recent が毎日 400 を返し、
    # watermark が永久に進まない。外して取得し、取れた最大 id へ進める
    seen: list[httpx.Request] = []
    stale = snowflake_at(NOW - timedelta(days=50))
    fresh = snowflake_at(NOW - timedelta(hours=1))
    pages = {"ai": [(200, page([tweet(fresh)]), {})]}
    with caplog.at_level(logging.WARNING, logger="intel"):
        result = connector_from(pages, slots=("ai",), seen=seen, now=NOW).fetch(
            make_source(), {"since_id": stale}
        )
    query = parse_qs(urlsplit(str(seen[0].url)).query)
    assert "since_id" not in query and "start_time" not in query  # 下限なしで取る
    assert result.next_cursor == {"since_id": fresh}
    assert any("7 日窓" in r.getMessage() for r in caplog.records)


def test_snowflake_time_matches_x_api_cutoff() -> None:
    # 実 API の 400 応答「created after 2026-10-10T13:49Z ... larger than 2108917857743011840」
    assert _snowflake_time("2108917857743011840").replace(second=0, microsecond=0) == datetime(
        2026, 10, 10, 13, 49, tzinfo=UTC
    )


@pytest.mark.parametrize(
    "pages",
    [
        pytest.param(
            {"a": [(200, page([tweet(snowflake_at(NOW))]), {})], "b": [(503, {}, {})]},
            id="partial-failure",
        ),
        pytest.param(
            {
                "a": [
                    (
                        200,
                        page([tweet(snowflake_at(NOW))], next_token="tok1"),
                        {"x-rate-limit-remaining": "0"},
                    )
                ],
                "b": [(200, page([]), {})],
            },
            id="rate-limit",
        ),
        pytest.param({"a": [(200, page([]), {})], "b": [(200, page([]), {})]}, id="no-results"),
    ],
)
def test_stale_since_id_is_kept_in_cursor_when_not_advanced(pages) -> None:
    # 外すのは送信だけ。打ち切り・0 件では保存値を据え置く(設計 02 §2。次回も同じ判定で外れる)
    stale = snowflake_at(NOW - timedelta(days=50))
    seen: list[httpx.Request] = []
    result = connector_from(pages, slots=("a", "b"), seen=seen, now=NOW).fetch(
        make_source(), {"since_id": stale}
    )
    queries = [parse_qs(urlsplit(str(r.url)).query) for r in seen]
    assert all("since_id" not in q and "start_time" not in q for q in queries)
    assert result.next_cursor == {"since_id": stale}


@pytest.mark.parametrize(
    ("age", "sent"),
    [
        # 仕様値(6 日)を実装の定数とは独立に書く(定数の書き換えを検出するため)
        (timedelta(days=6) - timedelta(minutes=1), True),  # 窓の端より手前 = そのまま使う
        (timedelta(days=6), True),  # ちょうど 6 日 = まだ使う(「より古い」で外す)
        (timedelta(days=6) + timedelta(minutes=1), False),  # 窓の端より古い = 外す
    ],
)
def test_since_id_age_boundary(age: timedelta, sent: bool) -> None:
    seen: list[httpx.Request] = []
    since_id = snowflake_at(NOW - age)
    pages = {"ai": [(200, page([]), {})]}
    connector_from(pages, slots=("ai",), seen=seen, now=NOW).fetch(
        make_source(), {"since_id": since_id}
    )
    query = parse_qs(urlsplit(str(seen[0].url)).query)
    assert "since_id" not in query  # 送るときも start_time に直す(GH#319)
    expected = [(NOW - age).strftime("%Y-%m-%dT%H:%M:%SZ")] if sent else None
    assert query.get("start_time") == expected


def test_no_cursor_and_no_results_returns_empty_cursor() -> None:
    pages = {"ai": [(200, page([]), {})]}
    assert connector_from(pages, slots=("ai",)).fetch(make_source(), {}).next_cursor == {}


def test_pagination_stops_below_min_page() -> None:
    # cap 105・1スロット: 100 件取得後、残枠 5 < 10(max_results 下限)→ 2ページ目は取らない
    seen: list[httpx.Request] = []
    p1 = page([tweet(str(500 - i)) for i in range(100)], next_token="tok1")
    p2 = page([tweet(str(400 - i)) for i in range(100)], next_token="tok2")
    result = connector_from(
        {"ai": [(200, p1, {}), (200, p2, {})]}, slots=("ai",), daily_read_cap=105, seen=seen
    ).fetch(make_source(), {})
    assert result.stats.api_reads == 100  # cap はハード上限(超過方向に丸めない)
    assert len(seen) == 1
    assert result.next_cursor == {"since_id": "500"}


def test_pagination_second_page_uses_next_token_and_remainder() -> None:
    # cap 110: 100 件 + max_results=10 の2ページ目
    seen: list[httpx.Request] = []
    p1 = page([tweet(str(500 - i)) for i in range(100)], next_token="tok1")
    p2 = page([tweet(str(400 - i)) for i in range(10)])
    result = connector_from(
        {"ai": [(200, p1, {}), (200, p2, {})]}, slots=("ai",), daily_read_cap=110, seen=seen
    ).fetch(make_source(), {})
    assert result.stats.api_reads == 110
    q2 = parse_qs(urlsplit(str(seen[1].url)).query)
    assert q2["max_results"] == ["10"]
    assert q2["next_token"] == ["tok1"]  # search/recent は pagination_token でなく next_token


def test_rate_limit_zero_stops_remaining_slots_and_keeps_cursor() -> None:
    seen: list[httpx.Request] = []
    pages = {
        "a": [(200, page([tweet("500")], next_token="tok1"), {"x-rate-limit-remaining": "0"})],
        "b": [(200, page([tweet("600")]), {})],
    }
    result = connector_from(pages, slots=("a", "b"), seen=seen).fetch(
        make_source(), {"since_id": "100"}
    )
    assert result.stats.api_reads == 1  # 残 0 → スロット b は当日分を諦める
    assert len(seen) == 1
    # 未実行スロット(b)の当日ぶんを watermark の背後に隠さない → カーソル据え置き
    assert result.next_cursor == {"since_id": "100"}
    assert result.partial_error is None  # 応答は正常。ソースの失敗にはしない(GH#183)
    assert result.skipped_slots  # 要求しなかった b の失敗の続きを消させない(GH#331)


def test_rate_limit_zero_on_last_slot_is_not_skipped() -> None:
    # GH#331: 最後のスロットで rate limit 残 0 になった実行は、全スロットを要求して成功している。
    # 要求しなかったスロットは無いので、collect が失敗の状態を解除してよい
    pages = {
        "a": [(200, page([tweet("500")]), {})],
        "b": [(200, page([tweet("600")], next_token="tok1"), {"x-rate-limit-remaining": "0"})],
    }
    result = connector_from(pages, slots=("a", "b")).fetch(make_source(), {"since_id": "100"})
    assert result.stats.api_reads == 2
    assert result.partial_error is None
    assert not result.skipped_slots


def test_partial_error_is_not_skipped_slots() -> None:
    # 部分取得のあとの失敗は失敗として数える(GH#183)。要求しなかったスロットの印は立てない
    pages = {
        "a": [(200, page([tweet("500")]), {})],
        "b": [(400, {}, {})],
        "c": [(200, page([tweet("900")]), {})],
    }
    result = connector_from(pages, slots=("a", "b", "c")).fetch(make_source(), {})
    assert result.partial_error is not None
    assert not result.skipped_slots


def test_first_page_429_with_zero_total_raises() -> None:
    # 全スロット累計 0 件での失敗を「0件成功」で隠さない(ホームTL と同方針)
    pages = {"a": [(429, {}, {})], "b": [(200, page([tweet("1")]), {})]}
    with pytest.raises(RetryableError, match="429"):
        connector_from(pages, slots=("a", "b")).fetch(make_source(), {})


def test_failure_after_prior_slot_returns_partial_without_advancing_cursor() -> None:
    seen: list[httpx.Request] = []
    pages = {
        "a": [(200, page([tweet("500")]), {})],
        "b": [(503, {}, {})],
        "c": [(200, page([tweet("600")]), {})],
    }
    result = connector_from(pages, slots=("a", "b", "c"), seen=seen).fetch(make_source(), {})
    assert [i.external_id for i in result.items] == ["500"]  # 部分取得。c は取らない
    # カーソルを 500 に進めると b/c の当日ぶんが恒久欠落する → 据え置き(翌日再取得)
    assert result.next_cursor == {}
    sent = [parse_qs(urlsplit(str(r.url)).query)["query"][0] for r in seen]
    assert sent.count(f"(b) {X_SEARCH_QUERY_SUFFIX}") == 3  # 5xx は初回+2回リトライ


@pytest.mark.parametrize(
    ("status", "error_type"),
    [(400, FatalError), (402, FatalError), (429, RetryableError), (503, RetryableError)],
)
def test_later_slot_failure_carries_error_with_partial_items(status, error_type) -> None:
    # GH#183: 先のスロットが取れていても、後ろのスロットの失敗(壊れたクエリの 400・クレジット
    # 切れの 402 など)を正常扱いで隠さない。取得ぶんは返し、理由を載せてソースの失敗にさせる
    pages = {
        "a": [(200, page([tweet("500")]), {})],
        "b": [(status, {}, {})],
        "c": [(200, page([tweet("600")]), {})],
    }
    result = connector_from(pages, slots=("a", "b", "c")).fetch(make_source(), {"since_id": "100"})
    assert [i.external_id for i in result.items] == ["500"]
    assert isinstance(result.partial_error, error_type)
    assert str(status) in str(result.partial_error)
    assert result.next_cursor == {"since_id": "100"}  # watermark は据え置き(既存の契約)


def test_transport_error_after_prior_slot_returns_partial_with_cost() -> None:
    # GH#182: 後ろのスロットで通信のリトライが尽きても、先のスロットの取得ぶんと読み取りの
    # 件数・費用を返す(例外で捨てると費用が台帳に残らない)。HTTP の失敗と同じく理由を載せ、
    # 残りのスロットは取らず、watermark は据え置く
    seen: list[httpx.Request] = []
    pages = {
        "a": [(200, page([tweet("500")]), {})],
        "b": [(httpx.ConnectError("boom"), {}, {})],
        "c": [(200, page([tweet("600")]), {})],
    }
    result = connector_from(pages, slots=("a", "b", "c"), seen=seen).fetch(
        make_source(), {"since_id": "100"}
    )
    assert [i.external_id for i in result.items] == ["500"]
    assert result.stats.api_reads == 1
    assert result.stats.estimated_cost_usd == pytest.approx(0.004)
    assert isinstance(result.partial_error, RetryableError)
    assert "接続失敗" in str(result.partial_error)
    assert result.next_cursor == {"since_id": "100"}
    sent = [parse_qs(urlsplit(str(r.url)).query)["query"][0] for r in seen]
    assert sent.count(f"(b) {X_SEARCH_QUERY_SUFFIX}") == 3  # 初回 + 2 回リトライしてから諦める
    assert f"(c) {X_SEARCH_QUERY_SUFFIX}" not in sent


def test_transport_error_on_later_page_of_first_slot_returns_partial() -> None:
    # 同じスロットの 2 ページ目で尽きた場合も、そのスロットの 1 ページ目は部分取得として返す(GH#182)
    pages = {
        "a": [
            (200, page([tweet(str(500 - i)) for i in range(10)], next_token="tok1"), {}),
            (httpx.ConnectError("boom"), {}, {}),
        ],
    }
    result = connector_from(pages, slots=("a",), daily_read_cap=35).fetch(
        make_source(), {"since_id": "100"}
    )
    assert result.stats.api_reads == 10
    assert isinstance(result.partial_error, RetryableError)
    assert result.next_cursor == {"since_id": "100"}


def test_transport_error_with_zero_total_raises() -> None:
    # 累計 0 件での通信の失敗は、HTTP の失敗と同じく「0件成功」で隠さず例外
    pages = {"a": [(httpx.ConnectError("boom"), {}, {})], "b": [(200, page([tweet("1")]), {})]}
    with pytest.raises(RetryableError, match="接続失敗"):
        connector_from(pages, slots=("a", "b")).fetch(make_source(), {})


@pytest.mark.parametrize("content", [b"not json", b"[]"])
@pytest.mark.parametrize("failure_at", ["later_slot", "later_page", "later_slot_page"])
def test_unreadable_page_returns_all_prior_reads_without_retry(
    content: bytes, failure_at: str
) -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        slot = request.url.params["query"].split(")", 1)[0][1:]
        if slot == "c":
            pytest.fail("失敗後のスロットを要求した")
        if failure_at == "later_slot" and slot == "b":
            return httpx.Response(200, content=content)
        if failure_at in ("later_page", "later_slot_page") and "next_token" in request.url.params:
            return httpx.Response(200, content=content)
        tweets = (
            [tweet(str(500 - i)) for i in range(10)]
            if failure_at == "later_page" or (failure_at == "later_slot_page" and slot == "b")
            else [tweet("600" if failure_at == "later_slot_page" else "500")]
        )
        next_token = "tok1" if len(tweets) == 10 else None
        return httpx.Response(200, json=page(tweets, next_token=next_token))

    conn = XSearchConnector(
        client=httpx.Client(transport=httpx.MockTransport(handler)),
        credentials=CREDS,
        slots=("a", "b", "c"),
        daily_read_cap=60,
        unit_price_usd=0.004,
        sleep=lambda _s: None,
        now=lambda: DEFAULT_NOW,
    )
    result = conn.fetch(make_source(), {"since_id": "100"})
    expected_reads = {"later_slot": 1, "later_page": 10, "later_slot_page": 11}[failure_at]
    assert len(result.items) == expected_reads
    assert result.stats.api_reads == expected_reads
    assert result.stats.estimated_cost_usd == pytest.approx(expected_reads * 0.004)
    assert isinstance(result.partial_error, RetryableError)
    assert "解析" in str(result.partial_error)
    assert "search/recent" in str(result.partial_error)
    assert isinstance(result.partial_error.__cause__, ValueError)
    assert result.next_cursor == {"since_id": "100"}
    assert len(seen) == (3 if failure_at == "later_slot_page" else 2)


@pytest.mark.parametrize("content", [b"not json", b"[]"])
def test_unreadable_first_search_page_raises_retryable(content: bytes) -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, content=content)

    conn = XSearchConnector(
        client=httpx.Client(transport=httpx.MockTransport(handler)),
        credentials=CREDS,
        slots=("a", "b"),
        daily_read_cap=35,
        unit_price_usd=0.004,
        sleep=lambda _s: None,
        now=lambda: DEFAULT_NOW,
    )
    with pytest.raises(RetryableError, match="解析") as raised:
        conn.fetch(make_source(), {})
    assert isinstance(raised.value.__cause__, ValueError)
    assert len(seen) == 1


def test_budget_cut_is_normal_and_advances_cursor() -> None:
    # 予算に届いた打ち切りは正常な終わり(古い側を捨てるだけ。設計 02 §2)。失敗にせず進める
    pages = {
        "a": [(200, page([tweet(str(500 - i)) for i in range(10)], next_token="tok1"), {})],
        "b": [(200, page([tweet(str(700 - i)) for i in range(10)], next_token="tok2"), {})],
    }
    result = connector_from(pages, slots=("a", "b"), daily_read_cap=20).fetch(
        make_source(), {"since_id": "100"}
    )
    assert result.stats.api_reads == 20  # 10/10 で両スロットとも予算に届いた
    assert result.partial_error is None
    assert result.next_cursor == {"since_id": "700"}
    assert not result.skipped_slots  # 全スロットを要求して成功した(GH#331)


def test_reads_used_today_splits_only_remaining_budget() -> None:
    # GH#178: cap は暦日の上限。同じ日の実行が読んだぶんを引いた残りをスロットで均等割する
    seen: list[httpx.Request] = []
    pages = {
        slot: [(200, page([tweet(str(base - i)) for i in range(100)]), {})]
        for slot, base in (("a", 500), ("b", 700), ("c", 900))
    }
    result = connector_from(
        pages, slots=("a", "b", "c"), daily_read_cap=35, reads_used_today=5, seen=seen
    ).fetch(make_source(), {})
    assert result.stats.api_reads == 30  # 残り 30 → 10/10/10
    assert [parse_qs(urlsplit(str(r.url)).query)["max_results"] for r in seen] == [["10"]] * 3
    assert not result.budget_exhausted
    # 残り 25 → 9/8/8 はどれも下限 10 未満。読まずに据え置く(cap はハード上限)。読まなかった
    # 印を立て、collect にソースの成否の状態を変えさせない
    seen.clear()
    result = connector_from(
        pages, slots=("a", "b", "c"), daily_read_cap=35, reads_used_today=10, seen=seen
    ).fetch(make_source(), {"since_id": "100"})
    assert result.stats.api_reads == 0
    assert seen == []
    assert result.next_cursor == {"since_id": "100"}
    assert result.budget_exhausted


def test_slot_left_below_min_page_by_remaining_budget_keeps_cursor() -> None:
    # GH#178: 残り 29 → 10/10/9。最後のスロットは下限 10 に届かず要求しない。先の 2 スロットが
    # 取れても完走ではないので watermark は据え置く(進めると、要求しなかったスロットのその日
    # ぶんが watermark の背後に隠れて恒久欠落する)
    seen: list[httpx.Request] = []
    pages = {
        "a": [(200, page([tweet(str(500 - i)) for i in range(10)]), {})],
        "b": [(200, page([tweet(str(700 - i)) for i in range(10)]), {})],
        "c": [(200, page([tweet(str(900 - i)) for i in range(10)]), {})],
    }
    result = connector_from(
        pages, slots=("a", "b", "c"), daily_read_cap=35, reads_used_today=6, seen=seen
    ).fetch(make_source(), {"since_id": "100"})
    assert result.stats.api_reads == 20
    queries = [parse_qs(urlsplit(str(r.url)).query)["query"][0] for r in seen]
    assert queries == [f"(a) {X_SEARCH_QUERY_SUFFIX}", f"(b) {X_SEARCH_QUERY_SUFFIX}"]
    assert result.partial_error is None  # 予算による打ち切りは失敗にしない
    assert result.next_cursor == {"since_id": "100"}
    assert not result.budget_exhausted  # 要求したスロットがある(成否はその応答で決まる)
    # GH#331: 要求しなかったスロットの成否は確かめていない。collect に失敗の状態を解除させない
    assert result.skipped_slots


def test_all_requests_share_end_time_before_run_start() -> None:
    # GH#184: 全スロット・全ページで同じ end_time(実行の開始の 30 秒前。API は要求の時刻より
    # 10 秒以上前に限る。値は実装の定数とは独立に書く)
    seen: list[httpx.Request] = []
    pages = {
        "a": [
            (200, page([tweet(str(500 - i)) for i in range(100)], next_token="tok1"), {}),
            (200, page([tweet(str(400 - i)) for i in range(10)]), {}),
        ],
        "b": [(200, page([tweet("600")]), {})],
    }
    connector_from(pages, slots=("a", "b"), daily_read_cap=220, seen=seen, now=NOW).fetch(
        make_source(), {}
    )
    assert len(seen) == 3
    assert [parse_qs(urlsplit(str(r.url)).query)["end_time"] for r in seen] == [
        ["2026-10-17T13:48:30Z"]
    ] * 3


class SearchServer:
    """スロットごとの投稿を作成の時刻つきで持つ search/recent の模型(GH#184)。

    時計は start から始まり、要求に応えるたびに gap 進む(コネクタの時計も now で共有する)。
    end_time が無ければ要求の 30 秒前より前を返し(API の既定)、あれば end_time より前
    (end_time は含まない)を返す。start_time があればその時刻から(start_time は含む)を返す。
    時刻の範囲の違反(invalid_time_window。GH#343)と、since_id か until_id を start_time か
    end_time と一緒に受けた要求(GH#319)は 400(API の制約)。
    新しい順・since_id より新しいものだけ・max_results まで。
    """

    def __init__(self, posts: list[tuple[str, datetime]], *, start: datetime, gap: timedelta):
        self._posts = posts
        self._clock = start
        self._gap = gap

    def now(self) -> datetime:
        return self._clock

    def handle(self, request: httpx.Request) -> httpx.Response:
        requested = self._clock  # この要求の時刻
        self._clock += self._gap  # 次の要求までに経つ時間
        query = parse_qs(urlsplit(str(request.url)).query)
        slot = query["query"][0].removeprefix("(").removesuffix(f") {X_SEARCH_QUERY_SUFFIX}")
        if mixes_id_and_time(query) or invalid_time_window(query, requested):
            return httpx.Response(400, json={})
        if "end_time" in query:
            until = datetime.strptime(query["end_time"][0], X_TIME_FORMAT).replace(tzinfo=UTC)
        else:
            until = requested - timedelta(seconds=30)
        start = SNOWFLAKE_EPOCH
        if "start_time" in query:
            start = datetime.strptime(query["start_time"][0], X_TIME_FORMAT).replace(tzinfo=UTC)
        since = int(query.get("since_id", ["0"])[0])
        ids = sorted(
            (int(snowflake_at(at)) for s, at in self._posts if s == slot and start <= at < until),
            reverse=True,
        )
        data = [tweet(str(i)) for i in ids if i > since][: int(query["max_results"][0])]
        return httpx.Response(200, json=page(data))


def test_new_post_in_earlier_slot_during_run_is_fetched_next_run() -> None:
    # GH#184: スロットは順に取る。A を取ったあと・B を取る前に A に入った新着 a' より新しい b' を
    # B が取ると、次回の since_id が a' を越えて a' が恒久欠落する。上限を共通にして防ぐ。
    # コネクタの時計も実行中に進めて、上限を要求ごとに取り直す実装も捉える
    a_new = NOW + timedelta(seconds=10)  # A の要求(NOW)のあと・B の要求(NOW+60 秒)の前
    posts = [
        ("a", NOW - timedelta(minutes=5)),
        ("b", NOW - timedelta(minutes=4)),
        ("a", a_new),
        ("b", NOW + timedelta(seconds=20)),  # b': B の要求の前に入る
    ]

    def run(run_start: datetime, cursor: dict):
        server = SearchServer(posts, start=run_start, gap=timedelta(seconds=60))
        return XSearchConnector(
            client=httpx.Client(transport=httpx.MockTransport(server.handle)),
            credentials=CREDS,
            slots=("a", "b"),
            daily_read_cap=20,
            unit_price_usd=0.004,
            sleep=lambda _s: None,
            now=server.now,
        ).fetch(make_source(), cursor)

    first = run(NOW, {})
    assert first.partial_error is None
    second = run(NOW + timedelta(days=1), first.next_cursor)
    assert snowflake_at(a_new) in [i.external_id for i in second.items]


def test_watermark_second_is_reread_and_cursor_advances() -> None:
    # GH#319: watermark は since_id でなく、時刻を秒に切り捨てた start_time(含む)で送る。
    # 同じ秒の投稿は読み直しになる(collect の UNIQUE で吸収)が、その前の秒は取らない。
    # 模型は since_id と end_time の併用を 400 にするので、併用への退行もここで落ちる
    mark = datetime(2026, 10, 17, 12, 49, 0, 500000, tzinfo=UTC)  # 前回の最大 id の時刻
    same_second = mark - timedelta(milliseconds=400)
    new = NOW - timedelta(minutes=1)
    posts = [("a", mark - timedelta(seconds=1)), ("a", same_second), ("a", mark), ("a", new)]
    server = SearchServer(posts, start=NOW, gap=timedelta(seconds=60))
    result = XSearchConnector(
        client=httpx.Client(transport=httpx.MockTransport(server.handle)),
        credentials=CREDS,
        slots=("a",),
        daily_read_cap=20,
        unit_price_usd=0.004,
        sleep=lambda _s: None,
        now=server.now,
    ).fetch(make_source(), {"since_id": snowflake_at(mark)})
    assert result.partial_error is None
    assert [i.external_id for i in result.items] == [
        snowflake_at(new),
        snowflake_at(mark),
        snowflake_at(same_second),
    ]
    assert result.next_cursor == {"since_id": snowflake_at(new)}


def _x_time(when: datetime) -> list[str]:
    return [when.strftime(X_TIME_FORMAT)]


@pytest.mark.parametrize(
    ("query", "invalid"),
    [
        ({}, False),
        ({"end_time": _x_time(NOW - timedelta(seconds=10))}, False),  # 10 秒前ちょうどは受ける
        ({"end_time": _x_time(NOW - timedelta(seconds=9))}, True),
        (
            {
                "start_time": _x_time(NOW - timedelta(days=7)),  # 7 日窓の端ちょうどは受ける
                "end_time": _x_time(NOW - timedelta(seconds=30)),
            },
            False,
        ),
        (
            {
                "start_time": _x_time(NOW - timedelta(days=7, seconds=1)),
                "end_time": _x_time(NOW - timedelta(seconds=30)),
            },
            True,
        ),
        # end_time が無ければ、要求の 30 秒前(API の既定の上限)と比べる
        ({"start_time": _x_time(NOW - timedelta(seconds=31))}, False),
        ({"start_time": _x_time(NOW - timedelta(seconds=30))}, True),
    ],
)
def test_invalid_time_window_bounds(query, invalid) -> None:
    # GH#343: 模型が持つ search/recent の時刻の制約の境界(値は API の仕様から独立に書く)
    assert invalid_time_window(query, NOW) is invalid


@pytest.mark.parametrize(
    ("mark_offset", "accepted"),
    [
        (timedelta(seconds=-1), True),  # start_time が end_time の 1 秒前 = 受け付ける
        (timedelta(0), False),  # 同じ時刻 = 400
        (timedelta(seconds=1), False),  # 逆転 = 400
    ],
)
@pytest.mark.parametrize("model", ["pages", "server"])
def test_fakes_reject_start_time_not_before_end_time(model, mark_offset, accepted) -> None:
    # GH#343: search/recent は start_time が end_time より前であることを求め、満たさない要求を
    # 400 で拒む。両方の模型が逆転と同値を 400 にし、壊れた時刻の範囲で成功系のテストが通らない
    # ことを確かめる。本番の watermark は前回の end_time より前の投稿なので、この境界に届くのは
    # 時計が戻ったときだけ
    end_time = NOW - timedelta(seconds=30)  # 実行の開始の 30 秒前(GH#184)
    since = {"since_id": snowflake_at(end_time + mark_offset)}
    if model == "pages":
        connector = connector_from({"ai": [(200, page([]), {})]}, slots=("ai",), now=NOW)
    else:
        server = SearchServer([], start=NOW, gap=timedelta(seconds=60))
        connector = XSearchConnector(
            client=httpx.Client(transport=httpx.MockTransport(server.handle)),
            credentials=CREDS,
            slots=("ai",),
            daily_read_cap=20,
            unit_price_usd=0.004,
            sleep=lambda _s: None,
            now=server.now,
        )
    if accepted:
        assert connector.fetch(make_source(), since).partial_error is None
    else:
        with pytest.raises(FatalError, match="400"):
            connector.fetch(make_source(), since)


def test_auth_error_is_fatal() -> None:
    with pytest.raises(FatalError, match="認証失敗"):
        connector_from({"a": [(401, {}, {})]}, slots=("a",)).fetch(make_source(), {})


@pytest.mark.parametrize("status", [401, 403])
def test_auth_error_after_partial_fetch_is_fatal_with_reads_and_cost(status) -> None:
    # GH#178: 部分取得のあとの 401/403 は致命の失敗のまま送出し、先のスロットと同じスロットの
    # 前のページで読んだぶんの読取数と費用を添える(collect が台帳に残す。ホームTL と同じ)
    pages = {
        "a": [
            (200, page([tweet("900"), tweet("899")], next_token="ta"), {}),
            (200, page([tweet("898")]), {}),
        ],
        "b": [(200, page([tweet("800")], next_token="tb"), {}), (status, {}, {})],
    }
    with pytest.raises(FatalError, match="認証失敗") as raised:
        connector_from(pages, slots=("a", "b"), daily_read_cap=40).fetch(make_source(), {})
    assert raised.value.api_reads == 4  # a の 2 + 1 件 + b の 1 ページ目の 1 件
    assert raised.value.estimated_cost_usd == pytest.approx(0.016)
    # 累計 0 件での 401/403 は読取なし
    with pytest.raises(FatalError, match="認証失敗") as raised:
        connector_from({"a": [(status, {}, {})]}, slots=("a",)).fetch(make_source(), {})
    assert (raised.value.api_reads, raised.value.estimated_cost_usd) == (0, 0.0)


def test_same_tweet_in_two_slots_returned_per_slot() -> None:
    # 重複返却は collect の UNIQUE(source_id, external_id)が吸収する(設計 02 §1)
    pages = {
        "a": [(200, page([tweet("700")]), {})],
        "b": [(200, page([tweet("700")]), {})],
    }
    result = connector_from(pages, slots=("a", "b")).fetch(make_source(), {})
    assert [i.external_id for i in result.items] == ["700", "700"]
    assert result.stats.api_reads == 2  # 課金は2件(読取ベース)


def test_split_budget() -> None:
    assert _split_budget(35, 3) == [12, 12, 11]
    assert _split_budget(30, 3) == [10, 10, 10]
    assert _split_budget(35, 1) == [35]


def test_search_note_tweet_full_text_preferred() -> None:
    # GH#94: 検索でも note_tweet の全文を raw_content に
    long = tweet("900", "切り詰めテキスト…")
    long["note_tweet"] = {"text": "検索の全文。" * 100}
    seen: list[httpx.Request] = []
    conn = connector_from({"ai": [(200, page([long]), {})]}, slots=["ai"], seen=seen)
    result = conn.fetch(make_source(), {})

    (item,) = result.items
    assert item.raw_content == "検索の全文。" * 100
    fields = parse_qs(urlsplit(str(seen[0].url)).query)["tweet.fields"][0]
    assert "note_tweet" in fields


# --- 出来事の調査の X の反応(GH#415 の 3 本目) ---


def posts_session(handler) -> XApiSession:
    return XApiSession(
        client=httpx.Client(transport=httpx.MockTransport(handler)),
        credentials=CREDS,
        sleep=lambda _s: None,
    )


POSTS_START = datetime(2026, 11, 12, tzinfo=UTC)
POSTS_END = datetime(2026, 11, 14, 11, 0, tzinfo=UTC)


def test_search_posts_reads_one_page_by_relevancy_without_expansions() -> None:
    long = tweet("902", "切り詰め…", created="2026-11-13T09:00:00.000Z")
    long["note_tweet"] = {"text": "長文の全文"}
    body = page(
        [
            tweet("901", "仕事にならない", created="2026-11-13T08:00:00.000Z"),
            long,
            {"id": "x1", "text": "id が数字でない"},
            {"id": "903", "text": "   "},
            {"id": "904"},
            "形が違う",
        ]
    )
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=body)

    result = search_posts(
        posts_session(handler),
        "Microsoft 365 障害",
        start=POSTS_START,
        end=POSTS_END,
        max_results=20,
    )
    assert result == XPostsResult(
        posts=[
            XPost("https://x.com/i/web/status/901", "仕事にならない", "2026-11-13T08:00:00Z"),
            XPost("https://x.com/i/web/status/902", "長文の全文", "2026-11-13T09:00:00Z"),
        ],
        api_reads=6,  # 課金は応答の data の件数(形の悪い投稿も数える)
    )
    [request] = seen
    query = {k: v[0] for k, v in parse_qs(urlsplit(str(request.url)).query).items()}
    assert query == {
        "query": f"(Microsoft 365 障害) {X_SEARCH_QUERY_SUFFIX}",
        "max_results": "20",
        "start_time": "2026-11-12T00:00:00Z",
        "end_time": "2026-11-14T11:00:00Z",
        "sort_order": "relevancy",
        "tweet.fields": "created_at,note_tweet",
    }
    assert "authorization" in {k.lower() for k in request.headers}  # OAuth 1.0a の署名つき


def test_search_posts_without_results_is_empty() -> None:
    result = search_posts(
        posts_session(lambda request: httpx.Response(200, json={"meta": {"result_count": 0}})),
        "abc",
        start=POSTS_START,
        end=POSTS_END,
        max_results=20,
    )
    assert result == XPostsResult(posts=[], api_reads=0)


@pytest.mark.parametrize(
    ("response", "reads"),
    [
        (httpx.Response(429, json={}), 0),  # rate limit は待たない
        (httpx.Response(402, json={}), 0),  # クレジット切れ
        (httpx.Response(401, json={}), 0),
        (httpx.Response(200, text="not json"), 20),  # 課金された数が分からない = 上限で数える
        (httpx.Response(200, json={"data": {}}), 20),
        (httpx.Response(200, json=[1]), 20),
    ],
)
def test_search_posts_failure_raises_with_billable_reads(response, reads) -> None:
    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return response

    with pytest.raises(XPostsError) as raised:
        search_posts(
            posts_session(handler), "abc", start=POSTS_START, end=POSTS_END, max_results=20
        )
    assert raised.value.api_reads == reads
    assert len(sent) == 1  # 4xx は試し直さない


@pytest.mark.parametrize(
    ("error", "reads"),
    [
        (httpx.ConnectError("down"), 0),  # 送っていない
        (httpx.ConnectTimeout("slow"), 0),
        # 送った後の失敗は、X が処理して課金したかが分からない = 上限の件数
        (httpx.ReadTimeout("no response"), 20),
        (httpx.RemoteProtocolError("closed"), 20),
    ],
)
def test_search_posts_transport_failure_is_sent_once(error, reads) -> None:
    # 試し直しの読み取りを、調査の月の上限の判定と台帳から漏らさない(Codex 指摘)
    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        raise error

    with pytest.raises(XPostsError) as raised:
        search_posts(
            posts_session(handler), "abc", start=POSTS_START, end=POSTS_END, max_results=20
        )
    assert raised.value.api_reads == reads
    assert len(sent) == 1


def test_search_posts_does_not_retry_on_5xx() -> None:
    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(503, json={})

    with pytest.raises(XPostsError) as raised:
        search_posts(
            posts_session(handler), "abc", start=POSTS_START, end=POSTS_END, max_results=20
        )
    assert raised.value.api_reads == 0 and len(sent) == 1


def test_session_retries_are_bounded_and_default_unchanged() -> None:
    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(503, json={})

    session = posts_session(handler)
    assert session.get("https://api.twitter.com/2/x", {}).status_code == 503
    assert len(sent) == 3  # 既定は今までどおり 2 回まで試し直す
    with pytest.raises(ValueError, match="retries"):
        session.get("https://api.twitter.com/2/x", {}, retries=3)
