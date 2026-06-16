"""Flow Canvas 装箱采集器（只读）。

本模块仅负责采集结构证据，不承担任何业务动作：
- frame 获取
- DOM 样本采集
- 页面内 state 探针
- 输出结构化 JSON 报告
"""

from __future__ import annotations

from dataclasses import dataclass
import logging
from typing import Any, Dict, List, Optional, Sequence, Tuple

from playwright.sync_api import Frame, Page

logger = logging.getLogger(__name__)


DEFAULT_CANVAS_ROOT_SELECTORS: Tuple[str, ...] = (
    ".vue-flow",
    "[data-testid='flow-canvas']",
    "#flow-canvas-root",
    ".workflow-canvas",
)


@dataclass(frozen=True)
class InspectorConfig:
    """采集参数（可通过 settings.yaml ui_automation.flow_canvas 覆盖）。"""

    iframe_name: str = "canvas-iframe"
    canvas_root_selectors: Sequence[str] = DEFAULT_CANVAS_ROOT_SELECTORS
    node_title_selector: str = "[class*='node-title'], .flow-node__title"
    node_func_name_selector: str = "[class*='func-name'], [class*='funcName']"
    node_selector: str = ".vue-flow__node"
    handle_selector: str = ".vue-flow__handle"
    edge_selector: str = ".vue-flow__edge"
    svg_path_selector: str = "svg path"
    sample_limit: int = 5
    html_truncate: int = 600


def resolve_canvas_content_frame(
    page: Page, config: Optional[InspectorConfig] = None
) -> Tuple[Optional[Frame], str]:
    """解析画布 iframe（默认 ``iframe[name="canvas-iframe"]``）的 content frame。

    与 `FlowCanvasInspector` 内逻辑一致，供门禁等模块复用，避免选择器漂移。

    Returns:
        (frame, reason)：reason 为 ``ok`` | ``no_iframe`` | ``iframe_cross_origin``。
    """
    cfg = config or InspectorConfig()
    iframe_locator = page.locator(f"iframe[name='{cfg.iframe_name}']")
    if iframe_locator.count() == 0:
        return None, "no_iframe"

    element = iframe_locator.first.element_handle()
    if not element:
        return None, "no_iframe"

    frame = element.content_frame()
    if not frame:
        return None, "iframe_cross_origin"
    return frame, "ok"




def detect_canvas_root(frame: Frame, config: Optional[InspectorConfig] = None) -> Tuple[bool, str]:
    """在 iframe 文档内检测工作流根容器是否命中任一候选选择器。"""
    cfg = config or InspectorConfig()
    for selector in cfg.canvas_root_selectors:
        if frame.locator(selector).count() > 0:
            return True, selector
    return False, ""


