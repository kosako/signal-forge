"""情報ソースの健康(設計 02 §1〜3: 機械が見つけ、人が判断する。GH#124 / GH#150)。

- source_failure_alerts: 連続で失敗しているソース(doctor #14・watchdog・週次の健康診断が使う)
- zero_yield_alerts: 取得が成功しても新着 0 件が続くソース(watchdog が使う)
- source_health_report: 週 1 回の健康診断の本文(poller の内蔵タイマーが日曜の夜に送る)。
  collect 段の外の取り込み(今の重点の HN の検索・X の興味シグナル)の続く失敗も載せる(GH#781)。
  週次レビュー(plan §6)の「ソースの棚卸し」を、人が思い出さなくても始められるようにする。
  collect・extract の段の上限で打ち切った日(budget_cuts。GH#340)もここで知らせる

読み取りだけ。ソースを止めたり config の URL を書き換えたりはしない(判断は人。設計 02 §3)。
"""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, date, datetime, timedelta

from app.config import Config
from app.delivery.telegram import escape_text
from app.focus import KIND_LABELS
from app.focus_collect import SOURCE_MODE as HN_FOCUS_MODE
from app.focus_collect import SOURCE_NAME as HN_FOCUS_SOURCE
from app.jst import JST

# consecutive_failures がこの回数に達したら人に知らせる(設計 02 §2・§3)。
# X = doctor #14 と watchdog / RSS = doctor #14 のみ(一時障害が多く約1週間で「死亡疑い」)
X_FAILURE_ALERT = 3
RSS_FAILURE_ALERT = 7
ALERT_ERROR_MAX_CHARS = 200  # 知らせる文に載せる直近エラーの上限(URL 込みで1〜2行)

REPORT_WEEKDAY = 6  # 健康診断を送る曜日(datetime.weekday() の日曜)。週次レビューの週末に合わせる
QUIET_DAYS = 14  # これだけ新しい記事が入らないソースを知らせる(週刊のフィードも 2 回分は待つ)
ZERO_YIELD_ALERT_DAYS = 3  # 普段の新着が 3 日途絶えたら週次を待たずに知らせる
ZERO_YIELD_BASELINE_DAYS = 28  # 直前 4 週で普段の頻度を判定する
ZERO_YIELD_MIN_READ_DAYS = 21  # 4 週のうち少なくとも 3 週分は読んだソースに限る
ZERO_YIELD_MAX_BASELINE_ZERO_DAYS = 3  # 週に数本のソースを除く
ZERO_YIELD_LOOKBACK_DAYS = 60  # 長期の停止を追い、無制限の履歴走査を避ける
RATE_DAYS = 28  # 👍・🔖 の率を見る配信の期間(直近 4 週)
RATE_MIN_DELIVERED = 10  # 率を出す最低の配信件数(少ないと率がぶれる)
RATE_SHOW = 3  # 率の低い方から並べるソースの数
# collect 段の外の取り込みは、この日数の間に試したものだけを見る(止めた後の古い失敗を知らせない)
OUTSIDE_COLLECT_DAYS = 7
CUT_DAYS = 7  # 段の上限で打ち切った日を数える期間(今日を含む直近 7 日。前の週の報告と重ねない)
# 送信側の安全網と同じ上限。HTML エスケープ後の UTF-16 文字数で数える。
SOURCE_REPORT_MAX_CHARS = 4000
_OMITTED_NOTE = "(省いた。DB の sources・collect_runs・x_signal_runs で確かめる)"


def source_failure_alerts(conn: sqlite3.Connection, source_type: str, threshold: int) -> list[str]:
    """enabled なソースのうち threshold 回以上連続で失敗しているものを 1 件 1 行で返す。

    doctor #14・watchdog・週次の健康診断用の平文(HTML エスケープは送る側)。
    """
    rows = conn.execute(
        "SELECT name, consecutive_failures, last_error FROM sources "
        "WHERE enabled = 1 AND type = ? AND consecutive_failures >= ? ORDER BY id",
        (source_type, threshold),
    ).fetchall()
    return [
        _failure_line(
            f"「{_one_line(row['name'])}」", row["consecutive_failures"], row["last_error"]
        )
        for row in rows
    ]


