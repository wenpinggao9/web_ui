"""Flow Canvas 节点移动：拖拽（mouse 轨迹）与键盘微调（nudge）。

基于 Guard、Analyzer。拖拽节点定位 **独立实现**（不调用 ``connector._resolve_node_with_fallback``），
避免 ``inspection_node_id`` 在 locator_count=0 时提前返回、无法回退；并与 ``inspector`` 使用同源宽松节点
query，避免仅 ``.vue-flow__node`` 窄选导致 count=0。

不包含连线与验证逻辑。

拖拽失败时允许以 ``nudge_flow_node`` 作为 **fallback**（代码内显式标注）。
"""

from __future__ import annotations

import logging
import math
import re
from typing import Any, Dict, Optional, Tuple

from playwright.sync_api import ElementHandle, Frame, Locator, Page

from src.ui.modules.flow_canvas.analyzer import analyze_flow_canvas
from src.ui.modules.flow_canvas.connector import _norm_node_text, _text_matches
from src.ui.modules.flow_canvas.guard import (
    build_flow_canvas_unavailable_message,
    check_flow_canvas_prerequisites,
)
from src.ui.modules.flow_canvas.inspector import (
    InspectorConfig,
    inspect_flow_canvas_structure,
    resolve_canvas_content_frame,
)

logger = logging.getLogger(__name__)

# 与 inspector 增强采集对齐：在默认 canvas_root 未命中时仍尝试定位「画布根」用于观测日志（非强门禁）
DRAG_ROOT_FALLBACK_SELECTORS: Tuple[str, ...] = (
    ".vue-flow",
    "#flow-canvas-root",
    "[data-testid='flow-canvas']",
    ".workflow-canvas-container",
    ".workflow-canvas",
    ".vue-flow__viewport",
    ".vue-flow__transformationpane",
    ".vue-flow__nodes",
)

# 与 inspector._collect_node_candidates 内 document.querySelectorAll 选择器对齐
BROAD_FLOW_NODE_SELECTOR = (
    '.vue-flow__node, [class*="flow-node"], [class*="dag-node"], '
    '[class*="operator"], [class*="step"], [class*="task"], [id*="node"]'
)

# 拖拽命中区域（优先级自上而下）
SELECTOR_NODE_HEADER = ".node-header"
SELECTOR_NODE_CONTENT = ".node-content"

# 成功判定：viewport 下 bbox 位移超过该阈值（像素）视为有效移动
DEFAULT_MOVE_THRESHOLD_PX = 2.0

# 主拖拽失败时，将像素位移换算为方向键步数的经验除数（fallback 用）
FALLBACK_NUDGE_PIXELS_PER_STEP = 10.0

# 拖拽 / 微调后的短暂等待，便于布局与 bbox 刷新
POST_ACTION_WAIT_MS = 120


def _probe_drag_root_for_log(
    frame: Frame,
    cfg: InspectorConfig,
    inspection: Dict[str, Any],
    *,
    log_prefix: str = "FlowCanvas drag",
) -> Tuple[str, str, int]:
    """仅用于日志：探测可选画布根；不阻塞拖拽。

    Returns:
        (chosen_selector, fallback_level, count) — 若未命中则为 ("", "none", 0)。
    """
    level1: Tuple[str, ...] = tuple(
        str(h).strip()
        for h in (inspection.get("selector_hypotheses") or [])[:20]
        if str(h).strip()
    )
    level2: Tuple[str, ...] = tuple(str(s) for s in (cfg.canvas_root_selectors or ()))
    level3 = DRAG_ROOT_FALLBACK_SELECTORS

    counts: list[str] = []
    chosen = ""
    chosen_cnt = 0
    fb_level = "none"

    def _scan_level(selectors: Tuple[str, ...], label: str) -> None:
        nonlocal chosen, chosen_cnt, fb_level
        for sel in selectors:
            try:
                c = frame.locator(sel).count()
            except Exception:
                c = -1
            counts.append(f"{sel}:{c}")
            if c > 0 and not chosen:
                chosen, chosen_cnt, fb_level = sel, c, label

    _scan_level(level1, "L1_inspection_hypothesis")
    if not chosen:
        _scan_level(level2, "L2_config_canvas_root")
    if not chosen:
        _scan_level(level3, "L3_fallback_list")

    detail = " | ".join(counts[:32])
    if chosen:
        logger.info(
            "%s root 探测 | chosen_selector=%s | count=%s | fallback_level=%s | selector_counts=%s",
            log_prefix,
            chosen,
            chosen_cnt,
            fb_level,
            detail,
        )
    else:
        logger.warning(
            "%s root 探测 | chosen_selector= | count=0 | fallback_level=none | "
            "未命中任何候选根容器（拖拽仍可按节点定位继续）| selector_counts=%s",
            log_prefix,
            detail,
        )
    return chosen, fb_level, chosen_cnt


