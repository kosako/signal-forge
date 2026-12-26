"""当月の費用の集計と、上限を超えそうなときの知らせ(設計 03 §7)。読むだけ。

doctor #9・`intel doctor --cost`・受信デーモンの内蔵タイマーが使う。
"""

from __future__ import annotations

import calendar
import sqlite3
from datetime import UTC, datetime

from app.config import Config

# 着地見込みは月初からの平均を延ばすので、月の初めは 1 日の振れで大きく動く。この日(UTC)から知らせる
PACE_MIN_DAY = 7


def table_exists(conn: sqlite3.Connection, name: str) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)
        ).fetchone()
        is not None
    )


def month_cost_summary(
    conn: sqlite3.Connection, config: Config, now: datetime | None = None
) -> dict[str, float]:
    """当月(UTC の暦月)の実績と着地見込み。月次レポート(plan #25)は未実装。"""
    now = datetime.now(UTC) if now is None else now.astimezone(UTC)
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
    if table_exists(conn, "dig_review_calls"):  # migration 050(GH#474)
        llm_cost += conn.execute(
            "SELECT coalesce(sum(cost_usd), 0) FROM dig_review_calls "
            "WHERE created_at LIKE ? || '%'",
            (month_prefix,),
        ).fetchone()[0]
    fallback_estimated = 0.0
    if table_exists(conn, "llm_fallback_calls"):  # migration 018(GH#156)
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
    if table_exists(conn, "analysis_review_calls"):  # migration 038(GH#423)
        # 分析の確かめ。この段の月の上限([analysis_review].monthly_cap_usd)は確かめの側で止める。
        # 費用が分からなかった呼び出しは、課金されうる最大の額で積んである(予備と同じ。GH#241)
        review_cost = conn.execute(
            "SELECT coalesce(sum(cost_usd), 0) FROM analysis_review_calls "
            "WHERE created_at LIKE ? || '%'",
            (month_prefix,),
        ).fetchone()[0]
        llm_cost += review_cost
    if table_exists(conn, "x_signal_runs"):  # migration 004 未適用の DB を落とさない
        x_cost += conn.execute(
            "SELECT coalesce(sum(estimated_cost_usd), 0) FROM x_signal_runs "
            "WHERE started_at LIKE ? || '%'",
            (month_prefix,),
        ).fetchone()[0]
    investigate_x = 0.0
    if table_exists(conn, "investigation_x_reads"):  # migration 036(GH#415 の 3 本目)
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


def month_cost_text(summary: dict[str, float], config: Config) -> str:
    """実績・内訳・着地見込み・上限の 1 行。"""
    return (
        f"実績 ${summary['spent_usd']:.2f}({llm_cost_text(summary)} / "
        f"{x_cost_text(summary, config)})→ 着地見込み ${summary['projected_usd']:.2f} / "
        f"上限 ${summary['cap_usd']:g}"
    )


def month_cost_alert(
    conn: sqlite3.Connection, config: Config, now: datetime
) -> tuple[str, str] | None:
    """上限を超えたか超えそうなら、(同じ知らせを 1 回にする key, 知らせる文)を返す(GH#780)。

    key は UTC の月・段階(pace = 超えそう・over = 超えた)・上限。上限を変えたら、もう一度知らせる。
    """
    summary = month_cost_summary(conn, config, now)
    month = now.astimezone(UTC)
    cap = summary["cap_usd"] + 1e-9  # 足し算と割り算の誤差で、ちょうどの額を超えたと数えない
    if summary["spent_usd"] > cap:
        stage, title = "over", "上限を超えました"
    elif summary["projected_usd"] > cap and month.day >= PACE_MIN_DAY:
        stage, title = "pace", "上限を超えそうです"
    else:
        return None
    text = (
        f"💰 {month.month} 月の費用が{title}\n{month_cost_text(summary, config)}\n"
        "自動では止まりません。減らし方は runbook §24"
    )
    return f"{month:%Y-%m}:{stage}:{float(summary['cap_usd'])!r}", text