def _failure_line(name: str, count: int, error: str | None) -> str:
    # 改行は空白に寄せて 1 件 1 行を保つ(例外の文言は複数行になりうる)
    error = " ".join((error or "不明").split())
    if len(error) > ALERT_ERROR_MAX_CHARS:
        error = error[: ALERT_ERROR_MAX_CHARS - 1] + "…"
    return f"{name}が {count} 回連続で失敗(直近: {error})"


def zero_yield_alerts(conn: sqlite3.Connection, types: list[str], today: str) -> list[str]:
    """普段は毎日新着があるのに、読めていても 0 件が続くソースを返す。日は JST。

    X は、投稿を 1 件でも読んだ日か、予定した読み取りをすべて要求した日を、読んだ日とする(GH#778)。
    枠が無く読まなかった日は数えない。
    """
    if not types:
        return []
    marks = ",".join("?" * len(types))
    sources = conn.execute(
        f"SELECT id, name FROM sources WHERE enabled = 1 AND type != 'manual' "
        f"AND type IN ({marks}) ORDER BY id",
        types,
    ).fetchall()
    if not sources:
        return []

    today_date = date.fromisoformat(today)
    since = _utc_since(today, ZERO_YIELD_LOOKBACK_DAYS - 1 + ZERO_YIELD_BASELINE_DAYS)
    until = _utc_since(today, -1)
    read_days: dict[int, set[str]] = {row["id"]: set() for row in sources}
    item_days: dict[int, set[str]] = {row["id"]: set() for row in sources}
    for row in conn.execute(
        f"""SELECT r.source_id, date(r.started_at, '+9 hours') AS day
            FROM collect_runs r JOIN sources s ON s.id = r.source_id
            WHERE s.enabled = 1 AND s.type != 'manual' AND s.type IN ({marks})
              AND r.status = 'ok' AND (s.type != 'x' OR r.api_reads > 0 OR r.requested = 1)
              AND r.started_at >= ? AND r.started_at < ?
            GROUP BY r.source_id, day""",
        (*types, since, until),
    ):
        read_days[row["source_id"]].add(row["day"])
    for row in conn.execute(
        f"""SELECT i.source_id, date(i.fetched_at, '+9 hours') AS day
            FROM items i JOIN sources s ON s.id = i.source_id
            WHERE s.enabled = 1 AND s.type != 'manual' AND s.type IN ({marks})
              AND i.fetched_at >= ? AND i.fetched_at < ?
            GROUP BY i.source_id, day""",
        (*types, since, until),
    ):
        item_days[row["source_id"]].add(row["day"])

    alerts = []
    for source in sources:
        read = read_days[source["id"]]
        items = item_days[source["id"]]
        first_offset = 0 if today in read else 1  # 朝バッチ前なら昨日から数える
        streak = 0
        for offset in range(first_offset, ZERO_YIELD_LOOKBACK_DAYS):
            day = (today_date - timedelta(days=offset)).isoformat()
            if day not in read or day in items:
                break
            streak += 1
        if streak < ZERO_YIELD_ALERT_DAYS:
            continue
        baseline_end = today_date - timedelta(days=first_offset + streak)
        baseline = [
            (baseline_end - timedelta(days=offset)).isoformat()
            for offset in range(ZERO_YIELD_BASELINE_DAYS)
        ]
        read_count = sum(day in read for day in baseline)
        zero_count = sum(day in read and day not in items for day in baseline)
        if (
            read_count >= ZERO_YIELD_MIN_READ_DAYS
            and zero_count <= ZERO_YIELD_MAX_BASELINE_ZERO_DAYS
        ):
            alerts.append(
                f"「{_one_line(source['name'])}」に {streak} 日続けて新しい記事が入っていない"
                "(取得は成功。ふだんはほぼ毎日入る)"
            )
    return alerts