def _read_node_transform_style(node_root: Locator) -> str:
    """读取节点根上 style/computed transform，供轻量辅助判定位移。"""
    try:
        h = node_root.element_handle()
        if not h:
            return ""
        raw = h.evaluate(
            """(el) => {
              const st = (el.style && el.style.transform) || '';
              const cs = window.getComputedStyle(el).transform || '';
              return (st && st !== 'none') ? st : cs;
            }"""
        )
        return str(raw or "").strip()
    except Exception:
        return ""


def _read_transform_from_element_handle(eh: ElementHandle) -> str:
    try:
        raw = eh.evaluate(
            """(el) => {
              const st = (el.style && el.style.transform) || '';
              const cs = window.getComputedStyle(el).transform || '';
              return (st && st !== 'none') ? st : cs;
            }"""
        )
        return str(raw or "").strip()
    except Exception:
        return ""


def _safe_bbox_element_handle(eh: ElementHandle) -> Optional[dict]:
    """与 Locator.bounding_box 一致：页面视口坐标，适用于 iframe 内节点。"""
    try:
        b = eh.bounding_box()
        if not b or b.get("width", 0) <= 0 or b.get("height", 0) <= 0:
            return None
        return b
    except Exception:
        return None


def _log_frame_context(frame: Frame, log_prefix: str) -> None:
    """与 inspection 同源：确认当前拖拽使用的即画布 iframe 的 content frame。"""
    try:
        url = frame.url or ""
    except Exception:
        url = ""
    try:
        name = getattr(frame, "name", None) or ""
    except Exception:
        name = ""
    logger.info(
        "%s frame 上下文 | frame_url=%s | frame_name=%r | （应与 inspect_flow_canvas_structure 使用同一 iframe）",
        log_prefix,
        url,
        name,
    )


def _sample_data_id_from_sample(sample: Dict[str, Any]) -> str:
    attrs = sample.get("data_attrs") or {}
    return str(attrs.get("data-id") or sample.get("data-id") or "").strip()


def _try_locate_by_text_scan(
    frame: Frame,
    wanted: str,
    broad: str,
    log_prefix: str,
    step: str,
) -> Tuple[Optional[Locator], int]:
    """在当前 frame 内用宽松 selector 枚举节点，按 ``_text_matches`` 与 wanted 比对。"""
    try:
        nodes = frame.locator(broad)
        n = nodes.count()
    except Exception as exc:
        logger.warning("%s 节点定位 %s | broad_selector=%s | locator_count=error | err=%s", log_prefix, step, broad, exc)
        return None, -1
    logger.info("%s 节点定位 %s | broad_selector=%s | locator_count=%s", log_prefix, step, broad, n)
    for i in range(n):
        node = nodes.nth(i)
        try:
            inner = (node.inner_text(timeout=5000) or "").strip()
        except Exception:
            inner = ""
        if _text_matches(wanted, inner):
            logger.info(
                "%s 节点定位命中 | step=%s | source=text_match_dom | index=%s | inner_preview=%r",
                log_prefix,
                step,
                i,
                inner[:200],
            )
            return node, n
    return None, n


def _try_locate_by_has_text(
    frame: Frame,
    broad: str,
    needle: str,
    log_prefix: str,
    step: str,
) -> Tuple[Optional[Locator], int]:
    """子串 has_text（取 needle 前 120 字符避免过长）。"""
    if not needle.strip():
        return None, 0
    short = needle.strip()[:120]
    try:
        loc = frame.locator(broad).filter(has_text=re.compile(re.escape(short), re.IGNORECASE))
        c = loc.count()
    except Exception as exc:
        logger.warning("%s 节点定位 %s | has_text | err=%s", log_prefix, step, exc)
        return None, 0
    logger.info("%s 节点定位 %s | has_text | needle_preview=%r | locator_count=%s", log_prefix, step, short, c)
    if c > 0:
        return loc.first, c
    return None, c