class FlowCanvasInspector:
    """Flow Canvas 结构采集器（只读）。"""

    def __init__(self, page: Page, config: Optional[InspectorConfig] = None):
        self.page = page
        self.config = config or InspectorConfig()

    def inspect(self) -> Dict[str, Any]:
        """执行一次完整采集，返回结构化报告。"""
        report: Dict[str, Any] = {
            "iframe_ok": False,
            "iframe_reason": "no_iframe",
            "canvas_root_ok": False,
            "canvas_root_selector": "",
            "node_count": 0,
            "handle_count": 0,
            "edge_count": 0,
            "svg_path_count": 0,
            "node_samples": [],
            "handle_samples": [],
            "edge_samples": [],
            "candidate_graph_state_keys": [],
            "notes": [],
        }

        frame, iframe_reason = resolve_canvas_content_frame(self.page, self.config)
        report["iframe_ok"] = iframe_reason == "ok"
        report["iframe_reason"] = iframe_reason
        if not frame:
            report["notes"].append("iframe 不可用，跳过画布 DOM 采样。")
            return report

        canvas_root_ok, canvas_root_selector = detect_canvas_root(frame, self.config)
        report["canvas_root_ok"] = canvas_root_ok
        report["canvas_root_selector"] = canvas_root_selector
        if not canvas_root_ok:
            report["notes"].append("未命中工作流根容器，后续计数仅供参考。")

        report["node_count"] = frame.locator(self.config.node_selector).count()
        report["handle_count"] = frame.locator(self.config.handle_selector).count()
        report["edge_count"] = frame.locator(self.config.edge_selector).count()
        report["svg_path_count"] = frame.locator(self.config.svg_path_selector).count()

        report["node_samples"] = self._collect_samples(frame, self.config.node_selector)
        report["handle_samples"] = self._collect_samples(frame, self.config.handle_selector)
        report["edge_samples"] = self._collect_samples(
            frame,
            f"{self.config.edge_selector}, {self.config.svg_path_selector}",
        )

        graph_probe = self._probe_graph_state(frame)
        report["candidate_graph_state_keys"] = graph_probe.get("candidate_keys", [])
        report["notes"].extend(graph_probe.get("notes", []))
        return report

    def inspect_diff_after(self, before_report: Dict[str, Any]) -> Dict[str, Any]:
        """基于 before 报告输出 after 报告 + 边变化差异。

        说明：本方法不触发任何动作，仅用于“外部操作后”重新采样比较。
        """
        after_report = self.inspect()
        before_edge = int(before_report.get("edge_count", 0))
        before_path = int(before_report.get("svg_path_count", 0))
        after_edge = int(after_report.get("edge_count", 0))
        after_path = int(after_report.get("svg_path_count", 0))
        after_report["edge_path_diff"] = {
            "edge_count_before": before_edge,
            "edge_count_after": after_edge,
            "edge_count_delta": after_edge - before_edge,
            "svg_path_before": before_path,
            "svg_path_after": after_path,
            "svg_path_delta": after_path - before_path,
        }
        return after_report

    def _collect_samples(self, frame: Frame, selector: str) -> List[Dict[str, Any]]:
        samples: List[Dict[str, Any]] = []
        locator = frame.locator(selector)
        count = locator.count()
        limit = min(count, self.config.sample_limit)
        for idx in range(limit):
            item = locator.nth(idx)
            handle = item.element_handle()
            if not handle:
                continue
            samples.append(self._snapshot_element(handle, idx))
        return samples

    def _snapshot_element(self, handle: Any, index: int) -> Dict[str, Any]:
        dom_info = handle.evaluate(
            """(el, maxLen) => {
                const attrs = {};
                for (const attr of Array.from(el.attributes || [])) {
                    if (attr.name.startsWith("data-")) {
                        attrs[attr.name] = attr.value;
                    }
                }
                const parent = el.parentElement;
                const parentSummary = parent
                    ? `${parent.tagName.toLowerCase()}#${parent.id || ""}.${(parent.className || "").toString().trim().replace(/\\s+/g, ".")}`
                    : "";
                const children = Array.from(el.children || []).slice(0, 3).map((c) => c.tagName.toLowerCase());
                const html = (el.outerHTML || "").slice(0, maxLen);
                return {
                    tag: (el.tagName || "").toLowerCase(),
                    class: (el.className || "").toString(),
                    id: el.id || "",
                    data_attrs: attrs,
                    text: (el.textContent || "").trim().slice(0, 120),
                    outer_html: html,
                    parent_summary: parentSummary,
                    children_tags: children,
                };
            }""",
            self.config.html_truncate,
        )
        bbox = handle.bounding_box()
        return {
            "index": index,
            "tag": dom_info.get("tag", ""),
            "class": dom_info.get("class", ""),
            "id": dom_info.get("id", ""),
            "data_attrs": dom_info.get("data_attrs", {}),
            "text": dom_info.get("text", ""),
            "outerHTML": dom_info.get("outer_html", ""),
            "bounding_box": bbox,
            "parent_summary": dom_info.get("parent_summary", ""),
            "children_tags": dom_info.get("children_tags", []),
        }

    def _probe_graph_state(self, frame: Frame) -> Dict[str, Any]:
        """页面内只读探针：扫描可疑 graph state 入口。"""
        raw = frame.evaluate(
            """() => {
                const notes = [];
                const candidateKeys = [];

                const graphLike = (v) => {
                    if (!v || typeof v !== "object") return false;
                    const keys = Object.keys(v);
                    if (!keys.length) return false;
                    const hasNodes = Array.isArray(v.nodes);
                    const hasEdges = Array.isArray(v.edges);
                    const hasGraph = keys.some((k) => /graph|flow|dag|node|edge/i.test(k));
                    return hasNodes || hasEdges || hasGraph;
                };

                // 1) window.__* / window.store / window.__VUE__
                const win = window;
                const topKeys = Object.keys(win);
                for (const key of topKeys) {
                    if (/^__/.test(key) || /store|vue|graph|flow|dag/i.test(key)) {
                        try {
                            const value = win[key];
                            if (graphLike(value)) {
                                candidateKeys.push(`window.${key}`);
                            } else if (value && typeof value === "object") {
                                const nestedKeys = Object.keys(value).slice(0, 50);
                                for (const nested of nestedKeys) {
                                    const maybe = value[nested];
                                    if (graphLike(maybe)) {
                                        candidateKeys.push(`window.${key}.${nested}`);
                                    }
                                }
                            }
                        } catch (e) {
                            notes.push(`读取 window.${key} 失败`);
                        }
                    }
                }

                // 2) 从 DOM 元素上探测 __vueParentComponent（Vue3 常见）
                const node = document.querySelector(".vue-flow__node");
                if (node && node.__vueParentComponent && node.__vueParentComponent.ctx) {
                    const ctxKeys = Object.keys(node.__vueParentComponent.ctx).slice(0, 80);
                    for (const key of ctxKeys) {
                        try {
                            const value = node.__vueParentComponent.ctx[key];
                            if (graphLike(value)) {
                                candidateKeys.push(`node.__vueParentComponent.ctx.${key}`);
                            }
                        } catch (e) {
                            notes.push(`读取 vue ctx.${key} 失败`);
                        }
                    }
                } else {
                    notes.push("未发现 node.__vueParentComponent.ctx（可能是生产构建或封装差异）。");
                }

                return {
                    candidate_keys: Array.from(new Set(candidateKeys)).slice(0, 100),
                    notes,
                };
            }"""
        )
        if not isinstance(raw, dict):
            return {"candidate_keys": [], "notes": ["graph state 探针返回异常。"]}
        return {
            "candidate_keys": raw.get("candidate_keys", []),
            "notes": raw.get("notes", []),
        }


