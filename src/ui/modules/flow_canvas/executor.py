"""Workflow Canvas 能力编排器。

仅负责参数解析与模块调用顺序，不重复实现底层 DOM/鼠标逻辑。
画布专项动作在 ActionDispatcher 中已统一通过 `check_flow_canvas_prerequisites` 门禁后再进入此处。
"""

from __future__ import annotations

import json
import logging
from dataclasses import fields
from typing import Any, Dict, Optional, Tuple

from playwright.sync_api import Page

from src.ui.modules.flow_canvas.analyzer import analyze_flow_canvas
from src.ui.modules.flow_canvas.connection_primitives import EdgeBaseline, edge_baseline_from_inspection
from src.ui.modules.flow_canvas.connector import connect_flow_nodes_with_trace
from src.ui.modules.flow_canvas.inspector import InspectorConfig, inspect_flow_canvas_structure, resolve_canvas_content_frame
from src.ui.modules.flow_canvas.mover import drag_flow_node, nudge_flow_node
from src.ui.modules.flow_canvas.node_resolver import resolve_flow_node
from src.ui.modules.flow_canvas.verifier import verify_flow_connection

logger = logging.getLogger(__name__)


def _resolve_drag_node_text(extra: Dict[str, Any], value: Any) -> Tuple[str, str]:
    """解析 drag_flow_node 的节点名；返回 (node_text, resolve_source)。"""
    for key in ("node_text", "text", "name", "label"):
        raw = extra.get(key)
        if raw is None:
            continue
        s = str(raw).strip()
        if s:
            return s, f"extra.{key}"
    if value is not None:
        s = str(value).strip()
        if s:
            return s, "value_fallback"
    return "", ""


def inspector_config_from_extra(
    extra: Dict[str, Any],
    defaults: Optional[InspectorConfig] = None,
) -> InspectorConfig:
    """合并 settings 默认配置与 ``extra.flow_canvas_config``（动作级覆盖）。"""
    base = defaults or InspectorConfig()
    raw = (extra or {}).get("flow_canvas_config")
    if not isinstance(raw, dict):
        return base
    allowed = {f.name for f in fields(InspectorConfig)}
    overlay = {k: v for k, v in raw.items() if k in allowed}
    if not overlay:
        return base
    merged = {f.name: getattr(base, f.name) for f in fields(InspectorConfig)}
    merged.update(overlay)
    return InspectorConfig(**merged)


def edge_baseline_from_dict(d: Dict[str, Any]) -> EdgeBaseline:
    """从动作 extra 反序列化 ``EdgeBaseline``。"""
    return EdgeBaseline(
        edge_count=int(d["edge_count"]),
        svg_path_count=int(d["svg_path_count"]),
        edge_samples=list(d.get("edge_samples") or []),
        path_samples=list(d.get("path_samples") or []),
        strict_edge_count=int(d.get("strict_edge_count", 0)),
        strict_edge_samples=list(d.get("strict_edge_samples") or []),
    )


def edge_baseline_to_dict(b: EdgeBaseline) -> Dict[str, Any]:
    return {
        "edge_count": b.edge_count,
        "svg_path_count": b.svg_path_count,
        "edge_samples": b.edge_samples,
        "path_samples": b.path_samples,
        "strict_edge_count": b.strict_edge_count,
        "strict_edge_samples": b.strict_edge_samples,
    }


