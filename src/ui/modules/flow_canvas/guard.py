"""Flow Canvas 运行时统一门禁（严格版）。

所有画布专项动作在执行前应调用 `check_flow_canvas_prerequisites`，
不满足条件时不得执行业务逻辑，并应使用 `build_flow_canvas_unavailable_message` 返回统一文案。

本模块不执行任何画布业务动作（拖拽、连线等）。
"""

from __future__ import annotations

from typing import Literal, Optional, TypedDict

from playwright.sync_api import Page

from src.ui.modules.flow_canvas.inspector import (
    InspectorConfig,
    inspect_flow_canvas_structure,
    resolve_canvas_content_frame,
)
from src.ui.modules.flow_canvas.root_resolver import resolve_canvas_root

# 严格门禁失败时的标准化 reason（与采集器 iframe_reason / 门禁逻辑对齐）
GuardFailureReason = Literal[
    "no_iframe",
    "iframe_cross_origin",
    "loading_not_ready",
    "not_in_edit_mode",
    "no_canvas_root",
    "no_vue_flow_nodes",
]

GuardReason = Literal["ok"] | GuardFailureReason


class GuardResult(TypedDict):
    """`check_flow_canvas_prerequisites` 的返回结构（可被序列化为 JSON）。"""

    ok: bool
    reason: GuardReason
    iframe_ok: bool
    canvas_root_ok: bool
    node_count: int
    canvas_root_selector: str
    root_kind: str
    root_confidence: str
    source_handle_count: int
    target_handle_count: int
    connect_operable_ok: bool


def build_flow_canvas_unavailable_message(reason: GuardFailureReason) -> str:
    """生成统一的「画布模式不可用」文案，供 executor / dispatcher 等复用。

    Args:
        reason: 必须为失败枚举之一，不可传 ``ok``。

    Returns:
        形如 ``[flow_canvas_mode_unavailable] no_iframe`` 的固定前缀字符串。
    """
    return f"[flow_canvas_mode_unavailable] {reason}"


def check_flow_canvas_prerequisites(
    page: Page,
    config: Optional[InspectorConfig] = None,
    action_type: Optional[str] = None,
) -> GuardResult:
    """严格前置条件检查：当前页是否处于可执行 Flow Canvas 模式。

    必须**同时**满足：
    1. 存在画布 iframe（默认 ``iframe[name="canvas-iframe"]``，可通过配置覆盖）；
    2. ``content_frame()`` 可访问（非同源则不可自动化）；
    3. 基于 inspection + root_resolver 能解析出规范画布根容器；
    4. iframe 内至少存在 1 个 ``.vue-flow__node``。
    """
    cfg = config or InspectorConfig()

    frame, iframe_reason = resolve_canvas_content_frame(page, cfg)
    iframe_ok = iframe_reason == "ok"

    if not iframe_ok:
        # no_iframe / iframe_cross_origin：无法进入 iframe 文档
        fail_reason: GuardFailureReason
        if iframe_reason == "iframe_cross_origin":
            fail_reason = "iframe_cross_origin"
        else:
            fail_reason = "no_iframe"
        return {
            "ok": False,
            "reason": fail_reason,
            "iframe_ok": False,
            "canvas_root_ok": False,
            "node_count": 0,
            "canvas_root_selector": "",
            "root_kind": "unknown",
            "root_confidence": "low",
            "source_handle_count": 0,
            "target_handle_count": 0,
            "connect_operable_ok": False,
        }

    inspection = inspect_flow_canvas_structure(page, cfg)
    mode = inspection.get("editor_mode_guess")
    if mode == "loading_mode":
        return {
            "ok": False,
            "reason": "loading_not_ready",
            "iframe_ok": True,
            "canvas_root_ok": False,
            "node_count": 0,
            "canvas_root_selector": "",
            "root_kind": "unknown",
            "root_confidence": "low",
            "source_handle_count": 0,
            "target_handle_count": 0,
            "connect_operable_ok": False,
        }
    if mode == "view_mode":
        return {
            "ok": False,
            "reason": "not_in_edit_mode",
            "iframe_ok": True,
            "canvas_root_ok": False,
            "node_count": 0,
            "canvas_root_selector": "",
            "root_kind": "unknown",
            "root_confidence": "low",
            "source_handle_count": 0,
            "target_handle_count": 0,
            "connect_operable_ok": False,
        }

    root = resolve_canvas_root(frame, inspection)
    node_count = int(inspection.get("node_count", 0))
    source_handle_count = 0
    target_handle_count = 0
    for h in inspection.get("handle_samples", []) or []:
        role_guess = str(h.get("role_guess") or "").lower()
        if role_guess == "source":
            source_handle_count += 1
        elif role_guess == "target":
            target_handle_count += 1
    connect_operable_ok = (
        mode == "edit_mode"
        and node_count >= 2
        and source_handle_count >= 1
        and target_handle_count >= 1
    )

    # connect_flow_nodes 的“最小可操作门禁”
    if (
        action_type == "connect_flow_nodes"
        and connect_operable_ok
    ):
        selector = root.root_selector if root.found else ".vue-flow"
        return {
            "ok": True,
            "reason": "ok",
            "iframe_ok": True,
            "canvas_root_ok": True,
            "node_count": node_count,
            "canvas_root_selector": selector,
            "root_kind": root.root_kind if root.found else "vue_flow_root",
            "root_confidence": root.confidence if root.found else "medium",
            "source_handle_count": source_handle_count,
            "target_handle_count": target_handle_count,
            "connect_operable_ok": True,
        }

    if not root.found:
        return {
            "ok": False,
            "reason": "no_canvas_root",
            "iframe_ok": True,
            "canvas_root_ok": False,
            "node_count": node_count,
            "canvas_root_selector": "",
            "root_kind": "unknown",
            "root_confidence": "low",
            "source_handle_count": source_handle_count,
            "target_handle_count": target_handle_count,
            "connect_operable_ok": connect_operable_ok,
        }

    if node_count < 1:
        return {
            "ok": False,
            "reason": "no_vue_flow_nodes",
            "iframe_ok": True,
            "canvas_root_ok": True,
            "node_count": 0,
            "canvas_root_selector": root.root_selector,
            "root_kind": root.root_kind,
            "root_confidence": root.confidence,
            "source_handle_count": source_handle_count,
            "target_handle_count": target_handle_count,
            "connect_operable_ok": connect_operable_ok,
        }

    return {
        "ok": True,
        "reason": "ok",
        "iframe_ok": True,
        "canvas_root_ok": True,
        "node_count": node_count,
        "canvas_root_selector": root.root_selector,
        "root_kind": root.root_kind,
        "root_confidence": root.confidence,
        "source_handle_count": source_handle_count,
        "target_handle_count": target_handle_count,
        "connect_operable_ok": connect_operable_ok,
    }


