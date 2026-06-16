"""Flow Canvas 连线结构抽象层（Handle / Edge / Anchors）。

只读采集：不做真实连线、不做验证落库。供后续 ``connect_flow_nodes`` / ``verify_flow_connection`` 复用。

Frame 获取与节点查找 **必须** 复用 `InspectorConfig`、`resolve_flow_node`，本模块不重复实现 iframe/canvas_root 解析。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Literal, Optional, Tuple, TypedDict

from playwright.sync_api import Frame, Locator

from src.ui.modules.flow_canvas.inspector import InspectorConfig
from src.ui.modules.flow_canvas.node_resolver import resolve_flow_node

RoleGuess = Literal["source", "target", "unknown"]
SideGuess = Literal["left", "right", "top", "bottom", "unknown"]


class HandleAttrsDict(TypedDict, total=False):
    """单个 handle 上采集到的属性（便于 JSON 序列化）。"""

    tag: str
    class_name: str
    id: str
    data: Dict[str, str]


class HandleInfo(TypedDict):
    """单个 handle 的结构化描述。"""

    index: int
    role_guess: RoleGuess
    side_guess: SideGuess
    bbox: Optional[Dict[str, float]]
    selector_debug: str
    attrs: HandleAttrsDict


class HandleDiscoveryResult(TypedDict):
    """某节点上的 handle 探测结果。"""

    has_handle: bool
    handle_count: int
    handles: List[HandleInfo]


class AnchorPoint(TypedDict):
    """节点边缘锚点（viewport 坐标，像素）。"""

    x: float
    y: float


class NodeEdgeAnchors(TypedDict):
    """节点四边中点锚点，用于无 handle 时的 ``node_edge_drag`` 退化策略。"""

    left_center: AnchorPoint
    right_center: AnchorPoint
    top_center: AnchorPoint
    bottom_center: AnchorPoint
    node_bbox: Optional[Dict[str, float]]


@dataclass
class EdgeBaseline:
    """画布级边 / path 基线快照（连线前用于 L1/L2 对比）。

    优先使用 ``inspect_flow_canvas_structure`` 同源口径；避免与 Playwright locator count 混用。
    """

    edge_count: int
    svg_path_count: int
    edge_samples: List[Dict[str, Any]] = field(default_factory=list)
    """前 N 条边的 class / id / data-* 等摘要（可能与宽松 selector 混采）。"""
    path_samples: List[Dict[str, Any]] = field(default_factory=list)
    """SVG path 样本摘要（用于指纹对比）。"""
    strict_edge_count: int = 0
    """仅 ``.vue-flow__edge`` 等真实边元素计数（与 inspection 同源）。"""
    strict_edge_samples: List[Dict[str, Any]] = field(default_factory=list)
    """严格边样本（验证优先使用）。"""


def discover_handles_on_node(
    node_root: Locator,
    config: Optional[InspectorConfig] = None,
) -> HandleDiscoveryResult:
    """对 **已定位** 的 ``.vue-flow__node`` Locator（通常为 ``.first``）探测其内部 handle。

    不调用 ``resolve_flow_node``；若需按文案找节点，请使用 `discover_handles_for_node_text`。
    """
    cfg = config or InspectorConfig()
    handles_loc = node_root.locator(cfg.handle_selector)
    count = handles_loc.count()
    items: List[HandleInfo] = []
    for i in range(count):
        hl = handles_loc.nth(i)
        eh = hl.element_handle()
        selector_debug = f"{cfg.handle_selector} >> nth={i}"
        if not eh:
            items.append(
                {
                    "index": i,
                    "role_guess": "unknown",
                    "side_guess": "unknown",
                    "bbox": None,
                    "selector_debug": selector_debug,
                    "attrs": {"tag": "", "class_name": "", "id": "", "data": {}},
                }
            )
            continue
        dom = eh.evaluate(
            """(el) => {
                const data = {};
                for (const a of Array.from(el.attributes || [])) {
                    if (a.name.startsWith("data-")) data[a.name] = a.value;
                }
                const cls = (el.className || "").toString();
                const id = el.id || "";
                const tag = (el.tagName || "").toLowerCase();
                const lcls = cls.toLowerCase();
                let role = "unknown";
                if (lcls.includes("source") || (data["data-handleid"] || "").toLowerCase().includes("source")) {
                    role = "source";
                } else if (lcls.includes("target") || (data["data-handleid"] || "").toLowerCase().includes("target")) {
                    role = "target";
                }
                const pos = (el.getAttribute("data-handlepos") || "").toLowerCase();
                const sides = ["left", "right", "top", "bottom"];
                let side = "unknown";
                if (sides.includes(pos)) side = pos;
                return { tag, class_name: cls, id, data, role, side };
            }"""
        )
        bbox = eh.bounding_box()
        attrs: HandleAttrsDict = {
            "tag": str(dom.get("tag", "")),
            "class_name": str(dom.get("class_name", "")),
            "id": str(dom.get("id", "")),
            "data": dict(dom.get("data", {})),
        }
        role_raw = str(dom.get("role", "unknown"))
        side_raw = str(dom.get("side", "unknown"))
        role_guess: RoleGuess = role_raw if role_raw in ("source", "target") else "unknown"
        side_guess: SideGuess = (
            side_raw if side_raw in ("left", "right", "top", "bottom") else "unknown"
        )
        items.append(
            {
                "index": i,
                "role_guess": role_guess,
                "side_guess": side_guess,
                "bbox": bbox,
                "selector_debug": selector_debug,
                "attrs": attrs,
            }
        )

    return {
        "has_handle": count > 0,
        "handle_count": count,
        "handles": items,
    }


def compute_node_edge_anchors(node_root: Locator) -> NodeEdgeAnchors:
    """根据节点根元素 bbox 计算四边中点锚点（无 handle 时供 ``node_edge_drag`` 使用）。

    与 handle 是否存在无关；调用方可在 ``has_handle`` 为 False 时优先使用锚点。
    """
    box = _safe_bbox_dict(node_root)
    if not box:
        empty: AnchorPoint = {"x": 0.0, "y": 0.0}
        return {
            "left_center": empty,
            "right_center": empty,
            "top_center": empty,
            "bottom_center": empty,
            "node_bbox": None,
        }
    x, y, w, h = box["x"], box["y"], box["width"], box["height"]
    return {
        "left_center": {"x": x, "y": y + h / 2.0},
        "right_center": {"x": x + w, "y": y + h / 2.0},
        "top_center": {"x": x + w / 2.0, "y": y},
        "bottom_center": {"x": x + w / 2.0, "y": y + h},
        "node_bbox": box,
    }


def discover_handles_for_node_text(
    frame: Frame,
    node_text: str,
    config: Optional[InspectorConfig] = None,
) -> Tuple[bool, str, Optional[HandleDiscoveryResult], Optional[NodeEdgeAnchors]]:
    """复用 `resolve_flow_node` 定位节点，再探测 handle 并计算边缘锚点。

    Returns:
        (ok, message, discovery, anchors)：
        - 未找到节点时 ``ok=False``，后两者为 ``None``；
        - 成功时 ``anchors`` 始终包含四边中点（便于与 handle 信息对照）。
    """
    cfg = config or InspectorConfig()
    resolved = resolve_flow_node(frame, node_text, cfg)
    if not resolved.found or resolved.node_locator is None:
        return False, f"未找到节点：{resolved.debug_text}", None, None

    node_root = resolved.node_locator.first
    discovery = discover_handles_on_node(node_root, cfg)
    anchors = compute_node_edge_anchors(node_root)
    return True, "ok", discovery, anchors


def capture_edge_baseline(
    frame: Frame,
    config: Optional[InspectorConfig] = None,
    sample_limit: Optional[int] = None,
) -> EdgeBaseline:
    """画布级边 / SVG path 基线快照（仅统计与采样，不修改 DOM）。

    使用与 `InspectorConfig` 一致的 ``edge_selector`` / ``svg_path_selector``。
    """
    cfg = config or InspectorConfig()
    limit = sample_limit if sample_limit is not None else cfg.sample_limit

    edge_count = frame.locator(cfg.edge_selector).count()
    svg_path_count = frame.locator(cfg.svg_path_selector).count()

    samples: List[Dict[str, Any]] = []
    edge_loc = frame.locator(cfg.edge_selector)
    n = min(edge_loc.count(), limit)
    for i in range(n):
        el = edge_loc.nth(i).element_handle()
        if not el:
            continue
        snap = el.evaluate(
            """(el) => {
                const data = {};
                for (const a of Array.from(el.attributes || [])) {
                    if (a.name.startsWith("data-")) data[a.name] = a.value;
                }
                return {
                    tag: (el.tagName || "").toLowerCase(),
                    class_name: (el.className || "").toString(),
                    id: el.id || "",
                    data,
                };
            }"""
        )
        samples.append(
            {
                "index": i,
                "tag": snap.get("tag", ""),
                "class": snap.get("class_name", ""),
                "id": snap.get("id", ""),
                "data_attrs": snap.get("data", {}),
                "selector_debug": f"{cfg.edge_selector} >> nth={i}",
            }
        )

    return EdgeBaseline(
        edge_count=edge_count,
        svg_path_count=svg_path_count,
        edge_samples=samples,
        path_samples=[],
        strict_edge_count=0,
        strict_edge_samples=[],
    )


def edge_baseline_from_inspection(inspection: Dict[str, Any]) -> EdgeBaseline:
    """从 ``inspect_flow_canvas_structure`` 返回的 dict 构建基线（与 verify 当前快照口径一致）。"""
    if not isinstance(inspection, dict):
        return EdgeBaseline(edge_count=0, svg_path_count=0)
    return EdgeBaseline(
        edge_count=int(inspection.get("edge_count", 0)),
        svg_path_count=int(inspection.get("svg_path_count", 0)),
        edge_samples=list(inspection.get("edge_samples") or []),
        path_samples=list(inspection.get("path_samples") or []),
        strict_edge_count=int(inspection.get("strict_edge_count", 0)),
        strict_edge_samples=list(inspection.get("strict_edge_samples") or []),
    )


def _safe_bbox_dict(loc: Locator) -> Optional[Dict[str, float]]:
    try:
        b = loc.first.bounding_box(timeout=5000)
        if not b:
            return None
        return {
            "x": float(b["x"]),
            "y": float(b["y"]),
            "width": float(b["width"]),
            "height": float(b["height"]),
        }
    except Exception:
        return None


__all__ = [
    "AnchorPoint",
    "EdgeBaseline",
    "edge_baseline_from_inspection",
    "HandleAttrsDict",
    "HandleDiscoveryResult",
    "HandleInfo",
    "NodeEdgeAnchors",
    "RoleGuess",
    "SideGuess",
    "capture_edge_baseline",
    "compute_node_edge_anchors",
    "discover_handles_for_node_text",
    "discover_handles_on_node",
]