def _try_locate_by_data_id(
    frame: Frame,
    node_id: str,
    cfg: InspectorConfig,
    log_prefix: str,
    step: str,
) -> Tuple[Optional[Locator], int]:
    if not node_id:
        return None, 0
    safe = node_id.replace("\\", "\\\\").replace('"', '\\"')
    # 先全局 data-id（不绑 vue-flow 层级）
    try:
        loc = frame.locator(f'[data-id="{safe}"]')
        c = loc.count()
    except Exception as exc:
        logger.warning("%s 节点定位 %s | data-id | err=%s", log_prefix, step, exc)
        return None, 0
    logger.info("%s 节点定位 %s | selector=[data-id] | locator_count=%s | node_id=%s", log_prefix, step, c, node_id)
    if c > 0:
        return loc.first, c
    try:
        loc2 = frame.locator(f'{cfg.node_selector}[data-id="{safe}"]')
        c2 = loc2.count()
    except Exception:
        c2 = 0
    logger.info("%s 节点定位 %s | selector=%s[data-id] | locator_count=%s", log_prefix, step, cfg.node_selector, c2)
    if c2 > 0:
        return loc2.first, c2
    return None, 0


def _try_locate_via_evaluate_shell_handle(
    frame: Frame,
    wanted: str,
    broad: str,
    log_prefix: str,
    step: str,
) -> Tuple[Optional[ElementHandle], Dict[str, Any]]:
    """与 document.querySelectorAll 同源命中元素，用 evaluate_handle 取真实 DOM，再回溯到可拖拽壳。

    文本匹配使用 Python ``_text_matches`` 与 L1 一致；避免 ``locator.nth(i)`` 与 querySelectorAll 错位。
    """
    meta: Dict[str, Any] = {"preview": "", "dom_node_count": 0, "matched_index": -1}
    try:
        rows = frame.evaluate(
            """(sel) => {
                const nodes = Array.from(document.querySelectorAll(sel));
                return nodes.map((el, i) => ({
                    index: i,
                    text: ((el.innerText || '') + '').trim().slice(0, 800),
                }));
            }""",
            broad,
        )
    except Exception as exc:
        logger.warning("%s 节点定位 %s | evaluate_list | err=%s", log_prefix, step, exc)
        return None, meta

    if not isinstance(rows, list):
        return None, meta
    meta["dom_node_count"] = len(rows)
    logger.info("%s 节点定位 %s | evaluate_handle_shell | querySelectorAll_count=%s", log_prefix, step, len(rows))

    hit_idx = -1
    for row in rows:
        if not isinstance(row, dict):
            continue
        text = str(row.get("text") or "")
        if _text_matches(wanted, text):
            hit_idx = int(row.get("index", -1))
            break

    if hit_idx < 0:
        logger.warning("%s 节点定位 %s | evaluate_handle_shell | _text_matches 无命中", log_prefix, step)
        return None, meta
    meta["matched_index"] = hit_idx

    try:
        js_handle = frame.evaluate_handle(
            """([sel, idx]) => {
                const nodes = Array.from(document.querySelectorAll(sel));
                const start = nodes[idx];
                if (!start) return null;
                function pickShell(el) {
                  let cur = el;
                  let best = el;
                  let bestArea = 0;
                  for (let i = 0; i < 10 && cur; i++) {
                    const r = cur.getBoundingClientRect();
                    const area = Math.max(0, r.width * r.height);
                    const cls = ((cur.className || '') + '').toString().toLowerCase();
                    const did = (cur.getAttribute('data-id') || '').trim();
                    if (area > bestArea && r.width >= 40 && r.height >= 18) {
                      bestArea = area;
                      best = cur;
                    }
                    if (did && r.width >= 48 && r.height >= 20) {
                      return cur;
                    }
                    if (/flow|node|card|operator|task|step|dag|vue|workflow|react-flow/.test(cls) &&
                        r.width >= 48 && r.height >= 20) {
                      return cur;
                    }
                    cur = cur.parentElement;
                  }
                  return best;
                }
                return pickShell(start);
            }""",
            [broad, hit_idx],
        )
    except Exception as exc:
        logger.warning("%s 节点定位 %s | evaluate_handle_shell | err=%s", log_prefix, step, exc)
        return None, meta

    el = js_handle.as_element()
    if el is None:
        logger.warning("%s 节点定位 %s | evaluate_handle_shell | as_element returned None", log_prefix, step)
        return None, meta

    try:
        preview = str(el.evaluate("el => ((el.innerText || '') + '').trim().slice(0, 400)") or "")
    except Exception:
        preview = ""
    meta["preview"] = preview
    logger.info(
        "%s 节点定位命中 | step=%s | source=evaluate_handle_shell | index=%s | preview=%r",
        log_prefix,
        step,
        hit_idx,
        preview[:200],
    )
    return el, meta