class WorkflowCanvasExecutor:
    """编排：analyzer / resolver / mover / connector / verifier。"""

    def __init__(
        self,
        page: Page,
        case_state: Optional[Dict[str, Any]] = None,
        config_defaults: Optional[InspectorConfig] = None,
    ):
        self.page = page
        # 与 ActionDispatcher.case_state 共享，用于跨步暂存「连线前基线」等
        self.case_state = case_state if case_state is not None else {}
        self._config_defaults = config_defaults

    def execute(self, act_type: str, extra: Dict[str, Any], value: Any) -> Tuple[bool, str]:
        """执行单条画布动作（调用方已保证门禁通过）。"""
        extra = extra or {}
        cfg = inspector_config_from_extra(extra, self._config_defaults)
        logger.info(
            "FlowCanvas Executor 收到动作 | type=%s | value=%s | cfg=%s",
            act_type,
            (str(value)[:80] if value is not None else None),
            {
                "iframe_name": cfg.iframe_name,
                "node_selector": cfg.node_selector,
                "edge_selector": cfg.edge_selector,
            },
        )

        if act_type == "analyze_flow_canvas":
            return self._do_analyze(cfg)
        if act_type == "find_flow_node":
            return self._do_find(extra, value, cfg)
        if act_type == "drag_flow_node":
            return self._do_drag(extra, value, cfg)
        if act_type == "nudge_flow_node":
            return self._do_nudge(extra, value, cfg)
        if act_type == "connect_flow_nodes":
            return self._do_connect(extra, cfg)
        if act_type == "verify_flow_connection":
            return self._do_verify(extra, cfg)
        return False, f"未知画布动作: {act_type}"

    def _do_analyze(self, cfg: InspectorConfig) -> Tuple[bool, str]:
        """成功：返回 JSON 字符串；失败：由 analyzer 返回不可用文案。"""
        ok, payload = analyze_flow_canvas(self.page, cfg)
        if not ok:
            return False, str(payload)
        if isinstance(payload, dict):
            return True, json.dumps(payload, ensure_ascii=False)
        return True, str(payload)

    def _frame(self, cfg: InspectorConfig):
        return resolve_canvas_content_frame(self.page, cfg)[0]

    def _do_find(self, extra: Dict[str, Any], value: Any, cfg: InspectorConfig) -> Tuple[bool, str]:
        node_text = (extra.get("node_text") or value or "").strip()
        if not node_text:
            return False, "find_flow_node 缺少 node_text（extra.node_text 或 value）"

        frame = self._frame(cfg)
        if not frame:
            return False, "无法获取画布 iframe（内部错误）"

        res = resolve_flow_node(frame, node_text, cfg)
        if not res.found:
            return False, f"未找到节点：{res.debug_text}"
        return (
            True,
            f"已定位节点：match_type={res.match_type}，候选数={res.match_count}，"
            f"canvas_root={res.canvas_root_selector or 'n/a'}（{res.debug_text}）",
        )

    def _do_drag(
        self, extra: Dict[str, Any], value: Any, cfg: InspectorConfig
    ) -> Tuple[bool, str]:
        node_text, resolve_source = _resolve_drag_node_text(extra, value)
        if not node_text:
            return False, (
                "drag_flow_node 缺少 node_text（可填 extra.node_text / text / name / label 之一，或使用 value）"
            )

        try:
            dx = float(extra.get("dx", 0))
            dy = float(extra.get("dy", 0))
        except (TypeError, ValueError):
            return False, "drag_flow_node 的 extra.dx / extra.dy 必须为数字"

        logger.info(
            "FlowCanvas drag 输入参数 | node_text=%s | dx=%s | dy=%s | resolve_source=%s",
            node_text,
            dx,
            dy,
            resolve_source,
        )
        return drag_flow_node(self.page, node_text, dx, dy, config=cfg)

    def _do_nudge(
        self, extra: Dict[str, Any], value: Any, cfg: InspectorConfig
    ) -> Tuple[bool, str]:
        node_text = (extra.get("node_text") or value or "").strip()
        if not node_text:
            return False, "nudge_flow_node 缺少 node_text（extra.node_text 或 value）"

        try:
            dx_steps = int(extra.get("dx_steps", 0))
            dy_steps = int(extra.get("dy_steps", 0))
        except (TypeError, ValueError):
            return False, "nudge_flow_node 的 extra.dx_steps / dy_steps 必须为整数"

        return nudge_flow_node(self.page, node_text, dx_steps, dy_steps, config=cfg)

    def _do_connect(self, extra: Dict[str, Any], cfg: InspectorConfig) -> Tuple[bool, str]:
        src = (extra.get("source_node_text") or "").strip()
        tgt = (extra.get("target_node_text") or "").strip()
        if not src or not tgt:
            return False, "connect_flow_nodes 需要 extra.source_node_text 与 extra.target_node_text"

        inspection = inspect_flow_canvas_structure(self.page, cfg)
        bl = edge_baseline_from_inspection(inspection)
        self.case_state["flow_canvas_last_edge_baseline"] = edge_baseline_to_dict(bl)
        self.case_state["flow_canvas_last_connect_baseline"] = edge_baseline_to_dict(bl)
        logger.info(
            "FlowCanvas connect 前基线已缓存 | edge_count=%s | svg_path_count=%s",
            bl.edge_count,
            bl.svg_path_count,
        )

        ok, msg, trace = connect_flow_nodes_with_trace(self.page, src, tgt, config=cfg)
        self.case_state["flow_canvas_last_connect_trace"] = trace
        if not ok:
            return (
                False,
                f"{msg} | source_resolve_meta={trace.get('source_resolve_meta')} "
                f"| target_resolve_meta={trace.get('target_resolve_meta')} "
                f"| strategy_attempts={trace.get('strategy_attempts')}",
            )
        return ok, msg

    def _do_verify(self, extra: Dict[str, Any], cfg: InspectorConfig) -> Tuple[bool, str]:
        """verify_flow_connection：需要「连线前」基线，优先 extra.edge_baseline，否则 case_state 缓存。"""
        raw_bl = (
            extra.get("edge_baseline")
            or self.case_state.get("flow_canvas_last_edge_baseline")
            or self.case_state.get("flow_canvas_last_connect_baseline")
        )
        if not isinstance(raw_bl, dict):
            return (
                False,
                "verify_flow_connection 缺少 edge_baseline（请在 extra 提供，或先于 connect_flow_nodes 在同用例内执行以写入缓存）",
            )

        try:
            baseline = edge_baseline_from_dict(raw_bl)
        except Exception as exc:
            return False, f"edge_baseline 非法：{exc}"

        frame = self._frame(cfg)
        if not frame:
            return False, "无法获取画布 iframe（内部错误）"

        try:
            wait_ms = int(extra.get("wait_ms", 220))
        except (TypeError, ValueError):
            wait_ms = 220

        exp_src = extra.get("expected_source_node_id")
        exp_tgt = extra.get("expected_target_node_id")
        if isinstance(exp_src, str):
            exp_src = exp_src.strip() or None
        else:
            exp_src = None
        if isinstance(exp_tgt, str):
            exp_tgt = exp_tgt.strip() or None
        else:
            exp_tgt = None

        result = verify_flow_connection(
            baseline,
            frame,
            config=cfg,
            wait_ms=wait_ms,
            page=self.page,
            expected_source_node_id=exp_src,
            expected_target_node_id=exp_tgt,
            require_l4=bool(extra.get("require_l4")),
        )

        passed = bool(result.get("passed"))
        level = result.get("verification_level", "none")
        detail = result.get("detail", "")
        l3 = result.get("l3_status", "")

        msg = (
            f"verification_level={level}，l3_status={l3}，passed={passed}。"
            f"（非 source-target 形式化验证）详情：{detail}"
        )
        return passed, msg


__all__ = [
    "WorkflowCanvasExecutor",
    "edge_baseline_from_dict",
    "edge_baseline_to_dict",
    "inspector_config_from_extra",
]
