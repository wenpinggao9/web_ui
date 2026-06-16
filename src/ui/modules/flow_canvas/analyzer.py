"""Flow Canvas 只读能力分析器（严格门禁版）。

在 `check_flow_canvas_prerequisites` 通过的前提下，基于 Inspector 的选择器与 DOM 观测，
输出画布能力、可尝试策略、风险与置信度粗估计。

本模块不执行拖拽、连线、验证等业务动作。
"""

from __future__ import annotations

from typing import List, Literal, Optional, Tuple, TypedDict, Union

from playwright.sync_api import Frame, Page

from src.ui.modules.flow_canvas.guard import (
    build_flow_canvas_unavailable_message,
    check_flow_canvas_prerequisites,
)
from src.ui.modules.flow_canvas.inspector import InspectorConfig, resolve_canvas_content_frame

ConfidenceLevel = Literal["high", "medium", "low"]


class FlowCanvasAnalysis(TypedDict):
    """严格门禁通过后的结构化分析结果（可 JSON 序列化）。"""

    iframe_ok: bool
    canvas_root_ok: bool
    vue_flow_node_count: int
    can_drag_nodes: bool
    can_attempt_connection: bool
    connection_strategies_available: List[str]
    connection_confidence: ConfidenceLevel
    verification_confidence: ConfidenceLevel
    risk_level: ConfidenceLevel
    detail: str


def analyze_flow_canvas(
    page: Page,
    config: Optional[InspectorConfig] = None,
) -> Tuple[bool, Union[str, FlowCanvasAnalysis]]:
    """分析当前页工作流画布能力（只读）。

    语义：
    - 门禁不通过：固定返回 ``(False, "[flow_canvas_mode_unavailable] <reason>")``，不返回分析 JSON。
    - 门禁通过：返回 ``(True, FlowCanvasAnalysis)``。

    后续可由 `WorkflowCanvasExecutor` 直接调用；不包含任何 Playwright 交互型业务动作。
    """
    cfg = config or InspectorConfig()
    gr = check_flow_canvas_prerequisites(page, cfg)
    if not gr["ok"]:
        return False, build_flow_canvas_unavailable_message(gr["reason"])

    frame, _ = resolve_canvas_content_frame(page, cfg)
    if not frame:
        # 与门禁一致，理论上不应发生；防御性分支
        return False, build_flow_canvas_unavailable_message("no_iframe")

    node_count = gr["node_count"]
    handle_count = frame.locator(cfg.handle_selector).count()
    edge_count = frame.locator(cfg.edge_selector).count()
    svg_path_count = frame.locator(cfg.svg_path_selector).count()

    canvas_root_ok = gr["canvas_root_ok"]
    iframe_ok = gr["iframe_ok"]

    can_drag_nodes = bool(canvas_root_ok and node_count >= 1)
    can_attempt_connection = bool(canvas_root_ok and node_count >= 2)

    strategies = _connection_strategies(handle_count, node_count)
    conn_conf = _connection_confidence(handle_count, frame)
    verif_conf = _verification_confidence(edge_count, svg_path_count)
    risk = _risk_level(
        node_count=node_count,
        handle_count=handle_count,
        edge_count=edge_count,
        connection_confidence=conn_conf,
        verification_confidence=verif_conf,
    )
    detail = _build_detail(
        handle_count=handle_count,
        edge_count=edge_count,
        svg_path_count=svg_path_count,
        strategies=strategies,
        connection_confidence=conn_conf,
        verification_confidence=verif_conf,
        risk_level=risk,
    )

    analysis: FlowCanvasAnalysis = {
        "iframe_ok": iframe_ok,
        "canvas_root_ok": canvas_root_ok,
        "vue_flow_node_count": node_count,
        "can_drag_nodes": can_drag_nodes,
        "can_attempt_connection": can_attempt_connection,
        "connection_strategies_available": strategies,
        "connection_confidence": conn_conf,
        "verification_confidence": verif_conf,
        "risk_level": risk,
        "detail": detail,
    }
    return True, analysis


def _connection_strategies(handle_count: int, node_count: int) -> List[str]:
    """根据 DOM 结构列出可尝试的连线策略（不保证成功）。"""
    if node_count < 2:
        return []
    if handle_count > 0:
        # 有 Handle 时优先 handle 拖拽；仍保留节点/边区域拖拽作为次选尝试
        return ["handle_drag", "node_edge_drag"]
    return ["node_edge_drag"]


def _first_handle_has_stable_direction(frame: Frame) -> bool:
    """检测首个 handle 是否具有较稳定的方向/角色线索（Vue Flow 常见 data-handlepos 等）。"""
    return bool(
        frame.evaluate(
            """() => {
                const h = document.querySelector('.vue-flow__handle');
                if (!h) return false;
                if (h.getAttribute('data-handlepos')) return true;
                if (h.getAttribute('data-id')) return true;
                const c = (h.className || '').toString().toLowerCase();
                if (c.includes('source') || c.includes('target')) return true;
                return false;
            }"""
        )
    )


def _connection_confidence(handle_count: int, frame: Frame) -> ConfidenceLevel:
    """连线可行性置信度（结构侧粗估计，非业务保证）。"""
    if handle_count <= 0:
        return "low"
    if handle_count > 0 and _first_handle_has_stable_direction(frame):
        return "high"
    return "medium"


def _verification_confidence(edge_count: int, svg_path_count: int) -> ConfidenceLevel:
    """验证置信度：与 L1/L2/L3 粗对齐；当前阶段默认不出现 high。

    - low：主要只能依赖边数量 / 粗略 DOM（L1/L2 层面）
    - medium：边与 path 在 DOM 上可稳定观测，有利于 L2
    - high：仅当已确认 source-target 与边可映射（本阶段不宣称）
    """
    if edge_count > 0 and svg_path_count > 0:
        return "medium"
    return "low"


def _risk_level(
    node_count: int,
    handle_count: int,
    edge_count: int,
    connection_confidence: ConfidenceLevel,
    verification_confidence: ConfidenceLevel,
) -> ConfidenceLevel:
    """综合风险：handle 缺失、边不可见、节点过少、结构弱均抬高风险。"""
    score = 0
    if handle_count == 0 and node_count >= 2:
        score += 3
    elif handle_count == 0:
        score += 2
    if node_count < 2:
        score += 1
    if edge_count == 0:
        score += 1
    if connection_confidence == "low":
        score += 2
    elif connection_confidence == "medium":
        score += 1
    if verification_confidence == "low":
        score += 1

    if score >= 5:
        return "high"
    if score >= 2:
        return "medium"
    return "low"


def _build_detail(
    handle_count: int,
    edge_count: int,
    svg_path_count: int,
    strategies: List[str],
    connection_confidence: ConfidenceLevel,
    verification_confidence: ConfidenceLevel,
    risk_level: ConfidenceLevel,
) -> str:
    if risk_level == "low":
        return "ok"
    parts: List[str] = []
    if handle_count == 0:
        parts.append("未检测到 .vue-flow__handle，连线策略脆弱")
    if edge_count == 0 and svg_path_count == 0:
        parts.append("当前无可观测边或 SVG path，验证侧偏弱")
    parts.append(
        f"连线置信={connection_confidence}, 验证置信={verification_confidence}, 风险={risk_level}, 策略={strategies}"
    )
    return "；".join(parts)


__all__ = ["FlowCanvasAnalysis", "analyze_flow_canvas", "ConfidenceLevel"]