def _resolve_node_for_move(
    page: Page,
    frame: Frame,
    node_text: str,
    cfg: InspectorConfig,
    *,
    log_prefix: str = "FlowCanvas drag",
    probe_root: bool = True,
) -> Tuple[Optional[Locator], Dict[str, Any]]:
    """拖拽 / nudge 专用：优先 **当前 frame 真实 DOM 文本**，inspection node_id 仅降级；不调用 connector 主解析链。"""
    meta: Dict[str, Any] = {
        "wanted_norm": _norm_node_text(node_text or ""),
        "source": "",
        "reason": "",
    }
    _log_frame_context(frame, log_prefix)

    inspection = inspect_flow_canvas_structure(page, cfg)
    if probe_root:
        _probe_drag_root_for_log(frame, cfg, inspection, log_prefix=log_prefix)

    wanted = (node_text or "").strip()
    if not wanted:
        meta["reason"] = "empty_node_text"
        return None, meta

    broad = BROAD_FLOW_NODE_SELECTOR

    # 1) 真实 DOM：宽松 selector + 文本归一化匹配（首选，不依赖 inspection data-id）
    loc, nscan = _try_locate_by_text_scan(frame, wanted, broad, log_prefix, "L1_text_match_dom")
    if loc is not None:
        meta["source"] = "text_match_dom"
        meta["reason"] = "ok"
        logger.info("%s 节点反查汇总 | wanted_raw=%r | resolve_source=%s | locator_count_scan=%s", log_prefix, wanted, meta["source"], nscan)
        return loc, meta

    # 2) inspection 中已匹配的样本文本：用整段 matched 文案再 has_text / 再扫一遍
    samples = inspection.get("node_samples") or []
    matched_full: Optional[str] = None
    matched_id_for_text: str = ""
    for sample in samples[:24]:
        if not isinstance(sample, dict):
            continue
        st = str(sample.get("text") or "")
        if _text_matches(wanted, st):
            matched_full = st
            matched_id_for_text = _sample_data_id_from_sample(sample)
            break

    if matched_full:
        loc_ht, cnt_ht = _try_locate_by_has_text(frame, broad, matched_full, log_prefix, "L2_matched_text_has_text")
        if loc_ht is not None:
            meta["source"] = "matched_text_inspection"
            meta["reason"] = "ok"
            logger.info(
                "%s 节点反查汇总 | wanted_raw=%r | resolve_source=%s | locator_count=%s",
                log_prefix,
                wanted,
                meta["source"],
                cnt_ht,
            )
            return loc_ht, meta
        loc2, n2 = _try_locate_by_text_scan(frame, matched_full, broad, log_prefix, "L2b_matched_text_scan")
        if loc2 is not None:
            meta["source"] = "matched_text_scan"
            meta["reason"] = "ok"
            logger.info("%s 节点反查汇总 | wanted_raw=%r | resolve_source=%s | count=%s", log_prefix, wanted, meta["source"], n2)
            return loc2, meta

    # 3) data-id 回查（降级；仅在与 wanted 匹配的 sample 上尝试）
    if matched_id_for_text:
        loc_id, cnt_id = _try_locate_by_data_id(frame, matched_id_for_text, cfg, log_prefix, "L3_data_id")
        if loc_id is not None:
            meta["source"] = "node_id"
            meta["reason"] = "ok"
            logger.info("%s 节点反查汇总 | wanted_raw=%r | resolve_source=%s | locator_count=%s", log_prefix, wanted, meta["source"], cnt_id)
            return loc_id, meta

    # 4) evaluate_handle + 回溯壳（与 querySelectorAll 同一 DOM，ElementHandle.bounding_box 可落地）
    eh, ev_meta = _try_locate_via_evaluate_shell_handle(frame, wanted, broad, log_prefix, "L4_scan_compare")
    if eh is not None:
        meta["source"] = "scan_compare"
        meta["reason"] = "ok"
        meta["drag_target"] = {"kind": "element_handle", "handle": eh}
        meta["evaluate_preview"] = ev_meta.get("preview", "")
        logger.info(
            "%s 节点反查汇总 | wanted_raw=%r | resolve_source=%s | querySelectorAll_count=%s",
            log_prefix,
            wanted,
            meta["source"],
            ev_meta.get("dom_node_count"),
        )
        return None, meta

    meta["reason"] = "all_drag_resolve_strategies_missed"
    logger.warning(
        "%s 节点反查失败 | wanted_raw=%r | wanted_norm=%s | inspection_sample_count=%s",
        log_prefix,
        wanted,
        meta["wanted_norm"],
        len(samples),
    )
    return None, meta


