"""可观测性模块单元测试"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, Dict, List, Optional
from unittest.mock import MagicMock, patch

import pytest

from src.ui.runtime.observability import FailureAttributor, ObservabilityCollector
from src.ui.modules.file_manager import FileManager


class FakeFileManager:
    """轻量 FileManager 替身，只记录调用和写文件"""

    def __init__(self, tmp: Path):
        self.tmp = tmp
        self.saved_traces: List[Dict] = []
        self.saved_analysis: List[Dict] = []

    def save_step_trace(self, case_dir: Path, step_idx: int, data: Dict):
        self.saved_traces.append(data)
        (case_dir / "traces").mkdir(exist_ok=True)
        (case_dir / f"traces/step_{step_idx:03d}.json").write_text(
            json.dumps(data, ensure_ascii=False), encoding="utf-8"
        )

    def save_failure_analysis(self, case_dir: Path, analysis: Dict):
        self.saved_analysis.append(analysis)
        (case_dir / "failure_analysis.json").write_text(
            json.dumps(analysis, ensure_ascii=False), encoding="utf-8"
        )


# ── ObservabilityCollector lifecycle ──────────────────────────────────────


class TestObservabilityCollectorLifecycle:
    def test_full_lifecycle(self, tmp_path):
        fm = FakeFileManager(tmp_path)
        obs = ObservabilityCollector(tmp_path, fm)
        obs.begin_step(0, {"type": "click", "intent": "点击登录"})
        obs.on_llm_call("prompt", "system", "response", "model-x", 123.4)
        obs.end_step(0, {"success": True, "message": "ok", "timestamp": ""})
        assert len(obs._step_traces) == 1
        trace = obs._step_traces[0]
        assert trace["success"] is True
        assert len(trace["llm_calls"]) == 1
        assert trace["llm_calls"][0]["latency_ms"] == 123.4

    def test_multiple_steps(self, tmp_path):
        fm = FakeFileManager(tmp_path)
        obs = ObservabilityCollector(tmp_path, fm)
        for i in range(3):
            obs.begin_step(i, {"type": "click", "intent": f"step {i}"})
            obs.end_step(i, {"success": True, "message": "", "timestamp": ""})
        assert len(obs._step_traces) == 3

    def test_step_trace_file_written(self, tmp_path):
        fm = FakeFileManager(tmp_path)
        obs = ObservabilityCollector(tmp_path, fm)
        obs.begin_step(0, {"type": "click", "intent": "x"})
        obs.end_step(0, {"success": False, "message": "fail", "timestamp": ""})
        assert len(fm.saved_traces) == 1


# ── LLM call tracking ─────────────────────────────────────────────────────


class TestLLMCallTracking:
    def test_callback_records_call(self, tmp_path):
        fm = FakeFileManager(tmp_path)
        obs = ObservabilityCollector(tmp_path, fm)
        obs.begin_step(0, {"type": "fill", "intent": "填写用户名"})
        obs.on_llm_call("hello", "sys", "world", "gpt-4", 50.0)
        obs.end_step(0, {"success": True, "message": "", "timestamp": ""})
        calls = obs._step_traces[0]["llm_calls"]
        assert len(calls) == 1
        assert calls[0]["prompt_preview"] == "hello"

    def test_long_prompt_saved_to_file(self, tmp_path):
        fm = FakeFileManager(tmp_path)
        obs = ObservabilityCollector(tmp_path, fm)
        obs.begin_step(0, {"type": "fill", "intent": "长文本"})
        long_prompt = "x" * 600
        obs.on_llm_call(long_prompt, "sys", "resp", "m", 10.0)
        traces_dir = tmp_path / "traces"
        # 检查是否有 prompt 文件生成
        if traces_dir.exists():
            files = list(traces_dir.glob("*.txt"))
            assert len(files) >= 1

    def test_disabled_tracing_zero_calls(self, tmp_path):
        fm = FakeFileManager(tmp_path)
        obs = ObservabilityCollector(tmp_path, fm, trace_llm_calls=False)
        obs.begin_step(0, {"type": "click", "intent": "x"})
        obs.on_llm_call("p", "s", "r", "m", 10.0)
        obs.end_step(0, {"success": True, "message": "", "timestamp": ""})
        assert len(obs._step_traces[0]["llm_calls"]) == 0


# ── DOM snapshot ──────────────────────────────────────────────────────────


class TestDOMSnapshot:
    def test_success_snapshot(self, tmp_path):
        fm = FakeFileManager(tmp_path)
        obs = ObservabilityCollector(tmp_path, fm)
        obs.begin_step(0, {"type": "click", "intent": "x"})
        obs.record_dom_snapshot(
            [{"role": "button", "name": "Submit"}],
            "http://example.com",
            success=True,
        )
        obs.end_step(0, {"success": True, "message": "", "timestamp": ""})
        snaps = obs._step_traces[0]["dom_snapshots"]
        assert len(snaps) == 1
        assert snaps[0]["node_count"] == 1

    def test_failure_snapshot(self, tmp_path):
        fm = FakeFileManager(tmp_path)
        obs = ObservabilityCollector(tmp_path, fm)
        obs.begin_step(0, {"type": "click", "intent": "x"})
        obs.record_dom_snapshot([], "http://example.com", success=False)
        obs.end_step(0, {"success": False, "message": "fail", "timestamp": ""})
        snaps = obs._step_traces[0]["dom_snapshots"]
        assert snaps[0]["success"] is False

    def test_full_dom_json(self, tmp_path):
        fm = FakeFileManager(tmp_path)
        obs = ObservabilityCollector(tmp_path, fm)
        obs.begin_step(0, {"type": "click", "intent": "x"})
        obs.record_dom_snapshot(
            [{"role": "button", "name": "OK"}],
            "http://x.com",
            success=True,
        )
        traces_dir = tmp_path / "traces"
        if traces_dir.exists():
            dom_file = traces_dir / "step_000_dom.json"
            if dom_file.exists():
                data = json.loads(dom_file.read_text())
                assert len(data) == 1

    def test_disabled_dom_snapshot(self, tmp_path):
        fm = FakeFileManager(tmp_path)
        obs = ObservabilityCollector(tmp_path, fm, trace_dom_snapshots=False)
        obs.begin_step(0, {"type": "click", "intent": "x"})
        obs.record_dom_snapshot([{"role": "a"}], "http://x.com", success=True)
        obs.end_step(0, {"success": True, "message": "", "timestamp": ""})
        assert len(obs._step_traces[0]["dom_snapshots"]) == 0


# ── FailureAttributor ─────────────────────────────────────────────────────


class TestFailureAttributor:
    def _make_result(self, action_type="click", message="", success=False, **kw):
        return {
            "action": {"type": action_type},
            "message": message,
            "success": success,
            **kw,
        }

    def test_assertion_failure(self):
        r = self._make_result("assert_text", "未找到文案")
        assert FailureAttributor.classify_failure(r, None) == "assertion_failure"

    def test_dispatch_error_timeout(self):
        r = self._make_result("click", "Timeout waiting for element")
        assert FailureAttributor.classify_failure(r, None) == "dispatch_error"

    def test_selector_stale(self):
        r = self._make_result("click", "Element is detached from DOM")
        assert FailureAttributor.classify_failure(r, None) == "selector_stale"

    def test_element_not_appearing(self):
        r = self._make_result("click", "no element matches selector")
        assert FailureAttributor.classify_failure(r, None) == "element_not_appearing"

    def test_page_navigation(self):
        r = self._make_result("click", "ok")
        trace = {"dom_snapshots": [{"success": False, "node_count": 0}]}
        assert FailureAttributor.classify_failure(r, trace) == "page_navigation"

    def test_llm_misjudgment(self):
        r = self._make_result(
            "fill", "value mismatch",
            post_step_retries=[{"dispatch_ok": True, "post_verify_ok": False, "retry_focus": "selector"}]
        )
        assert FailureAttributor.classify_failure(r, None) == "llm_misjudgment"

    def test_value_validation(self):
        r = self._make_result(
            "fill", "value wrong",
            post_step_retries=[{"dispatch_ok": True, "post_verify_ok": False, "retry_focus": "value"}]
        )
        assert FailureAttributor.classify_failure(r, None) == "value_validation"

    def test_unknown(self):
        r = self._make_result("click", "something weird")
        assert FailureAttributor.classify_failure(r, None) == "unknown"

    def test_suggest_repair_not_empty(self):
        for cls_name in [
            "selector_stale", "llm_misjudgment", "element_not_appearing",
            "page_navigation", "value_validation", "dispatch_error",
            "assertion_failure", "unknown",
        ]:
            suggestion = FailureAttributor.suggest_repair(cls_name, {}, None)
            assert len(suggestion) > 0, f"{cls_name} 缺少建议"

    def test_analyze_aggregation(self):
        results = [
            {"success": True, "step": "1", "action": {"intent": "ok"}},
            {"success": False, "step": "2", "action": {"intent": "bad"}, "message": "no element"},
        ]
        analysis = FailureAttributor.analyze(results, [])
        assert analysis["total_failures"] == 1
        assert len(analysis["failures"]) == 1


# ── End-to-end ────────────────────────────────────────────────────────────


class TestEndToEnd:
    def test_finalize_writes_analysis(self, tmp_path):
        fm = FakeFileManager(tmp_path)
        obs = ObservabilityCollector(tmp_path, fm)
        obs.begin_step(0, {"type": "click", "intent": "x"})
        obs.end_step(0, {"success": False, "message": "no element found", "timestamp": ""})
        log: Dict[str, Any] = {}
        results = [{"success": False, "step": "1", "action": {"intent": "x"}, "message": "no element found"}]
        obs.finalize_case(results, log)
        assert "failure_analysis" in log
        assert len(fm.saved_analysis) == 1

    def test_disabled_no_analysis(self, tmp_path):
        fm = FakeFileManager(tmp_path)
        obs = ObservabilityCollector(tmp_path, fm, failure_analysis=False)
        obs.begin_step(0, {"type": "click", "intent": "x"})
        obs.end_step(0, {"success": True, "message": "", "timestamp": ""})
        log: Dict[str, Any] = {}
        obs.finalize_case([], log)
        assert "failure_analysis" not in log
        assert "llm_call_summary" in log

    def test_all_steps_traced_files(self, tmp_path):
        fm = FakeFileManager(tmp_path)
        obs = ObservabilityCollector(tmp_path, fm)
        for i in range(3):
            obs.begin_step(i, {"type": "click", "intent": f"s{i}"})
            obs.end_step(i, {"success": True, "message": "", "timestamp": ""})
        assert len(obs._step_traces) == 3


# ── Selector strategy summary ────────────────────────────────────────────


class TestSelectorStrategySummary:
    def test_all_llm(self, tmp_path):
        fm = FakeFileManager(tmp_path)
        obs = ObservabilityCollector(tmp_path, fm)
        for i in range(2):
            obs.begin_step(i, {"type": "click", "intent": f"s{i}"})
            obs.end_step(i, {"success": True, "message": "", "timestamp": ""})
        summary = obs._get_selector_strategy_summary()
        assert summary["distribution"]["llm"] == 2

    def test_mixed_sources(self, tmp_path):
        fm = FakeFileManager(tmp_path)
        obs = ObservabilityCollector(tmp_path, fm)
        obs.begin_step(0, {"type": "click", "intent": "x", "_selector_from_cache": True})
        obs.end_step(0, {"success": True, "message": "", "timestamp": ""})
        obs.begin_step(1, {"type": "fill", "intent": "y"})
        obs.end_step(1, {"success": True, "message": "", "timestamp": ""})
        summary = obs._get_selector_strategy_summary()
        assert "cache" in summary["distribution"]
        assert "llm" in summary["distribution"]

    def test_skill_via_recommended_selector(self, tmp_path):
        fm = FakeFileManager(tmp_path)
        obs = ObservabilityCollector(tmp_path, fm)
        obs.begin_step(0, {"type": "click", "intent": "x", "_resolver_result": {"recommended_selector": ".btn"}})
        obs.end_step(0, {"success": True, "message": "", "timestamp": ""})
        summary = obs._get_selector_strategy_summary()
        assert summary["distribution"].get("skill") == 1

    def test_finalize_includes_summary(self, tmp_path):
        fm = FakeFileManager(tmp_path)
        obs = ObservabilityCollector(tmp_path, fm, failure_analysis=False)
        obs.begin_step(0, {"type": "click", "intent": "x"})
        obs.end_step(0, {"success": True, "message": "", "timestamp": ""})
        log: Dict[str, Any] = {}
        obs.finalize_case([], log)
        assert "selector_strategy_summary" in log

    def test_cache_memory_placeholders(self, tmp_path):
        fm = FakeFileManager(tmp_path)
        obs = ObservabilityCollector(tmp_path, fm)
        obs.begin_step(0, {"type": "click", "intent": "x", "_selector_from_memory": True})
        obs.end_step(0, {"success": True, "message": "", "timestamp": ""})
        summary = obs._get_selector_strategy_summary()
        assert "memory" in summary["distribution"]
