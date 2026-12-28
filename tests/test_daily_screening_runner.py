"""Offline regression tests for the isolated daily screening runner."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from scripts.run_daily_screening import run_screening


class DailyScreeningTest(unittest.TestCase):
    def invoke(self, phase, result, analysis=None, delivered=True):
        with tempfile.TemporaryDirectory() as tmp:
            screen = Mock(return_value=result)
            analyze = Mock(return_value=analysis or ([], ""))
            notify = Mock(return_value=delivered)
            code = run_screening(
                phase=phase, as_of="2026-12-28", watchlist=["601398", "SH601318"],
                output_dir=Path(tmp), screen=screen, analyze=analyze, notify=notify,
            )
            status = json.loads((Path(tmp) / "screening-status.json").read_text())
            return code, status, screen, analyze, notify

    def test_non_trading_or_unknown_never_calls_services(self):
        for phase, expected in [("non_trading", 0), ("unknown", 1), ("premarket", 1)]:
            with self.subTest(phase=phase):
                code, status, screen, analyze, notify = self.invoke(phase, {})
                self.assertEqual(code, expected)
                screen.assert_not_called()
                analyze.assert_not_called()
                notify.assert_not_called()
                self.assertEqual(status["status"], "skipped" if expected == 0 else "blocked_phase")

    def test_selects_at_most_three_new_unique_codes_without_mutating_watchlist(self):
        rows = [{"code": c, "name": c, "reason": "rank reason"} for c in
                ["601398", "601318", "600001", "600001", "000002", "300003", "not-a-code", "600004"]]
        result = {"candidates": rows, "snapshot_count": 5000, "ranking_mode": "llm", "llm_model_used": "gpt-6.3-astra", "analysis_skills": ["rsi_mean_reversion"]}
        code, status, screen, analyze, notify = self.invoke(
            "postmarket", result, (["600001", "000002", "300003"], "deep report"),
        )
        self.assertEqual(code, 0)
        analyze.assert_called_once_with(["600001", "000002", "300003"], ["rsi_mean_reversion"])
        self.assertEqual(status["requested"], ["600001", "000002", "300003"])
        self.assertEqual(status["completed"], status["requested"])
        self.assertEqual(status["status"], "complete")
        sent = notify.call_args.args[0]
        self.assertIn("自动选股", sent)
        self.assertIn("deep report", sent)
        self.assertIn("rank reason", sent)
        self.assertNotIn("601398", sent)

    def test_stale_snapshot_blocks_deep_analysis(self):
        result = {"candidates": [{"code": "600001"}], "snapshot_count": 5000,
                  "degradation": ["Snapshot source fallback: last_good_cache stale"]}
        code, status, _, analyze, notify = self.invoke("postmarket", result)
        self.assertEqual(code, 1)
        self.assertEqual(status["status"], "blocked_snapshot")
        analyze.assert_not_called()
        notify.assert_not_called()

    def test_no_eligible_candidates_returns_no_trade_note(self):
        code, status, _, analyze, notify = self.invoke(
            "postmarket", {"candidates": [{"code": "601398"}], "snapshot_count": 5000}
        )
        self.assertEqual(code, 0)
        self.assertEqual(status["status"], "no_candidates")
        analyze.assert_not_called()
        self.assertIn("没有新的合格候选", notify.call_args.args[0])

    def test_partial_coverage_is_not_success(self):
        code, status, _, analyze, notify = self.invoke(
            "postmarket", {"candidates": [{"code": "600001"}, {"code": "000002"}], "snapshot_count": 5000},
            (["600001"], "partial report"),
        )
        self.assertEqual(code, 1)
        self.assertEqual(status["status"], "partial")
        self.assertEqual(status["completed"], ["600001"])
        self.assertIn("1/2", notify.call_args.args[0])

    def test_failed_delivery_is_visible(self):
        code, status, _, _, _ = self.invoke(
            "postmarket", {"candidates": [{"code": "600001"}], "snapshot_count": 5000},
            (["600001"], "deep report"), delivered=False,
        )
        self.assertEqual(code, 1)
        self.assertFalse(status["notification_accepted"])
        self.assertEqual(status["status"], "delivery_failed")


if __name__ == "__main__":
    unittest.main()