def _preflight_canvas(
    page: Page, config: Optional[InspectorConfig]
) -> Tuple[bool, str, Optional[Frame]]:
    """统一前置：严格门禁 + 能力分析 + 取画布 iframe Frame。

    Returns:
        (ok, message_or_empty, frame)：失败时 frame 为 ``None``。
    """
    cfg = config or InspectorConfig()
    gr = check_flow_canvas_prerequisites(page, cfg)
    if not gr["ok"]:
        return False, build_flow_canvas_unavailable_message(gr["reason"]), None

    an_ok, an_payload = analyze_flow_canvas(page, cfg)
    if not an_ok:
        return False, str(an_payload), None
    if not isinstance(an_payload, dict) or not an_payload.get("can_drag_nodes"):
        return False, "画布分析：当前不满足 can_drag_nodes，跳过节点移动", None

    frame, _reason = resolve_canvas_content_frame(page, cfg)
    if not frame:
        return False, build_flow_canvas_unavailable_message("no_iframe"), None

    return True, "", frame


def _pick_drag_hit_area(node_root: Locator) -> Tuple[Locator, str]:
    """拖拽起点：``.node-header`` > ``.node-content`` > 节点根。"""
    header = node_root.locator(SELECTOR_NODE_HEADER)
    if header.count() > 0:
        return header.first, "node-header"
    content = node_root.locator(SELECTOR_NODE_CONTENT)
    if content.count() > 0:
        return content.first, "node-content"
    return node_root, "node-root"


def _bbox_center(box: dict) -> Tuple[float, float]:
    return (
        box["x"] + box["width"] / 2.0,
        box["y"] + box["height"] / 2.0,
    )


def _bbox_shift_px(before: dict, after: dict) -> float:
    """计算 bbox 左上角位移模长（像素）。"""
    dx = after["x"] - before["x"]
    dy = after["y"] - before["y"]
    return float(math.hypot(dx, dy))


def _safe_bbox(loc: Locator) -> Optional[dict]:
    try:
        b = loc.bounding_box(timeout=5000)
        if not b or b.get("width", 0) <= 0 or b.get("height", 0) <= 0:
            return None
        return b
    except Exception:
        return None


def _pixels_to_fallback_nudge_steps(dx: float, dy: float) -> Tuple[int, int]:
    """将像素位移近似为方向键步数（仅用于 drag 失败后的 fallback）。"""
    sx = int(round(dx / FALLBACK_NUDGE_PIXELS_PER_STEP))
    sy = int(round(dy / FALLBACK_NUDGE_PIXELS_PER_STEP))
    # 若像素很小但非零，至少给一步，避免 fallback 空跑
    if sx == 0 and sy == 0 and (abs(dx) >= 0.5 or abs(dy) >= 0.5):
        if abs(dx) >= abs(dy):
            sx = 1 if dx > 0 else -1 if dx < 0 else 0
            if sx == 0 and dy != 0:
                sy = 1 if dy > 0 else -1
        else:
            sy = 1 if dy > 0 else -1 if dy < 0 else 0
            if sy == 0 and dx != 0:
                sx = 1 if dx > 0 else -1
    return sx, sy


def _send_arrow_steps(page: Page, dx_steps: int, dy_steps: int) -> None:
    """按步数发送方向键（正为右/下，负为左/上）。"""
    if dx_steps > 0:
        for _ in range(dx_steps):
            page.keyboard.press("ArrowRight")
    elif dx_steps < 0:
        for _ in range(-dx_steps):
            page.keyboard.press("ArrowLeft")
    if dy_steps > 0:
        for _ in range(dy_steps):
            page.keyboard.press("ArrowDown")
    elif dy_steps < 0:
        for _ in range(-dy_steps):
            page.keyboard.press("ArrowUp")


def _nudge_flow_node_by_element_handle(
    page: Page,
    eh: ElementHandle,
    node_text: str,
    dx_steps: int,
    dy_steps: int,
    *,
    threshold_px: float = DEFAULT_MOVE_THRESHOLD_PX,
) -> Tuple[bool, str]:
    """在无法得到可用 Locator.bounding_box 时，对已解析的 ElementHandle 做 nudge。"""
    try:
        eh.scroll_into_view_if_needed(timeout=5000)
    except Exception:
        pass
    bbox_before = _safe_bbox_element_handle(eh)
    if not bbox_before:
        return False, "nudge_flow_node 失败：无法读取节点 bbox（before）"
    cx = bbox_before["x"] + bbox_before["width"] / 2.0
    cy = bbox_before["y"] + bbox_before["height"] / 2.0
    page.mouse.click(cx, cy, timeout=5000)
    page.keyboard.press("Space")
    page.wait_for_timeout(50)
    _send_arrow_steps(page, dx_steps, dy_steps)
    page.wait_for_timeout(POST_ACTION_WAIT_MS)
    bbox_after = _safe_bbox_element_handle(eh)
    if not bbox_after:
        return False, "nudge_flow_node 失败：无法读取节点 bbox（after）"
    shift = _bbox_shift_px(bbox_before, bbox_after)
    logger.info(
        "FlowCanvas nudge (element_handle) | node=%s | shift_px=%.2f | threshold=%.2f",
        node_text,
        shift,
        threshold_px,
    )
    if shift <= threshold_px:
        return (
            False,
            f"nudge_flow_node 失败：位移 {shift:.2f}px 未超过阈值 {threshold_px}px（before/after bbox 几乎无变化）",
        )
    return (
        True,
        f"nudge_flow_node 成功：bbox 位移约 {shift:.2f}px（element_handle 中心激活，步数 dx={dx_steps}, dy={dy_steps}）",
    )