def inspect_flow_canvas(page: Page, config: Optional[InspectorConfig] = None) -> Dict[str, Any]:
    """函数式入口：供后续 analyzer / executor 复用。"""
    return FlowCanvasInspector(page=page, config=config).inspect()


def inspect_flow_canvas_structure(page: Page, config: Optional[InspectorConfig] = None) -> Dict[str, Any]:
    """Flow Canvas 结构装箱采集（增强版，只读）。

    设计目标：
    - 在 guard 失败时提供足够证据，解释为什么失败；
    - 区分「未进编辑态 / selector 不匹配 / 仍在加载 / 非图结构页面」；
    - 为后续 selector 校准与能力收敛提供可落盘 JSON。
    """
    cfg = config or InspectorConfig()
    logger.info(
        "FlowCanvas 结构采集开始 | iframe_name=%s | canvas_root_selectors=%s",
        cfg.iframe_name,
        list(cfg.canvas_root_selectors),
    )
    report: Dict[str, Any] = {
        # A. iframe 层
        "iframe_ok": False,
        "iframe_reason": "no_iframe",
        "iframe_url": "",
        "iframe_title": "",
        "iframe_body_text_preview": "",
        # B. 编辑态探针
        "editor_mode_guess": "unknown_mode",
        # 注意：以下页面态枚举是“启发式猜测值”，非协议强约束。
        # 后续可根据真实页面证据调整词表、阈值，必要时可扩展新枚举。
        # 当前约定值：edit_mode / view_mode / loading_mode / unknown_mode
        "editor_mode_evidence": [],
        "loading_indicators": [],
        # C. 候选根容器
        "candidate_root_containers": [],
        # D. 节点结构
        "node_count": 0,
        "node_samples": [],
        # E. handle / 端点
        "handle_count": 0,
        "handle_samples": [],
        # F. edge / path
        "edge_count": 0,
        "svg_path_count": 0,
        "edge_samples": [],
        "path_samples": [],
        "strict_edge_count": 0,
        "strict_edge_samples": [],
        # G. graph state 探针
        "candidate_graph_state_keys": [],
        "window_probe_hits": [],
        "store_probe_hits": [],
        # H. 诊断
        "notes": [],
        "selector_hypotheses": [],
        "likely_failure_reason": "unknown",
    }

    frame, iframe_reason = resolve_canvas_content_frame(page, cfg)
    report["iframe_ok"] = iframe_reason == "ok"
    report["iframe_reason"] = iframe_reason
    if not frame:
        report["likely_failure_reason"] = "no_iframe_or_cross_origin"
        report["notes"].append("无法进入画布 iframe，结构采样终止。")
        logger.warning(
            "FlowCanvas 结构采集结束（早停）| iframe_reason=%s",
            iframe_reason,
        )
        return report

    # iframe 元信息
    try:
        report["iframe_url"] = frame.url or ""
    except Exception:
        pass
    try:
        report["iframe_title"] = frame.title() or ""
    except Exception:
        pass
    try:
        report["iframe_body_text_preview"] = frame.evaluate(
            """() => ((document.body && document.body.innerText) || '').trim().slice(0, 300)"""
        )
    except Exception:
        pass

    mode = _detect_editor_mode(frame)
    report["editor_mode_guess"] = mode.get("editor_mode_guess", "unknown_mode")
    report["editor_mode_evidence"] = mode.get("editor_mode_evidence", [])
    report["loading_indicators"] = mode.get("loading_indicators", [])

    roots = _collect_candidate_root_containers(frame, limit=10)
    report["candidate_root_containers"] = roots
    report["selector_hypotheses"] = _build_selector_hypotheses(roots)

    node_scan = _collect_node_candidates(frame, limit=10)
    report["node_count"] = node_scan.get("count", 0)
    report["node_samples"] = node_scan.get("samples", [])

    handle_scan = _collect_handle_candidates(frame, limit=10)
    report["handle_count"] = handle_scan.get("count", 0)
    report["handle_samples"] = handle_scan.get("samples", [])

    edge_scan = _collect_edge_and_path_candidates(frame, limit=10)
    report["edge_count"] = edge_scan.get("edge_count", 0)
    report["svg_path_count"] = edge_scan.get("svg_path_count", 0)
    report["edge_samples"] = edge_scan.get("edge_samples", [])
    report["path_samples"] = edge_scan.get("path_samples", [])
    report["strict_edge_count"] = edge_scan.get("strict_edge_count", 0)
    report["strict_edge_samples"] = edge_scan.get("strict_edge_samples", [])

    graph_probe = _probe_graph_state_extended(frame)
    report["candidate_graph_state_keys"] = graph_probe.get("candidate_graph_state_keys", [])
    report["window_probe_hits"] = graph_probe.get("window_probe_hits", [])
    report["store_probe_hits"] = graph_probe.get("store_probe_hits", [])
    report["notes"].extend(graph_probe.get("notes", []))

    report["likely_failure_reason"] = _infer_likely_failure_reason(report)
    logger.info(
        "FlowCanvas 结构采集完成 | mode=%s | likely_failure_reason=%s | node=%s | handle=%s | edge=%s | path=%s",
        report.get("editor_mode_guess"),
        report.get("likely_failure_reason"),
        report.get("node_count"),
        report.get("handle_count"),
        report.get("edge_count"),
        report.get("svg_path_count"),
    )
    return report


