"""Flow Canvas 节点定位层（Node Resolver / Finder）。

在 **已进入** 画布 iframe（默认 ``iframe[name="canvas-iframe"]``）的 ``Frame``（即 ``content_frame()``）内，
仅在「画布根容器 + `.vue-flow__node`」范围内按优先级解析节点，供后续
`find_flow_node` / `drag_flow_node` / `nudge_flow_node` / `connect_flow_nodes` 复用。

本模块不执行拖拽、连线、验证等业务动作。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal, Optional

from playwright.sync_api import Frame, Locator

from src.ui.modules.flow_canvas.inspector import InspectorConfig, detect_canvas_root

MatchType = Literal["title", "func_name", "text_fuzzy", "none"]


@dataclass
class NodeResolutionResult:
    """节点解析结果（供内部与 executor 复用，不直接作为对外 API 的 JSON 返回体）。"""

    found: bool
    match_type: MatchType
    match_count: int
    """匹配到的候选数量；多候选时调用方通常取 `node_locator.first`。"""
    node_locator: Optional[Locator]
    """指向匹配集合的 Locator（多候选时为集合，默认用 `.first`）；未找到时为 ``None``。"""
    debug_text: str
    canvas_root_selector: str = ""
    """实际命中的画布根容器选择器，便于日志排查。"""


def resolve_flow_node(
    frame: Frame,
    node_text: str,
    config: Optional[InspectorConfig] = None,
) -> NodeResolutionResult:
    """在画布范围内按三层优先级解析节点。

    查找范围（必须同时满足）：
    - 文档：调用方传入的 ``frame`` 须为画布 iframe 的 ``content_frame()``；
    - 容器：``InspectorConfig.canvas_root_selectors`` 中首个命中的根容器（如 ``.vue-flow``）；
    - 节点：该容器下的 ``.vue-flow__node``。

    匹配优先级（依次尝试，命中即停）：
    1. **标题**：节点内 ``node_title_selector`` 文本（``has_text`` 子串匹配）；
    2. **元数据标签**：节点内 ``node_func_name_selector`` 文本；
    3. **整节点模糊**：``.vue-flow__node`` 整体 ``has_text``（子串）。
    """
    cfg = config or InspectorConfig()
    text = (node_text or "").strip()
    if not text:
        return NodeResolutionResult(
            found=False,
            match_type="none",
            match_count=0,
            node_locator=None,
            debug_text="node_text 为空，跳过解析",
            canvas_root_selector="",
        )

    root_ok, root_sel = detect_canvas_root(frame, cfg)
    if not root_ok or not root_sel:
        return NodeResolutionResult(
            found=False,
            match_type="none",
            match_count=0,
            node_locator=None,
            debug_text="未在 frame 内找到画布根容器（canvas_root），无法限定画布范围",
            canvas_root_selector="",
        )

    base = frame.locator(f"{root_sel} {cfg.node_selector}")

    by_title = _locator_nodes_by_subselector(frame, base, cfg.node_title_selector, text)
    cnt = by_title.count()
    if cnt > 0:
        return NodeResolutionResult(
            found=True,
            match_type="title",
            match_count=cnt,
            node_locator=by_title,
            debug_text=f"matched by node_title_selector（候选数={cnt}，默认取 first）",
            canvas_root_selector=root_sel,
        )

    by_func = _locator_nodes_by_subselector(frame, base, cfg.node_func_name_selector, text)
    cnt = by_func.count()
    if cnt > 0:
        return NodeResolutionResult(
            found=True,
            match_type="func_name",
            match_count=cnt,
            node_locator=by_func,
            debug_text=f"matched by node_func_name_selector（候选数={cnt}，默认取 first）",
            canvas_root_selector=root_sel,
        )

    by_text = base.filter(has_text=re.compile(re.escape(text), re.IGNORECASE))
    cnt = by_text.count()
    if cnt > 0:
        return NodeResolutionResult(
            found=True,
            match_type="text_fuzzy",
            match_count=cnt,
            node_locator=by_text,
            debug_text=f"matched by 节点整体 has_text（候选数={cnt}，默认取 first）",
            canvas_root_selector=root_sel,
        )

    return NodeResolutionResult(
        found=False,
        match_type="none",
        match_count=0,
        node_locator=None,
        debug_text=(
            f"三层匹配均未命中：title / func_name / 整节点文本（查询文本={text!r}）"
        ),
        canvas_root_selector=root_sel,
    )


def _locator_nodes_by_subselector(
    frame: Frame, base_nodes: Locator, subselector: str, text: str
) -> Locator:
    """在 ``base_nodes`` 上筛选：内含 ``subselector`` 且文本匹配 ``text``。"""
    return base_nodes.filter(
        has=frame.locator(subselector).filter(
            has_text=re.compile(re.escape(text), re.IGNORECASE)
        )
    )


__all__ = [
    "MatchType",
    "NodeResolutionResult",
    "resolve_flow_node",
]