def _drag_flow_node_by_element_handle(
    page: Page,
    eh: ElementHandle,
    node_text: str,
    dx: float,
    dy: float,
    *,
    config: Optional[InspectorConfig] = None,
    threshold_px: float = DEFAULT_MOVE_THRESHOLD_PX,
) -> Tuple[bool, str]:
    """用 evaluate_handle 得到的节点壳执行鼠标拖拽（不依赖 Locator.bounding_box）。"""
    cfg = config or InspectorConfig()
    try:
        eh.scroll_into_view_if_needed(timeout=5000)
    except Exception:
        pass

    bbox_before = _safe_bbox_element_handle(eh)
    if not bbox_before:
        logger.warning(
            "FlowCanvas drag bbox 不可用原因 | source=evaluate_handle_shell | visible=n/a | rect=None",
        )
        return False, "drag_flow_node 失败：无法读取节点 bbox（before）"

    cx = bbox_before["x"] + bbox_before["width"] / 2.0
    cy = bbox_before["y"] + bbox_before["height"] / 2.0
    logger.info(
        "FlowCanvas drag bbox 来源 | source=evaluate_handle_shell | x=%.2f | y=%.2f | w=%.2f | h=%.2f",
        bbox_before["x"],
        bbox_before["y"],
        bbox_before["width"],
        bbox_before["height"],
    )
    logger.info(
        "FlowCanvas drag center | cx=%.2f | cy=%.2f | dx=%.2f | dy=%.2f",
        cx,
        cy,
        dx,
        dy,
    )

    transform_before = _read_transform_from_element_handle(eh)
    page.mouse.move(cx, cy)
    page.mouse.down()
    page.mouse.move(cx + dx, cy + dy, steps=12)
    page.mouse.up()
    page.wait_for_timeout(POST_ACTION_WAIT_MS)

    bbox_after = _safe_bbox_element_handle(eh)
    if not bbox_after:
        return False, "drag_flow_node 失败：无法读取节点 bbox（after）"

    shift = _bbox_shift_px(bbox_before, bbox_after)
    transform_after = _read_transform_from_element_handle(eh)
    delta_x = bbox_after["x"] - bbox_before["x"]
    delta_y = bbox_after["y"] - bbox_before["y"]
    moved_ok_bbox = shift > threshold_px
    transform_changed = transform_before != transform_after
    moved_ok = moved_ok_bbox or transform_changed

    logger.info(
        "FlowCanvas drag after verify | bbox_before=%s | bbox_after=%s | delta=(%.2f,%.2f) | shift_px=%.2f | "
        "transform_before=%r | transform_after=%r | moved_ok_bbox=%s | moved_ok=%s",
        bbox_before,
        bbox_after,
        delta_x,
        delta_y,
        shift,
        transform_before,
        transform_after,
        moved_ok_bbox,
        moved_ok,
    )

    if moved_ok:
        extra = ""
        if not moved_ok_bbox and transform_changed:
            extra = "（bbox 未过阈值，但 transform 有变化）"
        return (
            True,
            f"drag_flow_node 成功：位移证据 shift≈{shift:.2f}px{extra}（evaluate_handle_shell，向量=({dx:.1f},{dy:.1f})）",
        )

    fsx, fsy = _pixels_to_fallback_nudge_steps(dx, dy)
    logger.warning(
        "FlowCanvas drag 触发 nudge fallback | node=%s | shift_px=%.2f | fallback_dx_steps=%s | fallback_dy_steps=%s",
        node_text,
        shift,
        fsx,
        fsy,
    )
    fb_ok, fb_msg = _nudge_flow_node_by_element_handle(
        page,
        eh,
        node_text,
        fsx,
        fsy,
        threshold_px=threshold_px,
    )
    if fb_ok:
        return (
            True,
            f"drag_flow_node：主路径位移仅 {shift:.2f}px 未达阈值 {threshold_px}px；"
            f"已启用 nudge FALLBACK（步数 dx={fsx}, dy={fsy}）成功。详情：{fb_msg}",
        )
    return (
        False,
        f"drag_flow_node 失败：主路径位移 {shift:.2f}px 未达阈值 {threshold_px}px；"
        f"nudge FALLBACK 仍失败：{fb_msg}",
    )


