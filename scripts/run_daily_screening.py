"""Run post-close candidate screening separately from the fixed watchlist report.

The scheduler selects the existing defensive dual_low strategy, screens up to five
ranked candidates and analyzes at most three new A-share codes. No watchlist writes.
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

STRATEGY = "dual_low"
SCREEN_LIMIT = 5
ANALYSIS_LIMIT = 3


def _code(value):
    """Match A-share code spellings in the configured watchlist and engine output."""
    match = re.fullmatch(r"(?:(?:SH|SZ|BJ)[.:]?)?(\d{6})(?:\.(?:SH|SZ|BJ))?",
                         str(value or "").strip().upper())
    return match.group(1) if match else ""


def _text(value, limit=240):
    if isinstance(value, (tuple, list)):
        value = "；".join(str(item) for item in value[:5])
    return re.sub(r"\s+", " ", str(value or "")).replace("<", "＜").replace(">", "＞")[:limit]


def run_screening(*, phase, as_of, watchlist, output_dir, screen, analyze, notify):
    """Orchestrate one isolated run; callbacks permit offline tests without paid calls."""
    output_dir.mkdir(parents=True, exist_ok=True)
    status_path = output_dir / "screening-status.json"
    status = {
        "date": as_of, "phase": phase, "strategy": STRATEGY,
        "requested": [], "completed": [], "notification_accepted": False,
    }

    def record(value):
        status["status"] = value
        status_path.write_text(json.dumps(status, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"[daily-screening] status={value}")

    if phase != "postmarket":
        record("skipped" if phase == "non_trading" else "blocked_phase")
        return 0 if phase == "non_trading" else 1

    record("screening")
    try:
        screened = screen()
    except Exception as exc:
        status["error_type"] = type(exc).__name__
        record("screening_failed")
        return 1

    snapshot_meta = screened.get("snapshot_meta") or {}
    snapshot_as_of = str(snapshot_meta.get("as_of") or "")[:10]
    degradation = screened.get("degradation") or []
    status.update({
        "snapshot_count": screened.get("snapshot_count"),
        "snapshot_source": _text(screened.get("snapshot_source")),
        "snapshot_as_of": snapshot_as_of,
        "after_filter_count": screened.get("after_filter_count"),
        "ranking_mode": _text(screened.get("ranking_mode")),
        "llm_model_used": _text(screened.get("llm_model_used")),
        "llm_ranked": screened.get("llm_ranked"),
    })
    try:
        snapshot_count = int(screened.get("snapshot_count") or 0)
    except (TypeError, ValueError):
        snapshot_count = 0
    stale = (
        snapshot_meta.get("stale") is True
        or str(screened.get("snapshot_source") or "").lower() == "last_good_cache"
        or any("last_good_cache stale" in str(item).lower() for item in degradation)
        or (snapshot_as_of and snapshot_as_of != as_of)
    )
    if snapshot_count <= 0 or stale:
        record("blocked_snapshot")
        return 1

    seen = {_code(code) for code in watchlist}
    candidates = []
    for row in screened.get("candidates") or []:
        if not isinstance(row, dict):
            continue
        code = _code(row.get("code"))
        if not code or code in seen:
            continue
        seen.add(code)
        candidates.append({
            "code": code, "name": _text(row.get("name") or code, 60),
            "score": _text(row.get("score"), 32), "reason": _text(row.get("reason") or row.get("ranking_reason")),
            "risk": _text(row.get("risk_summary") or row.get("risk_flags") or row.get("risk_level")),
        })
        if len(candidates) == ANALYSIS_LIMIT:
            break

    codes = [row["code"] for row in candidates]
    status["requested"] = codes
    status["candidates"] = candidates
    lines = [
        f"# {as_of} 盘后自动选股（双低策略）",
        f"快照覆盖：{snapshot_count} 只；来源：{status['snapshot_source'] or '未知'}；"
        f"筛选后：{status['after_filter_count'] if status['after_filter_count'] is not None else '未知'}；"
        f"排序方式：{status['ranking_mode'] or '未知'}。",
        "仅供后续观察，不代表买入信号；不改动自选股。",
    ]
    if not status["llm_ranked"]:
        lines.append("本轮未确认 AI 重排成功，候选排序以引擎返回的实际方式为准。")
    if not codes:
        lines.append("今天没有新的合格候选。")
    for row in candidates:
        lines += [
            f"### {row['name']}（{row['code']}）",
            f"筛选评分：{row['score'] or '未知'}；理由：{row['reason'] or '未提供'}",
            f"风险：{row['risk'] or '未提供，仍需核验'}",
        ]

    completed = []
    brief = ""
    if codes:
        record("analyzing")
        try:
            skills = [skill for skill in screened.get("analysis_skills") or [] if isinstance(skill, str)]
            completed_raw, brief = analyze(codes, skills)
            completed_set = {_code(code) for code in completed_raw}
            completed = [code for code in codes if code in completed_set]
        except Exception as exc:
            status["analysis_error_type"] = type(exc).__name__
        status["completed"] = completed
        lines.append(f"**候选深度分析覆盖：{len(completed)}/{len(codes)}**")
        if len(completed) < len(codes):
            lines.append("部分候选未完成深度分析，不应将筛选结果视为已确认的结论。")
        if brief:
            lines.append(brief)

    report = "\n\n".join(lines) + "\n"
    (output_dir / "screening-summary.md").write_text(report, encoding="utf-8")
    try:
        status["notification_accepted"] = bool(notify(report))
    except Exception as exc:
        status["notification_error_type"] = type(exc).__name__
    if not status["notification_accepted"]:
        record("delivery_failed")
        return 1
    if not codes:
        record("no_candidates")
        return 0
    if len(completed) != len(codes):
        record("partial")
        return 1
    record("complete")
    return 0


def main():
    import os
    from src.core.trading_calendar import infer_market_phase
    from src.config import get_config

    now = datetime.now(timezone.utc)
    day = now.astimezone(ZoneInfo("Asia/Shanghai")).date().isoformat()
    phase = infer_market_phase("cn", now).value
    # Clone the existing daily workflow's repository/environment watchlist precedence.
    if os.environ.get("STOCK_LIST_CONFIG"):
        os.environ["STOCK_LIST"] = os.environ["STOCK_LIST_CONFIG"]
    config = get_config()

    def screen():
        from src.services.screening_service import ScreeningService
        return ScreeningService(config).screen(
            strategy=STRATEGY, market="cn", max_results=SCREEN_LIMIT,
        )

    def analyze(codes, skills):
        from src.core.pipeline import StockAnalysisPipeline
        pipeline = StockAnalysisPipeline(
            config=config, query_source="cli", analysis_skills=skills or None,
            daily_market_context_enabled=False, daily_market_context_allow_generate=False,
        )
        results = pipeline.run(stock_codes=codes, send_notification=False, current_time=now)
        brief = pipeline.notifier.generate_aggregate_report(results, "brief")
        return [result.code for result in results], brief

    def notify(report):
        from src.notification import NotificationService
        return NotificationService().send(
            report, route_type="report", dedup_key=f"report:auto-screening:{day}",
        )

    return run_screening(
        phase=phase, as_of=day, watchlist=config.stock_list,
        output_dir=Path("reports"), screen=screen, analyze=analyze, notify=notify,
    )


if __name__ == "__main__":
    raise SystemExit(main())