def source_health_report(conn: sqlite3.Connection, config: Config, today: str) -> str:
    """週 1 回の健康診断の本文(平文。HTML エスケープは送る側)。today は JST の暦日。

    何も無い週も送る(棚卸しの合図を兼ねる)。X を止めている間は X のソースを見ない
    (回数も新着も進まないので、止める前の状態で知らせ続けない)。
    """
    types = ["rss", "x"] if config.x.enabled else ["rss"]
    findings: list[str] = []
    for source_type in types:
        findings += [f"⚠️ {alert}" for alert in source_failure_alerts(conn, source_type, 1)]
    findings += [f"⚠️ {alert}" for alert in _outside_collect_failures(conn, config, today)]
    findings += [
        f"↪️ 「{_one_line(row['name'])}」のフィードが移転している(移転先: {row['moved_url']})"
        for row in _moved(conn, types)
    ]
    findings += [
        f"💤 「{_one_line(row['name'])}」に {QUIET_DAYS} 日間、新しい記事が入っていない"
        for row in _quiet(conn, types, today)
    ]
    findings += _budget_cuts(conn, config, today)
    rates = [
        f"・「{_one_line(row['name'])}」{100 * row['positive'] / row['delivered']:.0f}%"
        f"(👍・🔖 {row['positive']} / 配信 {row['delivered']})"
        for row in _lowest_rates(conn, types, today)
    ]
    title = "🩺 ソースの健康診断(週 1 回)"
    rate_title = (
        f"📊 👍・🔖 の率が低いソース(直近 {RATE_DAYS // 7} 週・配信 {RATE_MIN_DELIVERED} 件以上)"
    )
    guidance = "止める・URL を直すかはあなたが決めます(自動では変えません。手順は runbook §12)"
    lines = [title, ""]
    lines += findings or ["✅ 失敗・移転・新着なしのソースはありません"]
    lines += ["", rate_title]
    lines += rates or ["(対象のソースなし)"]
    lines += ["", guidance]
    report = "\n".join(lines)
    if _escaped_len(report) <= SOURCE_REPORT_MAX_CHARS:
        return report
    return _fit_report(findings, rates, title, rate_title, guidance)


def _outside_collect_failures(conn: sqlite3.Connection, config: Config, today: str) -> list[str]:
    """collect 段の外の取り込みで、続いている失敗(GH#781)。設定で止めた取り込みは見ない。

    今の重点の Hacker News 検索は enabled=0 の行に記録し、興味シグナルは一部の種類が失敗しても
    実行を ok にするので、上の source_failure_alerts と段の失敗の知らせには出ない。
    """
    since = _utc_since(today, OUTSIDE_COLLECT_DAYS - 1)
    alerts = []
    if config.focus.enabled and config.focus.hn_items > 0:
        row = conn.execute(
            "SELECT consecutive_failures, last_error FROM sources "
            "WHERE name = ? AND consecutive_failures > 0 AND last_error_at >= ? "
            # 同じ名前の別の RSS の失敗を、検索の失敗としない(focus_collect.ensure_source と同じ形)
            "AND type = 'rss' AND enabled = 0 AND json_extract(config, '$.mode') = ?",
            (HN_FOCUS_SOURCE, since, HN_FOCUS_MODE),
        ).fetchone()
        if row is not None:
            alerts.append(_failure_line("今の重点の Hacker News 検索", row[0], row["last_error"]))
    if config.x_signals.daily_read_cap > 0:
        failures: dict[str, int] = {}  # 種類 → 新しい側から続く失敗の回数
        errors: dict[str, str | None] = {}
        recovered: set[str] = set()  # 数え終えた種類
        for run in conn.execute(
            "SELECT started_at, outcomes, error FROM x_signal_runs "
            "WHERE backfill = 0 AND outcomes IS NOT NULL ORDER BY id DESC"
        ):
            old = run["started_at"] < since
            if old and failures.keys() <= recovered:
                break
            for kind, outcome in json.loads(run["outcomes"]).items():
                if kind in recovered or (old and kind not in failures):
                    continue
                if outcome != "failed":
                    recovered.add(kind)
                    continue
                failures[kind] = failures.get(kind, 0) + 1
                errors.setdefault(kind, run["error"])
        alerts += [
            _failure_line(f"{KIND_LABELS.get(f'x_{kind}', kind)}の取り込み", count, errors[kind])
            for kind, count in failures.items()
        ]
    return alerts