def nudge_flow_node(
    page: Page,
    node_text: str,
    dx_steps: int,
    dy_steps: int,
    *,
    config: Optional[InspectorConfig] = None,
    threshold_px: float = DEFAULT_MOVE_THRESHOLD_PX,
) -> Tuple[bool, str]:
    """键盘微调节点位置（方向键）。

    流程：定位节点 → 优先点击 header/content/根 → **Space** 激活 → 方向键步进 →
    **bbox 前后对比**（以节点根 ``.vue-flow__node`` 为准），位移不超过阈值则失败。

    Args:
        node_text: 与画布节点解析链一致的匹配文本（inspection 优先，见 ``_resolve_node_for_move``）。
        dx_steps: 水平步数（正向右，负向左）。
        dy_steps: 垂直步数（正向下，负向上）。
        threshold_px: 判定「发生位移」的最小像素模长。
    """
    cfg = config or InspectorConfig()
    ok, msg, frame = _preflight_canvas(page, cfg)
    if not ok or frame is None:
        return False, msg

    if dx_steps == 0 and dy_steps == 0:
        return False, "nudge_flow_node 失败：dx_steps 与 dy_steps 均为 0，无有效微调"

    node_loc, res = _resolve_node_for_move(
        page,
        frame,
        node_text,
        cfg,
        log_prefix="FlowCanvas nudge",
        probe_root=False,
    )
    dt = res.get("drag_target") or {}
    if dt.get("kind") == "element_handle":
        eh = dt.get("handle")
        if eh is None:
            return False, "nudge_flow_node 失败：drag_target 无效"
        return _nudge_flow_node_by_element_handle(
            page,
            eh,
            node_text,
            dx_steps,
            dy_steps,
            threshold_px=threshold_px,
        )
    if node_loc is None:
        return False, f"nudge_flow_node 失败：未找到节点（{res.get('reason', 'unknown')}）"

    node_root = node_loc
    try:
        node_root.scroll_into_view_if_needed(timeout=5000)
    except Exception:
        pass

    bbox_before = _safe_bbox(node_root)
    if not bbox_before:
        return False, "nudge_flow_node 失败：无法读取节点 bbox（before）"

    click_target, hit_role = _pick_drag_hit_area(node_root)
    try:
        click_target.click(timeout=5000)
    except Exception as exc:
        return False, f"nudge_flow_node 失败：点击激活区域异常（{hit_role}）: {exc}"

    page.keyboard.press("Space")
    page.wait_for_timeout(50)
    _send_arrow_steps(page, dx_steps, dy_steps)
    page.wait_for_timeout(POST_ACTION_WAIT_MS)

    bbox_after = _safe_bbox(node_root)
    if not bbox_after:
        return False, "nudge_flow_node 失败：无法读取节点 bbox（after）"

    shift = _bbox_shift_px(bbox_before, bbox_after)
    logger.info(
        "FlowCanvas nudge 位移检测 | node=%s | hit=%s | dx_steps=%s | dy_steps=%s | shift_px=%.2f | threshold=%.2f",
        node_text,
        hit_role,
        dx_steps,
        dy_steps,
        shift,
        threshold_px,
    )
    if shift <= threshold_px:
        return (
            False,
            f"nudge_flow_node 失败：位移 {shift:.2f}px 未超过阈值 {threshold_px}px（before/after bbox 几乎无变化）",
        )

    return (
        True,
        f"nudge_flow_node 成功：bbox 位移约 {shift:.2f}px（命中区域={hit_role}，步数 dx={dx_steps}, dy={dy_steps}）",
    )