def _detect_editor_mode(frame: Frame) -> Dict[str, Any]:
    """编辑态识别：edit/view/loading/unknown + 证据。

    说明（重要）：
    - 当前是启发式识别，不是稳定协议判断；
    - 关键词与阈值（如 editHits>=2）是初始经验值，后续可按真实页面证据调整；
    - 若误判，应优先通过 inspection JSON 回放证据后再调词表。
    """
    raw = frame.evaluate(
        """() => {
            const text = ((document.body && document.body.innerText) || '').toLowerCase();
            const hit = (arr) => arr.filter((k) => text.includes(k));
            const editKw = ['保存', '发布', '撤销', '重做', '运行', '调试', '添加节点', '算子', '画布', 'workflow'];
            const viewKw = ['详情', '查看', '只读', 'overview', '概览'];
            const loadingKw = ['loading', '加载中', 'skeleton', 'spinner'];
            const editHits = hit(editKw);
            const viewHits = hit(viewKw);
            const loadingHits = hit(loadingKw);

            // 页面态枚举（启发式，可调整）：
            // - loading_mode：优先级最高，避免“加载中误判为查看态”
            // - edit_mode：需要足够编辑信号
            // - view_mode：有查看信号且缺少编辑信号
            // - unknown_mode：证据不足
            let mode = 'unknown_mode';
            if (loadingHits.length > 0) mode = 'loading_mode';
            else if (editHits.length >= 2) mode = 'edit_mode';
            else if (viewHits.length > 0 && editHits.length === 0) mode = 'view_mode';

            return {
                editor_mode_guess: mode,
                editor_mode_evidence: [
                    ...editHits.map((x) => `edit:${x}`),
                    ...viewHits.map((x) => `view:${x}`),
                ].slice(0, 20),
                loading_indicators: loadingHits.slice(0, 10),
            };
        }"""
    )
    if not isinstance(raw, dict):
        logger.warning("FlowCanvas 编辑态识别失败：evaluate 返回非 dict")
        return {}
    logger.info(
        "FlowCanvas 编辑态识别 | mode=%s | evidence_count=%s | loading_hits=%s",
        raw.get("editor_mode_guess"),
        len(raw.get("editor_mode_evidence", [])),
        raw.get("loading_indicators", []),
    )
    return raw


