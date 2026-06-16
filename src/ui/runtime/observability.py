"""可观测性与调试能力增强：LLM 调用追踪、DOM 快照、失败归因、修复建议"""

from __future__ import annotations

import json
import logging
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)


class ObservabilityCollector:
    """中央收集器：通过 hook 收集 LLM 调用、DOM 快照、截图等数据，不侵入各模块内部。"""

    def __init__(
        self,
        case_dir: Path,
        file_manager: Any,
        trace_llm_calls: bool = True,
        trace_dom_snapshots: bool = True,
        failure_analysis: bool = True,
        repair_suggestions: bool = True,
        selector_cache: Any = None,
        selector_memory: Any = None,
        rule_engine: Any = None,
        structure_learner: Any = None,
    ):
        self._case_dir = case_dir
        self._file_manager = file_manager
        self._trace_llm_calls = trace_llm_calls
        self._trace_dom_snapshots = trace_dom_snapshots
        self._failure_analysis = failure_analysis
        self._repair_suggestions = repair_suggestions
        self._selector_cache = selector_cache
        self._selector_memory = selector_memory
        self._rule_engine = rule_engine
        self._structure_learner = structure_learner
        self._step_traces: List[Dict[str, Any]] = []
        self._current_action: Optional[Dict[str, Any]] = None
        self._llm_call_buffer: List[Dict[str, Any]] = []
        self._dom_snapshot_buffer: List[Dict[str, Any]] = []
        self._screenshot_buffer: List[Dict[str, Any]] = []

    # ── step lifecycle ───────────────────────────────────────────────

    def begin_step(self, step_idx: int, action: Dict[str, Any]) -> None:
        """重置 buffer，存储 action 元数据。"""
        self._llm_call_buffer = []
        self._dom_snapshot_buffer = []
        self._screenshot_buffer = []
        keep_keys = (
            'type', 'intent', 'value', 'selector',
            '_selector_from_cache', '_selector_from_memory',
            '_selector_from_rule_engine', '_selector_from_structure_learner',
            '_selector_from_skill', '_resolve_phase', '_resolver_result',
        )
        self._current_action = {k: action[k] for k in keep_keys if k in action}

    def end_step(self, step_idx: int, result: Any) -> None:
        """构建 step_trace dict 并写入文件。"""
        step_trace: Dict[str, Any] = {
            "step_idx": step_idx,
            "action": self._current_action or {},
            "success": result.get("success", False) if isinstance(result, dict) else False,
            "message": result.get("message", "") if isinstance(result, dict) else str(result),
            "timestamp": result.get("timestamp", "") if isinstance(result, dict) else "",
            "llm_calls": list(self._llm_call_buffer),
            "dom_snapshots": list(self._dom_snapshot_buffer),
            "screenshots": list(self._screenshot_buffer),
            "selector_source": self._extract_selector_source(self._current_action or {}),
        }
        self._step_traces.append(step_trace)
        if hasattr(self._file_manager, "save_step_trace"):
            try:
                self._file_manager.save_step_trace(self._case_dir, step_idx, step_trace)
            except Exception as e:
                logger.warning("保存 step trace 失败: %s", e)
        self._current_action = None

    # ── LLM call tracking ────────────────────────────────────────────

    def on_llm_call(
        self,
        prompt: str,
        system_prompt: str,
        response: str,
        model: Any,
        latency_ms: float,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> None:
        """回调：记录一次 LLM 调用。"""
        if not self._trace_llm_calls:
            return
        entry: Dict[str, Any] = {
            "model": str(model) if model else "",
            "latency_ms": round(latency_ms, 1),
            "prompt_preview": (prompt or "")[:200],
            "system_prompt_preview": (system_prompt or "")[:200],
            "response_preview": (response or "")[:200],
            "metadata": metadata or {},
        }
        # 保存完整 prompt/response 文件并记录相对路径
        prompt_path = self._maybe_save_full_prompt_return_path(prompt, "prompt")
        system_prompt_path = self._maybe_save_full_prompt_return_path(system_prompt, "system_prompt")
        response_path = self._maybe_save_full_prompt_return_path(response, "response")
        if prompt_path:
            entry["prompt_file"] = prompt_path
        if system_prompt_path:
            entry["system_prompt_file"] = system_prompt_path
        if response_path:
            entry["response_file"] = response_path
        self._llm_call_buffer.append(entry)

    def _maybe_save_full_prompt_return_path(self, content: str, prefix: Optional[str]) -> Optional[str]:
        """内容超过 200 字符时保存完整文件到 traces/，返回相对路径。"""
        if not content or len(content) <= 200 or not prefix:
            return None
        step_idx = len(self._step_traces)
        traces_dir = self._case_dir / "traces"
        traces_dir.mkdir(exist_ok=True)
        filename = f"step_{step_idx:03d}_{prefix}.txt"
        path = traces_dir / filename
        try:
            path.write_text(content, encoding="utf-8")
            return f"traces/{filename}"
        except OSError as e:
            logger.warning("保存完整 %s 失败: %s", prefix, e)
            return None

    # ── DOM snapshot ─────────────────────────────────────────────────

    def record_dom_snapshot(
        self,
        semantic_dom: List[Dict[str, Any]],
        page_url: str,
        success: bool,
    ) -> None:
        """记录紧凑 DOM 摘要 + 完整 DOM JSON 文件。"""
        if not self._trace_dom_snapshots:
            return
        node_count = len(semantic_dom) if semantic_dom else 0
        compact = [
            {"role": e.get("role"), "name": str(e.get("name", ""))[:80]}
            for e in (semantic_dom or [])[:50]
        ]
        entry: Dict[str, Any] = {
            "page_url": page_url,
            "node_count": node_count,
            "success": success,
            "compact_preview": compact,
        }
        self._dom_snapshot_buffer.append(entry)
        # 保存完整 DOM JSON
        if semantic_dom:
            step_idx = len(self._step_traces)
            traces_dir = self._case_dir / "traces"
            traces_dir.mkdir(exist_ok=True)
            path = traces_dir / f"step_{step_idx:03d}_dom.json"
            try:
                path.write_text(
                    json.dumps(semantic_dom, ensure_ascii=False, indent=2)[:200_000],
                    encoding="utf-8",
                )
            except OSError as e:
                logger.warning("保存完整 DOM 失败: %s", e)

    # ── screenshot metadata ──────────────────────────────────────────

    def record_screenshot(self, path: Any, step_idx: int, success: bool) -> None:
        """记录截图元数据。"""
        self._screenshot_buffer.append({
            "path": str(path),
            "step_idx": step_idx,
            "success": success,
        })

    # ── finalize ────────────────────────────────────────────────────

    def finalize_case(
        self,
        results: List[Dict[str, Any]],
        process_log: Dict[str, Any],
    ) -> None:
        """运行 FailureAttributor 分析，保存 failure_analysis.json，附加摘要到 process_log。"""
        if self._failure_analysis:
            try:
                analysis = FailureAttributor.analyze(results, self._step_traces)
                if hasattr(self._file_manager, "save_failure_analysis"):
                    self._file_manager.save_failure_analysis(self._case_dir, analysis)
                process_log["failure_analysis"] = analysis
            except Exception as e:
                logger.warning("失败归因分析异常: %s", e, exc_info=True)

        process_log["llm_call_summary"] = self._get_llm_summary()
        process_log["dom_snapshot_summary"] = self._get_dom_summary()
        process_log["selector_strategy_summary"] = self._get_selector_strategy_summary()

    # ── summaries ───────────────────────────────────────────────────

    def _get_llm_summary(self) -> Dict[str, Any]:
        total_calls = sum(len(t.get("llm_calls", [])) for t in self._step_traces)
        per_step: Dict[int, int] = {}
        for t in self._step_traces:
            idx = t.get("step_idx", 0)
            per_step[idx] = len(t.get("llm_calls", []))
        return {"total_calls": total_calls, "calls_per_step": per_step}

    def _get_dom_summary(self) -> Dict[int, Dict[str, Any]]:
        summary: Dict[int, Dict[str, Any]] = {}
        for t in self._step_traces:
            snaps = t.get("dom_snapshots", [])
            if snaps:
                last = snaps[-1]
                summary[t.get("step_idx", 0)] = {
                    "node_count": last.get("node_count", 0),
                    "page_url": last.get("page_url", ""),
                }
        return summary

    def _get_selector_strategy_summary(self) -> Dict[str, Any]:
        from collections import Counter
        sources = [t.get("selector_source", "unknown") for t in self._step_traces]
        counter = Counter(sources)
        total = len(sources) or 1
        return {
            "distribution": dict(counter),
            "hit_rates": {k: round(v / total * 100, 1) for k, v in counter.items()},
        }

    def get_hit_rate_summary(self) -> Dict[str, Any]:
        """汇总所有选择器模块的命中率指标（供 ui_test_agent 最终报告调用）。"""
        summary: Dict[str, Any] = {}
        # 各模块原始统计
        for name, mod in [
            ("selector_cache", self._selector_cache),
            ("selector_memory", self._selector_memory),
            ("intent_rule_engine", self._rule_engine),
            ("page_structure_learner", self._structure_learner),
        ]:
            if mod is not None and hasattr(mod, "stats"):
                summary[name] = mod.stats
        # 整体三级查找链汇总
        total_lookups = sum(s.get("lookups", 0) for s in summary.values()) or 1
        total_hits = sum(
            s.get("hits", 0) + s.get("exact_hits", 0) + s.get("similar_hits", 0)
            for s in summary.values()
        )
        # 任何非 LLM 来源就算「非 LLM 命中」
        non_llm_steps = sum(
            1 for t in self._step_traces if t.get("selector_source", "llm") != "llm"
        )
        summary["overall"] = {
            "total_steps": len(self._step_traces),
            "non_llm_steps": non_llm_steps,
            "non_llm_rate": round(non_llm_steps / (len(self._step_traces) or 1) * 100, 1),
            "total_module_lookups": total_lookups,
            "total_module_hits": total_hits,
            "overall_module_hit_rate": round(total_hits / total_lookups * 100, 1),
        }
        return summary

    @staticmethod
    def _extract_selector_source(action: Dict[str, Any]) -> str:
        """从 action 字段推断选择器来源。"""
        source_keys = (
            '_selector_from_cache', '_selector_from_memory',
            '_selector_from_rule_engine', '_selector_from_structure_learner',
            '_selector_from_skill',
        )
        for key in source_keys:
            if action.get(key):
                return key.replace("_selector_from_", "")
        resolver_result = action.get("_resolver_result")
        if isinstance(resolver_result, dict) and resolver_result.get("recommended_selector"):
            return "skill"
        if action.get("_resolve_phase") == "fallback_rules_click":
            return "rule_engine"
        return "llm"


class FailureAttributor:
    """失败归因 + 修复建议"""

    SELECTOR_STALE = "selector_stale"
    LLM_MISJUDGMENT = "llm_misjudgment"
    ELEMENT_NOT_APPEARING = "element_not_appearing"
    PAGE_NAVIGATION = "page_navigation"
    VALUE_VALIDATION = "value_validation"
    DISPATCH_ERROR = "dispatch_error"
    ASSERTION_FAILURE = "assertion_failure"
    UNKNOWN = "unknown"

    @classmethod
    def analyze(
        cls,
        results: List[Dict[str, Any]],
        step_traces: List[Dict[str, Any]],
    ) -> Dict[str, Any]:
        """迭代失败步骤，分类 + 建议，返回汇总。"""
        failures = [r for r in results if not r.get("success", False)]
        analyzed: List[Dict[str, Any]] = []
        for r in failures:
            trace = cls._find_trace(r, step_traces)
            classification = cls.classify_failure(r, trace)
            suggestion = cls.suggest_repair(classification, r, trace) if trace else ""
            analyzed.append({
                "step": r.get("step", ""),
                "intent": r.get("action", {}).get("intent", ""),
                "classification": classification,
                "suggestion": suggestion,
                "message": r.get("message", ""),
                "post_step_retries": r.get("post_step_retries", []),
            })
        return {
            "total_failures": len(failures),
            "failures": analyzed,
            "analyzed_at": time.time(),
        }

    @classmethod
    def _find_trace(
        cls,
        step_result: Dict[str, Any],
        step_traces: List[Dict[str, Any]],
    ) -> Optional[Dict[str, Any]]:
        """匹配 step_result 到其 trace。"""
        for t in step_traces:
            if (t.get("step_idx") == step_result.get("step_idx")
                    or t.get("action", {}).get("intent") == step_result.get("action", {}).get("intent")):
                return t
        return None

    @classmethod
    def classify_failure(
        cls,
        step_result: Dict[str, Any],
        step_trace: Optional[Dict[str, Any]],
    ) -> str:
        """8 路分类逻辑。"""
        action = step_result.get("action", {})
        message = (step_result.get("message", "") or "").lower()

        # 1. 断言失败
        if str(action.get("type", "")).lower() == "assert_text":
            return cls.ASSERTION_FAILURE

        # 2. 超时 / 等待
        if "timeout" in message or "waiting for" in message:
            return cls.DISPATCH_ERROR

        # 3. 元素已分离
        if "detached" in message or "not attached" in message:
            return cls.SELECTOR_STALE

        # 4. post_verify 重试后判断
        retries = step_result.get("post_step_retries", [])
        if retries:
            last = retries[-1] if retries else {}
            if last.get("dispatch_ok") and not last.get("post_verify_ok"):
                focus = last.get("retry_focus", "")
                if focus == "value":
                    return cls.VALUE_VALIDATION
                if focus in ("selector", "both"):
                    return cls.LLM_MISJUDGMENT

        # 5. DOM 快照检查页面导航
        if step_trace:
            dom_snaps = step_trace.get("dom_snapshots", [])
            if dom_snaps:
                last_snap = dom_snaps[-1]
                if not last_snap.get("success", True) and last_snap.get("node_count", -1) == 0:
                    return cls.PAGE_NAVIGATION

        # 6. 元素未找到
        if "no element" in message or "not found" in message or "no matching" in message:
            return cls.ELEMENT_NOT_APPEARING

        return cls.UNKNOWN

    @classmethod
    def suggest_repair(
        cls,
        classification: str,
        step_result: Dict[str, Any],
        step_trace: Optional[Dict[str, Any]],
    ) -> str:
        """映射分类到中文修复建议。"""
        suggestions = {
            cls.SELECTOR_STALE: "清除 selector cache; 增加显式 wait; 改用 XPath anchor 定位",
            cls.LLM_MISJUDGMENT: "增加更具体的描述词; 更新 SKILL.md 的 click_target 模板; 增加 post_verify 重试次数",
            cls.ELEMENT_NOT_APPEARING: "增加 wait 等待元素; 检查前置步骤; 增加 DOM stable 等待超时",
            cls.PAGE_NAVIGATION: "增加 URL 断言; 检查前一步是否触发意外跳转; 增加 wait_for_url",
            cls.VALUE_VALIDATION: "检查字段格式约束; 增加值预处理步骤; 检查字符限制",
            cls.DISPATCH_ERROR: "增加 Playwright 超时; 检查网络稳定性; 为瞬态元素增加 scroll/hover 策略",
            cls.ASSERTION_FAILURE: "增加 wait 等待; 检查模糊匹配; 检查 iframe/弹窗",
            cls.UNKNOWN: "人工复核; 查看 traces/ 下完整 DOM 快照和截图",
        }
        return suggestions.get(classification, suggestions[cls.UNKNOWN])