def _escaped_len(text: str) -> int:
    return len(escape_text(text).encode("utf-16-le")) // 2


def _fit_report(
    findings: list[str], rates: list[str], title: str, rate_title: str, guidance: str
) -> str:
    """節ごとの先頭行を残し、省略件数と案内の場所を先に確保する。"""

    def render(shown_findings: list[str], shown_rates: list[str]) -> str:
        lines = [title, ""]
        lines += shown_findings
        if not findings:
            lines.append("✅ 失敗・移転・新着なしのソースはありません")
        if omitted := len(findings) - len(shown_findings):
            lines.append(f"…ほか {omitted} 件{_OMITTED_NOTE}")
        lines += ["", rate_title]
        lines += shown_rates
        if not rates:
            lines.append("(対象のソースなし)")
        if omitted := len(rates) - len(shown_rates):
            lines.append(f"…ほか {omitted} 件{_OMITTED_NOTE}")
        lines += ["", guidance]
        return "\n".join(lines)

    shown_findings: list[str] = []
    for line in findings:
        if _escaped_len(render([*shown_findings, line], [])) <= SOURCE_REPORT_MAX_CHARS:
            shown_findings.append(line)
            continue
        # 単独でも入らない行だけを切る。通常の行は省略件数に含める。
        if _escaped_len(render([line], [])) > SOURCE_REPORT_MAX_CHARS:
            available = SOURCE_REPORT_MAX_CHARS - _escaped_len(render([*shown_findings, ""], []))
            if shortened := _truncate_line(line, available):
                shown_findings.append(shortened)
        break

    shown_rates: list[str] = []
    for line in rates:
        if _escaped_len(render(shown_findings, [*shown_rates, line])) <= SOURCE_REPORT_MAX_CHARS:
            shown_rates.append(line)
            continue
        if _escaped_len(render([], [line])) > SOURCE_REPORT_MAX_CHARS:
            available = SOURCE_REPORT_MAX_CHARS - _escaped_len(
                render(shown_findings, [*shown_rates, ""])
            )
            if shortened := _truncate_line(line, available):
                shown_rates.append(shortened)
        break

    return render(shown_findings, shown_rates)


def _truncate_line(line: str, budget: int) -> str:
    """エスケープ済みの実体参照を分断せず、平文の 1 行だけを切る。"""
    if budget < 2:
        return ""
    parts: list[str] = []
    used = 0
    for char in line:
        piece_len = _escaped_len(char)
        if used + piece_len > budget - 1:
            break
        parts.append(char)
        used += piece_len
    return "".join(parts) + "…" if parts else ""


def _moved(conn: sqlite3.Connection, types: list[str]) -> list[sqlite3.Row]:
    marks = ",".join("?" * len(types))
    return conn.execute(
        f"SELECT name, moved_url FROM sources WHERE enabled = 1 AND type IN ({marks}) "
        "AND moved_url IS NOT NULL ORDER BY id",
        types,
    ).fetchall()


def _quiet(conn: sqlite3.Connection, types: list[str], today: str) -> list[sqlite3.Row]:
    """QUIET_DAYS の間に新しい記事が入っていないソース(登録して間もないソースは除く)。"""
    since = _utc_since(today, QUIET_DAYS)
    marks = ",".join("?" * len(types))
    return conn.execute(
        f"""
        SELECT s.name FROM sources s
        WHERE s.enabled = 1 AND s.type IN ({marks}) AND s.created_at < ?
          AND NOT EXISTS (
            SELECT 1 FROM items i WHERE i.source_id = s.id AND i.fetched_at >= ?
          )
        ORDER BY s.id
        """,
        (*types, since, since),
    ).fetchall()