class ProbeResult(TypedDict):
    """宽松探测结果：仅供开发/运维/调试，**不能**作为画布动作的默认门禁。"""

    iframe_ok: bool
    iframe_reason: str
    canvas_root_ok: bool
    canvas_root_selector: str
    node_count: int
    relaxed_context_ok: bool
    note: str


def probe_flow_canvas(page: Page, config: Optional[InspectorConfig] = None) -> ProbeResult:
    """宽松探测：仅判断 iframe 是否可进入、是否命中工作流根容器及节点数量。

    - **不**要求存在 ``.vue-flow__node``；
    - ``relaxed_context_ok`` 仅表示：已进入画布 iframe 且命中工作流根容器；
    - 业务动作前仍必须调用 `check_flow_canvas_prerequisites`。
    """
    cfg = config or InspectorConfig()
    frame, iframe_reason = resolve_canvas_content_frame(page, cfg)
    iframe_ok = iframe_reason == "ok"

    if not frame:
        return {
            "iframe_ok": False,
            "iframe_reason": iframe_reason,
            "canvas_root_ok": False,
            "canvas_root_selector": "",
            "node_count": 0,
            "relaxed_context_ok": False,
            "note": "宽松探测：iframe 不可用；不可替代严格门禁。",
        }

    inspection = inspect_flow_canvas_structure(page, cfg)
    root = resolve_canvas_root(frame, inspection)
    canvas_root_ok = root.found
    canvas_root_selector = root.root_selector if root.found else ""
    node_count = int(inspection.get("node_count", 0))
    relaxed_context_ok = canvas_root_ok

    return {
        "iframe_ok": True,
        "iframe_reason": "ok",
        "canvas_root_ok": canvas_root_ok,
        "canvas_root_selector": canvas_root_selector,
        "node_count": node_count,
        "relaxed_context_ok": relaxed_context_ok,
        "note": "宽松探测：不校验 Vue Flow 节点；画布动作前必须调用 check_flow_canvas_prerequisites。",
    }


__all__ = [
    "GuardFailureReason",
    "GuardReason",
    "GuardResult",
    "ProbeResult",
    "build_flow_canvas_unavailable_message",
    "check_flow_canvas_prerequisites",
    "probe_flow_canvas",
]