def _collect_candidate_root_containers(frame: Frame, limit: int) -> List[Dict[str, Any]]:
    raw = frame.evaluate(
        """(limit) => {
            const keys = ['workflow','flow','graph','dag','canvas','editor','vue-flow'];
            const all = Array.from(document.querySelectorAll('div,section,main,article'));
            const toBox = (el) => {
                const r = el.getBoundingClientRect();
                return { x:r.x, y:r.y, width:r.width, height:r.height };
            };
            const scored = all.map((el) => {
                const id = (el.id || '').toLowerCase();
                const cls = ((el.className || '').toString() || '').toLowerCase();
                const txt = (el.textContent || '').trim().slice(0, 120);
                const style = window.getComputedStyle(el);
                const area = Math.max(0, el.clientWidth * el.clientHeight);
                let score = 0;
                if (keys.some((k) => id.includes(k) || cls.includes(k))) score += 50;
                if (area > 120000) score += 20;
                if (['relative','absolute','sticky','fixed'].includes(style.position)) score += 5;
                if (style.overflow !== 'visible' || style.overflowX !== 'visible' || style.overflowY !== 'visible') score += 5;
                if (style.transform && style.transform !== 'none') score += 5;
                return {
                    score,
                    tag: el.tagName.toLowerCase(),
                    id: el.id || '',
                    class: (el.className || '').toString(),
                    stable_selector: el.id ? `#${el.id}` : ((el.className || '').toString().trim().split(/\\s+/).filter(Boolean)[0] ? `.${(el.className || '').toString().trim().split(/\\s+/).filter(Boolean)[0]}` : ''),
                    text_preview: txt,
                    bounding_box: toBox(el),
                };
            }).filter((x) => x.score > 0)
              .sort((a,b) => b.score - a.score)
              .slice(0, limit);
            return scored;
        }""",
        limit,
    )
    return raw if isinstance(raw, list) else []


def _collect_node_candidates(frame: Frame, limit: int) -> Dict[str, Any]:
    raw = frame.evaluate(
        """(limit) => {
            const selector = '.vue-flow__node,[class*="flow-node"],[class*="dag-node"],[class*="operator"],[class*="step"],[class*="task"],[id*="node"]';
            const all = Array.from(document.querySelectorAll(selector));
            const toData = (el, i) => {
                const data = {};
                for (const a of Array.from(el.attributes || [])) {
                    if (a.name.startsWith('data-')) data[a.name] = a.value;
                }
                const r = el.getBoundingClientRect();
                return {
                    index: i,
                    tag: (el.tagName || '').toLowerCase(),
                    id: el.id || '',
                    class: (el.className || '').toString(),
                    data_attrs: data,
                    text: (el.textContent || '').trim().slice(0, 120),
                    outerHTML_snippet: (el.outerHTML || '').slice(0, 500),
                    bounding_box: { x:r.x, y:r.y, width:r.width, height:r.height },
                };
            };
            const visible = all.filter((el) => {
                const r = el.getBoundingClientRect();
                return r.width >= 40 && r.height >= 20;
            });
            return {
                count: visible.length,
                samples: visible.slice(0, limit).map(toData),
            };
        }""",
        limit,
    )
    return raw if isinstance(raw, dict) else {"count": 0, "samples": []}