def _budget_cuts(conn: sqlite3.Connection, config: Config, today: str) -> list[str]:
    """直近 CUT_DAYS 日に、段の上限か通算期限で残りを次へ回した日。

    日は JST の暦日で数える。上限を上げるか、ソースを減らすかの判断の材料にする。
    """
    since = _utc_since(today, CUT_DAYS - 1)
    rows = conn.execute(
        """
        SELECT b.kind, s.name, count(DISTINCT date(b.created_at, '+9 hours')) AS days,
               max(b.deferred) AS most
        FROM budget_cuts b LEFT JOIN sources s ON s.id = b.source_id
        WHERE b.created_at >= ? AND (b.source_id IS NULL OR s.enabled = 1)
        GROUP BY b.kind, b.source_id
        ORDER BY CASE b.kind WHEN 'collect_time' THEN 0 WHEN 'extract_time' THEN 1 ELSE 2 END,
                 b.source_id
        """,
        (since,),
    ).fetchall()
    stages = {
        "collect_time": ("収集", config.collect.time_budget_s, "ソース"),
        "extract_time": ("本文抽出", config.extract.time_budget_s, "件"),
    }
    deadlines = {
        "collect_deadline": ("収集", "ソース"),
        "extract_deadline": ("本文抽出", "件"),
        "analyze_deadline": ("本分析", "件"),
    }
    lines = []
    for row in rows:
        period = f"直近 {CUT_DAYS} 日のうち {row['days']} 日"
        if row["kind"] in stages:
            label, budget_s, unit = stages[row["kind"]]
            lines.append(
                f"⏱️ {label}の段が時間の上限({budget_s} 秒)で打ち切られた({period}。"
                f"最も多い回は {row['most']} {unit}を次の実行へ回した)"
            )
        elif row["kind"] in deadlines:
            label, unit = deadlines[row["kind"]]
            lines.append(
                f"⏱️ {label}の段が通算期限({config.run.pre_delivery_budget_s} 秒)で打ち切られた"
                f"({period}。最も多い回は {row['most']} {unit}を次の実行へ回した)"
            )
        else:
            lines.append(
                f"📦 「{_one_line(row['name'])}」が 1 回の上限"
                f"({config.collect.rss_max_items} 件)を超えた({period}。"
                f"最も多い回は {row['most']} 件を次の実行へ回した)"
            )
    return lines


def _lowest_rates(conn: sqlite3.Connection, types: list[str], today: str) -> list[sqlite3.Row]:
    """直近 RATE_DAYS の配信での 👍・🔖 の率が低いソース(KPI 04 をソース単位にしたもの)。

    母集団は配信済みの digest の item(無反応の配信も分母に入る)。反応は item ごとの最新。
    ほかの欄と同じ種類のソースだけを見る(手動の投入と、止めている X は見直しの対象でない)。
    """
    since = (datetime.fromisoformat(today) - timedelta(days=RATE_DAYS)).strftime("%Y-%m-%d")
    marks = ",".join("?" * len(types))
    return conn.execute(
        f"""
        WITH delivered AS (
          SELECT DISTINCT CAST(je.value AS INTEGER) AS item_id
          FROM digests, json_each(digests.item_ids) AS je
          WHERE digests.delivery_status = 'sent' AND digests.digest_date > ?
        ),
        latest AS (
          SELECT item_id, value,
                 row_number() OVER (PARTITION BY item_id ORDER BY created_at DESC, id DESC) AS rn
          FROM signals WHERE kind = 'reaction'
        )
        SELECT s.name, count(*) AS delivered,
               coalesce(sum(latest.value IN ('useful', 'dig')), 0) AS positive
        FROM delivered
        JOIN items i ON i.id = delivered.item_id
        JOIN sources s ON s.id = i.source_id
        LEFT JOIN latest ON latest.item_id = delivered.item_id AND latest.rn = 1
        WHERE s.enabled = 1 AND s.type IN ({marks})
        GROUP BY s.id
        HAVING count(*) >= ?
        ORDER BY 1.0 * positive / count(*), count(*) DESC, s.id
        LIMIT ?
        """,
        (since, *types, RATE_MIN_DELIVERED, RATE_SHOW),
    ).fetchall()


def _utc_since(today: str, days: int) -> str:
    """JST の暦日 today の days 日前の 0 時を、items.fetched_at と比べられる UTC の文字列に。"""
    start = datetime.fromisoformat(today).replace(tzinfo=JST) - timedelta(days=days)
    return start.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _one_line(text: str) -> str:
    return " ".join(text.split())