def drag_flow_node(
    page: Page,
    node_text: str,
    dx: float,
    dy: float,
    *,
    config: Optional[InspectorConfig] = None,
    threshold_px: float = DEFAULT_MOVE_THRESHOLD_PX,
) -> Tuple[bool, str]:
    """在工作流画布上拖拽节点（Playwright 原生 mouse 轨迹）。

    拖拽起点：``.node-header`` > ``.node-content`` > 节点根；位移量为 ``(dx, dy)`` 像素（viewport）。

    成功判定：节点根 ``bounding_box()`` 位移为主；若不足，可辅以 ``transform`` 变化（轻量证据）。

    若主路径未达阈值，将 **显式** 调用 `nudge_flow_node` 作为 fallback（见代码内 ``# region FALLBACK``）。
    """
    cfg = config or InspectorConfig()
    ok, msg, frame = _preflight_canvas(page, cfg)
    if not ok or frame is None:
        return False, msg

    if abs(dx) < 1e-6 and abs(dy) < 1e-6:
        return False, "drag_flow_node 失败：dx、dy 均为 0，无有效拖拽向量"

    node_loc, res_meta = _resolve_node_for_move(
        page,
        frame,
        node_text,
        cfg,
        log_prefix="FlowCanvas drag",
        probe_root=True,
    )
    dt = res_meta.get("drag_target") or {}
    if dt.get("kind") == "element_handle":
        eh = dt.get("handle")
        if eh is None:
            return False, "drag_flow_node 失败：内部错误 drag_target 无效"
        return _drag_flow_node_by_element_handle(
            page,
            eh,
            node_text,
            dx,
            dy,
            config=cfg,
            threshold_px=threshold_px,
        )
    if node_loc is None:
        return False, f"drag_flow_node 失败：未找到节点（{res_meta.get('reason', 'unknown')}）"

    node_root = node_loc
    try:
        node_root.scroll_into_view_if_needed(timeout=5000)
    except Exception:
        pass

    drag_area, drag_role = _pick_drag_hit_area(node_root)
    bbox_before = _safe_bbox(node_root)
    if not bbox_before:
        return False, "drag_flow_node 失败：无法读取节点 bbox（before）"

    area_box = _safe_bbox(drag_area)
    if not area_box:
        return False, "drag_flow_node 失败：无法读取拖拽区域 bbox"

    transform_before = _read_node_transform_style(node_root)
    logger.info(
        "FlowCanvas drag 起拖区域选择 | start_region=%s | drag_bbox=%s | node_bbox_before=%s",
        drag_role,
        area_box,
        bbox_before,
    )

    sx, sy = _bbox_center(area_box)
    page.mouse.move(sx, sy)
    page.mouse.down()
    page.mouse.move(sx + dx, sy + dy)
    page.mouse.up()
    page.wait_for_timeout(POST_ACTION_WAIT_MS)

    bbox_after = _safe_bbox(node_root)
    if not bbox_after:
        return False, "drag_flow_node 失败：无法读取节点 bbox（after）"

    shift = _bbox_shift_px(bbox_before, bbox_after)
    transform_after = _read_node_transform_style(node_root)
    delta_x = bbox_after["x"] - bbox_before["x"]
    delta_y = bbox_after["y"] - bbox_before["y"]
    moved_ok_bbox = shift > threshold_px
    transform_changed = transform_before != transform_after
    moved_ok = moved_ok_bbox or transform_changed

    logger.info(
        "FlowCanvas drag verify | bbox_before=%s | bbox_after=%s | delta_x=%.2f | delta_y=%.2f | "
        "shift_px=%.2f | transform_before=%r | transform_after=%r | moved_ok_bbox=%s | moved_ok=%s",
        bbox_before,
        bbox_after,
        delta_x,
        delta_y,
        shift,
        transform_before,
        transform_after,
        moved_ok_bbox,
        moved_ok,
    )
    if moved_ok:
        extra = ""
        if not moved_ok_bbox and transform_changed:
            extra = "（bbox 未过阈值，但 transform 有变化）"
        return (
            True,
            f"drag_flow_node 成功：位移证据 shift≈{shift:.2f}px{extra}（拖拽命中={drag_role}，向量=({dx:.1f},{dy:.1f})）",
        )

    # region FALLBACK — 主拖拽未达阈值时，使用键盘微调作为轻量兜底（非默认主路径）
    fsx, fsy = _pixels_to_fallback_nudge_steps(dx, dy)
    logger.warning(
        "FlowCanvas drag 触发 nudge fallback | node=%s | shift_px=%.2f | fallback_dx_steps=%s | fallback_dy_steps=%s",
        node_text,
        shift,
        fsx,
        fsy,
    )
    fb_ok, fb_msg = nudge_flow_node(
        page,
        node_text,
        fsx,
        fsy,
        config=cfg,
        threshold_px=threshold_px,
    )
    if fb_ok:
        return (
            True,
            f"drag_flow_node：主路径位移仅 {shift:.2f}px 未达阈值 {threshold_px}px；"
            f"已启用 nudge FALLBACK（步数 dx={fsx}, dy={fsy}）成功。详情：{fb_msg}",
        )
    return (
        False,
        f"drag_flow_node 失败：主路径位移 {shift:.2f}px 未达阈值 {threshold_px}px；"
        f"nudge FALLBACK 仍失败：{fb_msg}",
    )
    # endregion FALLBACK


__all__ = [
    "DEFAULT_MOVE_THRESHOLD_PX",
    "drag_flow_node",
    "nudge_flow_node",
]