def _collect_handle_candidates(frame: Frame, limit: int) -> Dict[str, Any]:
    raw = frame.evaluate(
        """(limit) => {
            const selector = '.vue-flow__handle,[class*="handle"],[class*="port"],[class*="anchor"],[class*="connector"],[class*="endpoint"],[id*="handle"],[id*="port"]';
            const all = Array.from(document.querySelectorAll(selector));
            const guessRole = (cls) => {
                const c = cls.toLowerCase();
                if (c.includes('source')) return 'source';
                if (c.includes('target')) return 'target';
                return 'unknown';
            };
            const guessSide = (el, cls) => {
                const c = cls.toLowerCase();
                if (c.includes('left')) return 'left';
                if (c.includes('right')) return 'right';
                if (c.includes('top')) return 'top';
                if (c.includes('bottom')) return 'bottom';
                const pos = (el.getAttribute('data-handlepos') || '').toLowerCase();
                if (['left','right','top','bottom'].includes(pos)) return pos;
                return 'unknown';
            };
            const pickNodeHint = (el) => {
                let p = el.parentElement;
                for (let i = 0; i < 4 && p; i += 1) {
                    const id = p.getAttribute('data-id') || p.id || '';
                    const cls = (p.className || '').toString();
                    if (id || cls) return `${p.tagName.toLowerCase()}#${id}.${cls}`.slice(0, 100);
                    p = p.parentElement;
                }
                return '';
            };
            const toData = (el, i) => {
                const data = {};
                for (const a of Array.from(el.attributes || [])) {
                    if (a.name.startsWith('data-')) data[a.name] = a.value;
                }
                const cls = (el.className || '').toString();
                const r = el.getBoundingClientRect();
                return {
                    index: i,
                    tag: (el.tagName || '').toLowerCase(),
                    class: cls,
                    data_attrs: data,
                    role_guess: guessRole(cls),
                    side_guess: guessSide(el, cls),
                    parent_node_hint: pickNodeHint(el),
                    bounding_box: { x:r.x, y:r.y, width:r.width, height:r.height },
                };
            };
            const visible = all.filter((el) => {
                const r = el.getBoundingClientRect();
                return r.width >= 2 && r.height >= 2;
            });
            return {
                count: visible.length,
                samples: visible.slice(0, limit).map(toData),
            };
        }""",
        limit,
    )
    return raw if isinstance(raw, dict) else {"count": 0, "samples": []}


def _collect_edge_and_path_candidates(frame: Frame, limit: int) -> Dict[str, Any]:
    raw = frame.evaluate(
        """(limit) => {
            const edgeSelector = '.vue-flow__edge,[class*="edge"],[class*="connection"],[class*="link"],[id*="edge"],[id*="connection"]';
            const pathSelector = 'svg path,svg polyline,svg line';
            const edges = Array.from(document.querySelectorAll(edgeSelector));
            const strictEdges = Array.from(document.querySelectorAll('.vue-flow__edge'));
            const paths = Array.from(document.querySelectorAll(pathSelector));
            const attrs = (el) => {
                const data = {};
                for (const a of Array.from(el.attributes || [])) {
                    if (a.name.startsWith('data-')) data[a.name] = a.value;
                }
                return data;
            };
            const edgeSample = (el, i) => ({
                index: i,
                tag: (el.tagName || '').toLowerCase(),
                id: el.id || '',
                class: (el.className || '').toString(),
                data_attrs: attrs(el),
                outerHTML_snippet: (el.outerHTML || '').slice(0, 300),
            });
            return {
                edge_count: edges.length,
                strict_edge_count: strictEdges.length,
                svg_path_count: paths.length,
                edge_samples: edges.slice(0, limit).map(edgeSample),
                strict_edge_samples: strictEdges.slice(0, limit).map(edgeSample),
                path_samples: paths.slice(0, limit).map((el, i) => ({
                    index: i,
                    tag: (el.tagName || '').toLowerCase(),
                    id: el.id || '',
                    class: (el.className || '').toString(),
                    d_snippet: (el.getAttribute('d') || '').slice(0, 120),
                    outerHTML_snippet: (el.outerHTML || '').slice(0, 220),
                })),
            };
        }""",
        limit,
    )
    return raw if isinstance(raw, dict) else {
        "edge_count": 0,
        "strict_edge_count": 0,
        "svg_path_count": 0,
        "edge_samples": [],
        "strict_edge_samples": [],
        "path_samples": [],
    }


