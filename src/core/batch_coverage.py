"""Batch coverage metadata, separate from successful stock analysis rows."""
from dataclasses import dataclass
import re


@dataclass(frozen=True)
class BatchCoverage:
    attempted: int
    succeeded: int
    failures: tuple[tuple[str, str], ...]
    missing_market_contexts: tuple[str, ...] = ()

    def text(self, language: str = "zh") -> str:
        labels = {
            "zh": ("个股分析完成", "未完成", "超时", "等待执行位超时", "分析失败", "无有效结果", "大盘上下文未取得（个股独立分析）"),
            "en": ("Stock analysis completed", "Incomplete", "timeout", "execution slot timeout", "analysis failed", "no valid result", "Market context unavailable (stocks analyzed independently)"),
            "ko": ("종목 분석 완료", "미완료", "시간 초과", "실행 대기 시간 초과", "분석 실패", "유효한 결과 없음", "시장 맥락 없음 (개별 종목 독립 분석)"),
        }.get(language, ())
        if not labels:
            return self.text("zh")
        heading, incomplete, timeout, waiting, failed, empty, context = labels
        reasons = {"timeout": timeout, "slot_timeout": waiting, "failed": failed, "empty": empty}
        lines = [f"{heading}：{self.succeeded}/{self.attempted}"]
        if self.failures:
            # Never expose arbitrary exception text, credentials, or markdown from providers.
            entries = [f"{_safe_symbol(code)}（{reasons.get(reason, failed)}）" for code, reason in self.failures]
            lines.append(f"{incomplete}：{', '.join(entries)}")
        if self.missing_market_contexts:
            lines.append(f"{context}：{', '.join(self.missing_market_contexts)}")
        return "\n\n".join(lines)


def _safe_symbol(code: str) -> str:
    return re.sub(r"[^A-Za-z0-9._:-]", "?", str(code))[:64]


class BatchAnalysisResults(list):
    """A compatible results list; failed targets are metadata, not fake rows."""
    coverage: BatchCoverage | None = None


def coverage_text(results, language: str = "zh") -> str:
    coverage = getattr(results, "coverage", None)
    return coverage.text(language) if isinstance(coverage, BatchCoverage) else ""
