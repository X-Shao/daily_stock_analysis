"""Offline regressions for shared market context deadlines and partial reports."""
import json
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from src.config import Config
from src.core.batch_coverage import BatchAnalysisResults, BatchCoverage
from src.core.pipeline import StockAnalysisPipeline, _DaemonThreadMarketContextExecutor
from src.notification import NotificationService
from src.services.feishu_card_builder import build_feishu_cards_v2
from src.services.report_viewmodel import build_dashboard_viewmodel


def _pipeline(tmp_path):
    p = StockAnalysisPipeline.__new__(StockAnalysisPipeline)
    p.config = Config(per_stock_timeout_seconds=1, max_workers=1,
                      market_review_enabled=True, daily_market_context_enabled=True,
                      database_path=str(tmp_path / "coverage.db"))
    p.max_workers = 1
    p.query_source = "cli"
    p.query_id = "offline-coverage"
    p.daily_market_context_allow_generate = True
    p.daily_market_context_enabled = True
    p.db = MagicMock()
    p.fetcher_manager = MagicMock()
    p._save_local_report = MagicMock()
    p._send_notifications = MagicMock()
    return p


def test_shared_setup_and_stock_work_have_independent_deadlines(tmp_path):
    p = _pipeline(tmp_path)
    context = object()
    calls = []

    def slow_market(market, **kwargs):
        calls.append(market)
        time.sleep(.60)
        return context

    def stock(code, **kwargs):
        assert list(kwargs["prepared_market_contexts"].values()) == [context]
        time.sleep(.60)
        return SimpleNamespace(code=code, success=True)

    p._load_daily_market_context = slow_market
    p.process_single_stock = stock
    results = p.run(stock_codes=["601398", "601318", "002223"], send_notification=False)
    assert calls == ["cn"]
    assert len(results) == 3
    assert results.coverage == BatchCoverage(3, 3, ())
    p._save_local_report.assert_called_once()


def test_timed_out_market_context_not_restarted_or_counted_as_stock_failure(tmp_path):
    p = _pipeline(tmp_path)
    release = threading.Event()
    calls = []

    def slow_market(market, **kwargs):
        calls.append(market)
        release.wait(5)
        return None

    def stock(code, **kwargs):
        assert list(kwargs["prepared_market_contexts"].values()) == [None]
        return SimpleNamespace(code=code, success=True)

    p._load_daily_market_context = slow_market
    p.process_single_stock = stock
    try:
        results = p.run(stock_codes=["601398", "601318"], send_notification=False)
        assert calls == ["cn"]
        assert len(results) == 2
        assert results.coverage.missing_market_contexts
        assert p._batch_market_context_timed_out == {"cn"}
    finally:
        release.set()
        with _DaemonThreadMarketContextExecutor._condition:
            assert _DaemonThreadMarketContextExecutor._condition.wait_for(
                lambda: not _DaemonThreadMarketContextExecutor._occupied, timeout=3
            )


@pytest.mark.parametrize("succeeded", [0, 2, 3])
def test_coverage_preserved_in_markdown_and_native_feishu(succeeded):
    from src.analyzer import AnalysisResult

    symbols = ["601398", "601318", "002223"]
    results = BatchAnalysisResults([
        AnalysisResult(code=c, name=c, sentiment_score=50, trend_prediction="盘整",
                       operation_advice="观望", confidence_level="中", success=True)
        for c in symbols[:succeeded]
    ])
    results.coverage = BatchCoverage(
        3, succeeded, tuple((c, "timeout") for c in symbols[succeeded:]),
    )
    notifier = NotificationService.__new__(NotificationService)
    notifier._get_report_language = lambda _: "zh"
    notifier.generate_dashboard_report = lambda r, **kw: "# Dashboard"
    markdown = notifier.generate_aggregate_report(results, "simple")
    assert f"{succeeded}/3" in markdown
    vm = build_dashboard_viewmodel(results, report_language="zh", summary_only=True,
                                   analysis_coverage=results.coverage.text("zh"))
    assert len(vm.stocks) == succeeded
    cards = json.dumps(build_feishu_cards_v2(vm), ensure_ascii=False)
    assert f"{succeeded}/3" in cards
    for code in symbols[succeeded:]:
        assert code in markdown and code in cards
    if succeeded < 3:
        assert "超时" in cards