def _probe_graph_state_extended(frame: Frame) -> Dict[str, Any]:
    raw = frame.evaluate(
        """() => {
            const windowHits = [];
            const storeHits = [];
            const candidateKeys = [];
            const notes = [];
            const keys = Object.keys(window);
            const isInteresting = (k) => /^__/.test(k) || /store|graph|flow|dag|workflow|vue/i.test(k);
            for (const k of keys) {
                if (!isInteresting(k)) continue;
                try {
                    const v = window[k];
                    windowHits.push(`window.${k}`);
                    if (v && typeof v === 'object') {
                        const nested = Object.keys(v).slice(0, 60);
                        for (const nk of nested) {
                            const path = `window.${k}.${nk}`;
                            if (/store|graph|flow|dag|workflow|node|edge/i.test(nk)) candidateKeys.push(path);
                            if (/store/i.test(nk)) storeHits.push(path);
                        }
                    }
                } catch (e) {
                    notes.push(`probe_error:${k}`);
                }
            }
            return {
                candidate_graph_state_keys: Array.from(new Set(candidateKeys)).slice(0, 100),
                window_probe_hits: Array.from(new Set(windowHits)).slice(0, 120),
                store_probe_hits: Array.from(new Set(storeHits)).slice(0, 80),
                notes,
            };
        }"""
    )
    if not isinstance(raw, dict):
        return {
            "candidate_graph_state_keys": [],
            "window_probe_hits": [],
            "store_probe_hits": [],
            "notes": ["graph state extended probe failed"],
        }
    return raw


def _build_selector_hypotheses(roots: List[Dict[str, Any]]) -> List[str]:
    hypotheses: List[str] = []
    for item in roots[:10]:
        _id = (item.get("id") or "").strip()
        _cls = (item.get("class") or "").strip()
        if _id:
            hypotheses.append(f"#{_id}")
        if _cls:
            first = _cls.split()[0]
            if first:
                hypotheses.append(f".{first}")
    # 去重并限制长度
    uniq: List[str] = []
    seen = set()
    for h in hypotheses:
        if h not in seen:
            uniq.append(h)
            seen.add(h)
        if len(uniq) >= 20:
            break
    return uniq


def _infer_likely_failure_reason(report: Dict[str, Any]) -> str:
    """根据采集结果推测失败原因（启发式）。

    注意：这是诊断字段，不应作为强业务逻辑分支条件。
    后续可结合更多真实页面证据迭代该映射。
    """
    if not report.get("iframe_ok"):
        return "iframe_unavailable"
    mode = report.get("editor_mode_guess")
    if mode == "loading_mode":
        return "loading_not_finished"
    if mode == "view_mode":
        return "not_in_edit_mode"
    if report.get("node_count", 0) == 0 and report.get("handle_count", 0) == 0 and report.get("edge_count", 0) == 0:
        return "no_graph_structure_detected"
    # 有候选根容器但 canvas_root 未命中，通常是 selector 不匹配
    if report.get("candidate_root_containers"):
        return "selector_mismatch"
    return "unknown_reason"


__all__ = [
    "InspectorConfig",
    "FlowCanvasInspector",
    "inspect_flow_canvas",
    "inspect_flow_canvas_structure",
    "resolve_canvas_content_frame",
    "detect_canvas_root",
]

