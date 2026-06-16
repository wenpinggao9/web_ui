"""Flow Canvas 根容器解析（Canonical Canvas Root Resolution）。

目标：
- 不再依赖单一固定 selector 判定画布根；
- 基于 inspection 证据 + 真实 DOM 再评分，选出最可信的画布根容器；
- 输出标准化解析结果，供 guard/dispatcher/analyzer 复用。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from playwright.sync_api import Frame, Locator


@dataclass
class CanvasRootResolution:
    found: bool
    root_selector: str
    root_locator: Optional[Locator]
    root_kind: str
    confidence: str
    confidence_score: int
    node_container_selector: Optional[str]
    edge_container_selector: Optional[str]
    notes: List[str] = field(default_factory=list)
    accepted_candidates: List[Dict[str, Any]] = field(default_factory=list)
    rejected_candidates: List[Dict[str, Any]] = field(default_factory=list)
    query_host_probe: Dict[str, Any] = field(default_factory=dict)


def resolve_canvas_root(frame: Frame, inspection_result: Optional[Dict[str, Any]] = None) -> CanvasRootResolution:
    """解析当前 iframe 内的规范画布根。

    优先级（结合真实页面证据）：
    .vue-flow > .vue-flow__viewport > #flow-canvas-root > .workflow-canvas-container > .workflow-canvas
    """
    inspection = inspection_result or {}
    host_probe = _probe_query_host(frame)
    candidates: List[str] = []
    rejected: List[Dict[str, Any]] = []
    accepted: List[Dict[str, Any]] = []
    reverse_inferred = _resolve_root_from_known_node(frame, inspection)
    if reverse_inferred:
        selector = reverse_inferred["selector"]
        score, notes = _score_root_by_selector(frame, selector)
        score += 20  # 节点反推优先级最高
        notes = ["由已知节点反推根容器（node-backtrace）"] + notes
        accepted.append({"selector": selector, "score": score, "notes": notes})
        root_loc = frame.locator(selector).first
        return CanvasRootResolution(
            found=True,
            root_selector=selector,
            root_locator=root_loc,
            root_kind=_guess_root_kind(selector),
            confidence="high",
            confidence_score=score,
            node_container_selector=f"{selector} .vue-flow__nodes",
            edge_container_selector=f"{selector} .vue-flow__edges",
            notes=notes,
            accepted_candidates=accepted,
            rejected_candidates=rejected,
            query_host_probe=host_probe,
        )

    # 先用 inspection 的候选，保证与结构证据同源
    for item in inspection.get("candidate_root_containers", []) or []:
        _id = str(item.get("id") or "").strip()
        _cls = str(item.get("class") or "").strip()
        _stable = str(item.get("stable_selector") or "").strip()
        if _stable:
            candidates.append(_stable)
        if _id:
            candidates.append(f"#{_id}")
        if _cls:
            for cls in _cls.split():
                if cls:
                    candidates.append(f".{cls}")

    # 再补固定优先序（用于排序与兜底）
    preferred = [
        ".vue-flow",
        ".vue-flow__viewport",
        "#flow-canvas-root",
        "[data-testid='flow-canvas']",
        ".workflow-canvas-container",
        ".workflow-canvas",
        ".vue-flow__nodes",
    ]
    for p in preferred:
        candidates.append(p)

    # 去重并保序
    uniq: List[str] = []
    seen = set()
    for c in candidates:
        if c not in seen:
            uniq.append(c)
            seen.add(c)

    best_selector = ""
    best_score = -1
    best_notes: List[str] = []
    for sel in uniq:
        if not sel or sel == "." or sel == "#":
            rejected.append({"selector": sel, "reason": "empty_or_invalid_selector"})
            continue
        try:
            # 与 inspection 保持同一宿主：在 frame 内 JS document 上查询
            count = int(frame.evaluate("(s) => document.querySelectorAll(s).length", sel))
            if count <= 0:
                rejected.append({"selector": sel, "reason": "count=0"})
                continue
            score, notes = _score_root_by_selector(frame, sel)
            # 按 preferred 给予先验偏置，避免评分接近时选错容器
            if sel in preferred:
                score += max(1, 6 - preferred.index(sel))
            accepted.append({"selector": sel, "score": score, "notes": notes})
            if score > best_score:
                best_score = score
                best_selector = sel
                best_notes = notes
        except Exception as e:
            rejected.append({"selector": sel, "reason": f"selector_eval_error:{e}"})
            continue

    if not best_selector:
        return CanvasRootResolution(
            found=False,
            root_selector="",
            root_locator=None,
            root_kind="unknown",
            confidence="low",
            confidence_score=0,
            node_container_selector=None,
            edge_container_selector=None,
            notes=["未找到可用画布根容器候选。"],
            accepted_candidates=accepted,
            rejected_candidates=rejected,
            query_host_probe=host_probe,
        )

    root_loc = frame.locator(best_selector).first
    root_kind = _guess_root_kind(best_selector)
    confidence = "high" if best_score >= 15 else "medium" if best_score >= 8 else "low"
    return CanvasRootResolution(
        found=True,
        root_selector=best_selector,
        root_locator=root_loc,
        root_kind=root_kind,
        confidence=confidence,
        confidence_score=best_score,
        node_container_selector=f"{best_selector} .vue-flow__nodes",
        edge_container_selector=f"{best_selector} .vue-flow__edges",
        notes=best_notes,
        accepted_candidates=accepted,
        rejected_candidates=rejected,
        query_host_probe=host_probe,
    )


def _score_root_by_selector(frame: Frame, selector: str) -> tuple[int, List[str]]:
    score = 0
    notes: List[str] = []
    metrics: Dict[str, Any] = {}
    try:
        raw_metrics = frame.evaluate(
            """(sel) => {
                const el = document.querySelector(sel);
                if (!el) return null;
                const r = el.getBoundingClientRect();
                return {
                  width: r.width,
                  height: r.height,
                  nodeCount: el.querySelectorAll('.vue-flow__node').length,
                  handleCount: el.querySelectorAll('.vue-flow__handle').length,
                  edgeCount: el.querySelectorAll('.vue-flow__edge').length,
                };
            }""",
            selector,
        )
        metrics = raw_metrics if isinstance(raw_metrics, dict) else {}
        if metrics and metrics.get("width", 0) > 400 and metrics.get("height", 0) > 200:
            score += 5
            notes.append("容器面积符合画布特征")
    except Exception:
        pass

    try:
        node_count = int((metrics or {}).get("nodeCount", 0))
        if node_count > 0:
            score += 8
            notes.append(f"容器下命中 .vue-flow__node={node_count}")
    except Exception:
        pass
    try:
        handle_count = int((metrics or {}).get("handleCount", 0))
        if handle_count > 0:
            score += 4
            notes.append(f"容器下命中 .vue-flow__handle={handle_count}")
    except Exception:
        pass
    try:
        edge_count = int((metrics or {}).get("edgeCount", 0))
        if edge_count > 0:
            score += 2
            notes.append(f"容器下命中 .vue-flow__edge={edge_count}")
    except Exception:
        pass
    return score, notes


def _probe_query_host(frame: Frame) -> Dict[str, Any]:
    try:
        raw = frame.evaluate(
            """() => ({
                href: location.href,
                hasVueFlow: !!document.querySelector('.vue-flow'),
                hasFlowCanvasRoot: !!document.querySelector('#flow-canvas-root, [data-testid="flow-canvas"]'),
                hasMicroFrontendShell: typeof window.__MICRO_APP_ENVIRONMENT__ !== 'undefined'
                  || typeof window.__POWERED_BY_QIANKUN__ !== 'undefined',
                bodyPreview: ((document.body && document.body.innerText) || '').slice(0, 80),
            })"""
        )
        return raw if isinstance(raw, dict) else {}
    except Exception as e:
        return {"probe_error": str(e)}


def _resolve_root_from_known_node(frame: Frame, inspection_result: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """优先策略：基于 inspection 已知节点反推最近根容器。"""
    node_samples = inspection_result.get("node_samples") or []
    for node in node_samples[:3]:
        attrs = node.get("data_attrs") or {}
        node_id = str(attrs.get("data-id") or "").strip()
        if not node_id:
            continue
        try:
            inferred = frame.evaluate(
                """(id) => {
                    const el = document.querySelector(`.vue-flow__node[data-id="${id}"]`);
                    if (!el) return null;
                    const root =
                      el.closest('.vue-flow') ||
                      el.closest('#flow-canvas-root') ||
                      el.closest('[data-testid="flow-canvas"]') ||
                      el.closest('.workflow-canvas-container') ||
                      el.closest('.workflow-canvas') ||
                      el.closest('.workflow-container') ||
                      null;
                    if (!root) return null;
                    if (root.id) return { selector: `#${root.id}` };
                    const classes = (root.className || '').toString().split(/\\s+/).filter(Boolean);
                    if (!classes.length) return null;
                    return { selector: `.${classes[0]}` };
                }""",
                node_id,
            )
            if isinstance(inferred, dict) and inferred.get("selector"):
                return {"selector": str(inferred["selector"]).strip()}
        except Exception:
            continue
    return None


def _guess_root_kind(selector: str) -> str:
    s = selector.lower()
    if "vue-flow" in s:
        return "vue_flow"
    if "flow-canvas" in s:
        return "flow_canvas_root"
    if "workflow-canvas" in s:
        return "workflow_canvas"
    return "generic_canvas_root"


__all__ = ["CanvasRootResolution", "resolve_canvas_root"]

