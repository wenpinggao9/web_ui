"""Flow Canvas experimental connect."""

from __future__ import annotations

import logging
import re
from typing import Any, Dict, List, Optional, Tuple

from playwright.sync_api import Frame, Locator, Page

from src.ui.modules.flow_canvas.analyzer import analyze_flow_canvas
from src.ui.modules.flow_canvas.connection_primitives import (
    HandleDiscoveryResult,
    HandleInfo,
    compute_node_edge_anchors,
    discover_handles_on_node,
    edge_baseline_from_inspection,
)
from src.ui.modules.flow_canvas.guard import build_flow_canvas_unavailable_message, check_flow_canvas_prerequisites
from src.ui.modules.flow_canvas.inspector import InspectorConfig, inspect_flow_canvas_structure, resolve_canvas_content_frame
from src.ui.modules.flow_canvas.node_resolver import resolve_flow_node
from src.ui.modules.flow_canvas.verifier import verify_flow_connection

logger = logging.getLogger(__name__)
FLOW_CANVAS_EXPERIMENTAL = "[flow_canvas_experimental]"
POST_CONNECT_WAIT_MS = 220
NODE_TEXT_ALIASES = {
    "start": {"start", "开始", "起点", "起始", "入口"},
    "end": {"end", "结束", "终点", "出口"},
}
_ALIAS_GROUPS = [
    NODE_TEXT_ALIASES["start"],
    NODE_TEXT_ALIASES["end"],
]
_ZW_RE = re.compile(r"[\u200b\u200c\u200d\ufeff]")
_PREFIX_RE = re.compile(r"^(?:节点|node)\s*[:：]\s*", re.IGNORECASE)


def _node_dom_id_hint(node: Locator) -> Optional[str]:
    try:
        eh = node.element_handle()
        if not eh:
            return None
        raw = eh.evaluate("(el) => (el.getAttribute('data-id') || el.getAttribute('id') || '').trim()")
        return raw if isinstance(raw, str) and raw else None
    except Exception:
        return None


def _preflight_connect(page: Page, config: Optional[InspectorConfig]) -> Tuple[bool, str, Optional[Frame]]:
    cfg = config or InspectorConfig()
    gr = check_flow_canvas_prerequisites(page, cfg, action_type="connect_flow_nodes")
    if not gr["ok"]:
        return False, build_flow_canvas_unavailable_message(gr["reason"]), None
    an_ok, an_payload = analyze_flow_canvas(page, cfg)
    if not an_ok:
        return False, str(an_payload), None
    if not isinstance(an_payload, dict) or not an_payload.get("can_attempt_connection"):
        return False, f"{FLOW_CANVAS_EXPERIMENTAL} 画布分析：can_attempt_connection=false，无法尝试连线（节点数或结构不足）", None
    frame, _ = resolve_canvas_content_frame(page, cfg)
    if not frame:
        return False, build_flow_canvas_unavailable_message("no_iframe"), None
    return True, "", frame


def _score_source_out_handle(h: HandleInfo) -> int:
    s = 10 if h["role_guess"] == "source" else 0
    side = h["side_guess"]
    return s + (5 if side == "right" else 4 if side == "bottom" else 2 if side == "top" else 1 if side == "left" else 0)


def _score_target_in_handle(h: HandleInfo) -> int:
    s = 10 if h["role_guess"] == "target" else 0
    side = h["side_guess"]
    return s + (5 if side == "left" else 4 if side == "top" else 2 if side == "bottom" else 1 if side == "right" else 0)


def _pick_best_source_handle(handles: List[HandleInfo]) -> Optional[HandleInfo]:
    ranked = sorted(handles, key=_score_source_out_handle, reverse=True)
    return next((h for h in ranked if h.get("bbox")), None)


def _pick_best_target_handle(handles: List[HandleInfo]) -> Optional[HandleInfo]:
    ranked = sorted(handles, key=_score_target_in_handle, reverse=True)
    return next((h for h in ranked if h.get("bbox")), None)


def _bbox_center_xy(bbox: dict) -> Tuple[float, float]:
    return (bbox["x"] + bbox["width"] / 2.0, bbox["y"] + bbox["height"] / 2.0)


def _mouse_drag_line(page: Page, x1: float, y1: float, x2: float, y2: float) -> None:
    page.mouse.move(x1, y1)
    page.mouse.down()
    page.mouse.move(x2, y2)
    page.mouse.up()


def _attempt_summary(attempts: List[dict]) -> str:
    return " | ".join(
        f"{x.get('id','?')}:{x.get('status','unknown')}" + (f"({x.get('reason')})" if x.get("reason") else "")
        for x in attempts
    )


def _sample_data_id(sample: Dict[str, Any]) -> str:
    attrs = sample.get("data_attrs") or {}
    raw = str(attrs.get("data-id") or sample.get("data-id") or "").strip()
    return raw


def _try_inspect_handle_bbox_drag(page: Page, inspection: dict, src_id: str, tgt_id: str) -> Tuple[bool, str]:
    """策略 A2：完全基于 inspection.handle_samples 的 bbox 直连拖拽（Wujie/locator 抽风兜底）。"""
    src_bbox = None
    tgt_bbox = None
    for h in (inspection.get("handle_samples") or []):
        role = str(h.get("role_guess") or "").lower()
        attrs = h.get("data_attrs") or {}
        nid = str(attrs.get("data-nodeid") or attrs.get("data-nodeId") or "").strip()
        if not nid:
            continue
        bbox = h.get("bounding_box") or h.get("bbox")
        if not isinstance(bbox, dict):
            continue
        if role == "source" and nid == src_id:
            src_bbox = bbox
        if role == "target" and nid == tgt_id:
            tgt_bbox = bbox
    if not src_bbox or not tgt_bbox:
        return False, "missing_handle_bbox_in_inspection"
    sx, sy = _bbox_center_xy(src_bbox)
    tx, ty = _bbox_center_xy(tgt_bbox)
    try:
        page.mouse.move(sx, sy)
        page.mouse.down()
        page.mouse.move(tx, ty, steps=20)
        page.mouse.up()
        return True, "ok"
    except Exception as e:
        return False, str(e)


def _norm_node_text(s: str) -> str:
    if s is None:
        return ""
    t = str(s)
    t = _ZW_RE.sub("", t)
    t = t.replace("\u3000", " ").replace("\xa0", " ")
    t = t.strip().lower().replace("\n", " ").replace("\t", " ").replace("\r", " ")
    t = " ".join(t.split())
    t = _PREFIX_RE.sub("", t)
    return t


def _text_matches(wanted: str, actual: str) -> bool:
    w = _norm_node_text(wanted)
    a = _norm_node_text(actual)
    if not w or not a:
        return False
    if w == a:
        return True
    for group in _ALIAS_GROUPS:
        if w in group and a in group:
            return True
    if a.startswith(w) or w.startswith(a):
        return True
    if w in a or a in w:
        return True
    return False


def _resolve_node_with_fallback(frame: Frame, node_text: str, cfg: InspectorConfig, *, inspection: Optional[dict] = None) -> dict:
    attempts: List[dict] = []
    text = (node_text or "").strip()
    samples = (inspection or {}).get("node_samples") or []
    candidate_texts = [str(s.get("text") or "") for s in samples]
    candidate_node_ids = [_sample_data_id(s) if isinstance(s, dict) else "" for s in samples]
    match_debug: List[Dict[str, Any]] = []
    if not text:
        return {
            "ok": False,
            "locator": None,
            "strategy": "none",
            "reason": "empty_node_text",
            "matched_text": "",
            "node_id": "",
            "attempts": attempts,
            "wanted_text_raw": text,
            "wanted_text_norm": _norm_node_text(text),
            "candidate_texts": candidate_texts,
            "candidate_node_ids": candidate_node_ids,
            "match_debug": match_debug,
        }

    logger.info("FlowCanvas inspection 节点反查 | wanted=%r | candidates=%s", text, candidate_texts)

    # 1) inspection_node_id（主路径）：文本 + data_attrs.data-id 命中即成功；locator 缺失不判死刑（后续走 data-nodeid handle / A2）
    try:
        for sample in samples[:12]:
            if not isinstance(sample, dict):
                continue
            sample_text = str(sample.get("text") or "")
            node_id = _sample_data_id(sample)
            wanted_norm = _norm_node_text(text)
            sample_norm = _norm_node_text(sample_text)
            matched = _text_matches(text, sample_text)
            logger.info(
                "FlowCanvas inspection 节点候选比对 | wanted_raw=%r | wanted_norm=%r | candidate_raw=%r | candidate_norm=%r | matched=%s | candidate_node_id=%s",
                text,
                wanted_norm,
                sample_text,
                sample_norm,
                matched,
                node_id or "(empty)",
            )
            match_debug.append(
                {
                    "candidate_raw": sample_text,
                    "candidate_norm": sample_norm,
                    "matched": matched,
                    "node_id": node_id,
                }
            )
            if not matched or not node_id:
                continue
            loc = frame.locator(f'{cfg.node_selector}[data-id="{node_id}"]')
            try:
                cnt = loc.count()
            except Exception:
                cnt = 0
            first_loc: Optional[Locator] = loc.first if cnt > 0 else None
            return {
                "ok": True,
                "locator": first_loc,
                "strategy": "inspection_node_id",
                "reason": "matched_by_inspection_node_sample" if cnt > 0 else "matched_by_inspection_node_sample_locator_unresolved",
                "matched_text": sample_text,
                "node_id": node_id,
                "attempts": attempts + [{"id": "inspection_node_id", "status": "hit", "locator_count": cnt}],
                "wanted_text_raw": text,
                "wanted_text_norm": wanted_norm,
                "candidate_texts": candidate_texts,
                "candidate_node_ids": candidate_node_ids,
                "match_debug": match_debug,
            }
        attempts.append({"id": "inspection_node_id", "status": "miss", "reason": "inspection node_samples no match after compare"})
    except Exception as e:
        attempts.append({"id": "inspection_node_id", "status": "failed", "reason": str(e)})

    # 2) root_scoped
    try:
        res = resolve_flow_node(frame, text, cfg)
        if res.found and res.node_locator is not None and res.node_locator.count() > 0:
            loc = res.node_locator.first
            return {
                "ok": True,
                "locator": loc,
                "strategy": "root_scoped",
                "reason": "ok",
                "matched_text": text,
                "node_id": _node_dom_id_hint(loc) or "",
                "attempts": attempts + [{"id": "root_scoped", "status": "hit"}],
                "wanted_text_raw": text,
                "wanted_text_norm": _norm_node_text(text),
                "candidate_texts": candidate_texts,
                "candidate_node_ids": candidate_node_ids,
                "match_debug": match_debug,
            }
        attempts.append({"id": "root_scoped", "status": "miss", "reason": res.debug_text})
    except Exception as e:
        attempts.append({"id": "root_scoped", "status": "failed", "reason": str(e)})

    # 3) global_subselector
    try:
        base = frame.locator(cfg.node_selector)
        by_title = base.filter(
            has=frame.locator(cfg.node_title_selector).filter(
                has_text=re.compile(re.escape(text), re.IGNORECASE)
            )
        )
        by_func = base.filter(
            has=frame.locator(cfg.node_func_name_selector).filter(
                has_text=re.compile(re.escape(text), re.IGNORECASE)
            )
        )
        if by_title.count() > 0 or by_func.count() > 0:
            loc = by_title.first if by_title.count() > 0 else by_func.first
            return {
                "ok": True,
                "locator": loc,
                "strategy": "global_subselector",
                "reason": "ok",
                "matched_text": text,
                "node_id": _node_dom_id_hint(loc) or "",
                "attempts": attempts + [{"id": "global_subselector", "status": "hit"}],
                "wanted_text_raw": text,
                "wanted_text_norm": _norm_node_text(text),
                "candidate_texts": candidate_texts,
                "candidate_node_ids": candidate_node_ids,
                "match_debug": match_debug,
            }
        attempts.append({"id": "global_subselector", "status": "miss", "reason": "no title/func_name match"})
    except Exception as e:
        attempts.append({"id": "global_subselector", "status": "failed", "reason": str(e)})

    # 4) global_node_text
    try:
        by_text = frame.locator(cfg.node_selector).filter(has_text=re.compile(re.escape(text), re.IGNORECASE))
        if by_text.count() > 0:
            loc = by_text.first
            return {
                "ok": True,
                "locator": loc,
                "strategy": "global_node_text",
                "reason": "ok",
                "matched_text": text,
                "node_id": _node_dom_id_hint(loc) or "",
                "attempts": attempts + [{"id": "global_node_text", "status": "hit"}],
                "wanted_text_raw": text,
                "wanted_text_norm": _norm_node_text(text),
                "candidate_texts": candidate_texts,
                "candidate_node_ids": candidate_node_ids,
                "match_debug": match_debug,
            }
        attempts.append({"id": "global_node_text", "status": "miss", "reason": "no node text match"})
    except Exception as e:
        attempts.append({"id": "global_node_text", "status": "failed", "reason": str(e)})

    # 5) has_text
    try:
        loc = frame.locator(f"{cfg.node_selector}:has-text('{text}')")
        if loc.count() > 0:
            first = loc.first
            return {
                "ok": True,
                "locator": first,
                "strategy": "has_text",
                "reason": "ok",
                "matched_text": text,
                "node_id": _node_dom_id_hint(first) or "",
                "attempts": attempts + [{"id": "has_text", "status": "hit"}],
                "wanted_text_raw": text,
                "wanted_text_norm": _norm_node_text(text),
                "candidate_texts": candidate_texts,
                "candidate_node_ids": candidate_node_ids,
                "match_debug": match_debug,
            }
        attempts.append({"id": "has_text", "status": "miss", "reason": "no has-text candidate"})
    except Exception as e:
        attempts.append({"id": "has_text", "status": "failed", "reason": str(e)})

    return {
        "ok": False,
        "locator": None,
        "strategy": "none",
        "reason": "all_strategies_missed",
        "matched_text": "",
        "node_id": "",
        "attempts": attempts,
        "wanted_text_raw": text,
        "wanted_text_norm": _norm_node_text(text),
        "candidate_texts": candidate_texts,
        "candidate_node_ids": candidate_node_ids,
        "match_debug": match_debug,
    }


def connect_flow_nodes(page: Page, source_node_text: str, target_node_text: str, *, config: Optional[InspectorConfig] = None, post_drag_wait_ms: int = POST_CONNECT_WAIT_MS) -> Tuple[bool, str]:
    ok, msg, _ = connect_flow_nodes_with_trace(page, source_node_text, target_node_text, config=config, post_drag_wait_ms=post_drag_wait_ms)
    return ok, msg


def connect_flow_nodes_with_trace(page: Page, source_node_text: str, target_node_text: str, *, config: Optional[InspectorConfig] = None, post_drag_wait_ms: int = POST_CONNECT_WAIT_MS) -> Tuple[bool, str, dict]:
    cfg = config or InspectorConfig()
    strategy_attempts: List[dict] = []
    trace: dict = {"strategy_attempts": strategy_attempts}
    ok, msg, frame = _preflight_connect(page, config)
    if not ok or frame is None:
        trace["reason"] = msg
        return False, msg, trace
    logger.info("FlowCanvas connect 输入参数 | source_node_text=%r | target_node_text=%r", source_node_text, target_node_text)

    s_text, t_text = (source_node_text or "").strip(), (target_node_text or "").strip()
    if not s_text or not t_text:
        return False, f"{FLOW_CANVAS_EXPERIMENTAL} source/target 文本为空", trace
    if s_text == t_text:
        return False, f"{FLOW_CANVAS_EXPERIMENTAL} source 与 target 文案相同，无法区分两节点（拒绝连线）", trace

    inspection = inspect_flow_canvas_structure(page, cfg)
    src_res = _resolve_node_with_fallback(frame, s_text, cfg, inspection=inspection)
    tgt_res = _resolve_node_with_fallback(frame, t_text, cfg, inspection=inspection)
    trace["source_resolve_meta"] = {
        k: src_res.get(k)
        for k in (
            "ok",
            "strategy",
            "reason",
            "matched_text",
            "node_id",
            "attempts",
            "wanted_text_raw",
            "wanted_text_norm",
            "candidate_texts",
            "candidate_node_ids",
            "match_debug",
        )
    }
    trace["target_resolve_meta"] = {
        k: tgt_res.get(k)
        for k in (
            "ok",
            "strategy",
            "reason",
            "matched_text",
            "node_id",
            "attempts",
            "wanted_text_raw",
            "wanted_text_norm",
            "candidate_texts",
            "candidate_node_ids",
            "match_debug",
        )
    }
    trace["source_wanted_text_raw"] = s_text
    trace["source_wanted_text_norm"] = _norm_node_text(s_text)
    trace["target_wanted_text_raw"] = t_text
    trace["target_wanted_text_norm"] = _norm_node_text(t_text)
    trace["source_match_debug"] = src_res.get("match_debug") or []
    trace["target_match_debug"] = tgt_res.get("match_debug") or []
    trace["source_candidate_texts"] = src_res.get("candidate_texts") or []
    trace["target_candidate_texts"] = tgt_res.get("candidate_texts") or []
    logger.info(
        "FlowCanvas connect 节点解析 | source_resolve_strategy=%s | target_resolve_strategy=%s | source_node_id=%s | target_node_id=%s",
        src_res.get("strategy"),
        tgt_res.get("strategy"),
        src_res.get("node_id"),
        tgt_res.get("node_id"),
    )
    if not src_res.get("ok"):
        strategy_attempts.extend(src_res.get("attempts") or [])
        return False, f"{FLOW_CANVAS_EXPERIMENTAL} 失败层=source：未找到节点 | strategy_attempts={_attempt_summary(strategy_attempts)}", trace
    if not tgt_res.get("ok"):
        strategy_attempts.extend(tgt_res.get("attempts") or [])
        return False, f"{FLOW_CANVAS_EXPERIMENTAL} 失败层=target：未找到节点 | strategy_attempts={_attempt_summary(strategy_attempts)}", trace
    if not (src_res.get("node_id") or src_res.get("locator")):
        strategy_attempts.extend(src_res.get("attempts") or [])
        return False, f"{FLOW_CANVAS_EXPERIMENTAL} 失败层=source：无 node_id 且无 locator | strategy_attempts={_attempt_summary(strategy_attempts)}", trace
    if not (tgt_res.get("node_id") or tgt_res.get("locator")):
        strategy_attempts.extend(tgt_res.get("attempts") or [])
        return False, f"{FLOW_CANVAS_EXPERIMENTAL} 失败层=target：无 node_id 且无 locator | strategy_attempts={_attempt_summary(strategy_attempts)}", trace

    src_id_hint = str(src_res.get("node_id") or "").strip()
    tgt_id_hint = str(tgt_res.get("node_id") or "").strip()
    src_node_loc: Optional[Locator] = src_res.get("locator")
    tgt_node_loc: Optional[Locator] = tgt_res.get("locator")
    if src_node_loc is None and src_id_hint:
        src_node_loc = frame.locator(f'{cfg.node_selector}[data-id="{src_id_hint}"]').first
    if tgt_node_loc is None and tgt_id_hint:
        tgt_node_loc = frame.locator(f'{cfg.node_selector}[data-id="{tgt_id_hint}"]').first
    if not src_id_hint and src_node_loc is not None:
        src_id_hint = str(_node_dom_id_hint(src_node_loc) or "")
    if not tgt_id_hint and tgt_node_loc is not None:
        tgt_id_hint = str(_node_dom_id_hint(tgt_node_loc) or "")
    trace["source_node_id"], trace["target_node_id"] = src_id_hint, tgt_id_hint
    source_node_selector = f'.vue-flow__node[data-id="{src_id_hint}"]' if src_id_hint else "source_node(first_match)"
    target_node_selector = f'.vue-flow__node[data-id="{tgt_id_hint}"]' if tgt_id_hint else "target_node(first_match)"

    # 与 executor / verify 同源：必须用 inspection 快照，禁止 locator count（Wujie 下会 0）
    baseline = edge_baseline_from_inspection(inspection)
    strategy = "node_edge_drag"
    empty_disc: HandleDiscoveryResult = {"has_handle": False, "handle_count": 0, "handles": []}
    src_disc: HandleDiscoveryResult = (
        discover_handles_on_node(src_node_loc, cfg) if src_node_loc is not None else empty_disc
    )
    tgt_disc: HandleDiscoveryResult = (
        discover_handles_on_node(tgt_node_loc, cfg) if tgt_node_loc is not None else empty_disc
    )
    sh = _pick_best_source_handle(src_disc["handles"]) if src_disc["has_handle"] else None
    th = _pick_best_target_handle(tgt_disc["handles"]) if tgt_disc["has_handle"] else None

    direct_source_handle_selector = f'.vue-flow__handle.source[data-nodeid="{src_id_hint}"]' if src_id_hint else ""
    direct_target_handle_selector = f'.vue-flow__handle.target[data-nodeid="{tgt_id_hint}"]' if tgt_id_hint else ""
    src_h = frame.locator(direct_source_handle_selector).first if direct_source_handle_selector else None
    tgt_h = frame.locator(direct_target_handle_selector).first if direct_target_handle_selector else None
    src_cnt = src_h.count() if src_h else 0
    tgt_cnt = tgt_h.count() if tgt_h else 0
    trace["direct_handle_source_count"], trace["direct_handle_target_count"] = src_cnt, tgt_cnt
    trace["direct_handle_source_selector"], trace["direct_handle_target_selector"] = direct_source_handle_selector, direct_target_handle_selector
    logger.info(
        "FlowCanvas connect direct handle 探测 | direct_handle_source_count=%s | direct_handle_target_count=%s | source_handle_selector=%s | target_handle_selector=%s",
        src_cnt,
        tgt_cnt,
        direct_source_handle_selector,
        direct_target_handle_selector,
    )
    if src_h and tgt_h and src_cnt > 0 and tgt_cnt > 0:
        try:
            src_h.drag_to(tgt_h)
            strategy = "direct_handle_drag_to"
            strategy_attempts.append({"id": "A_direct_handle_drag_to", "status": "hit"})
            logger.info(
                "FlowCanvas connect 执行策略A(direct_handle_drag_to) | source_node_selector=%s | target_node_selector=%s | source_node_id=%s | target_node_id=%s | source_handle_selector=%s | target_handle_selector=%s",
                source_node_selector,
                target_node_selector,
                src_id_hint,
                tgt_id_hint,
                direct_source_handle_selector,
                direct_target_handle_selector,
            )
        except Exception as e:
            strategy_attempts.append({"id": "A_direct_handle_drag_to", "status": "failed", "reason": str(e)})
    else:
        strategy_attempts.append({"id": "A_direct_handle_drag_to", "status": "miss", "reason": "source/target direct handle missing"})

    if strategy != "direct_handle_drag_to" and src_id_hint and tgt_id_hint:
        ok_a2, a2_reason = _try_inspect_handle_bbox_drag(page, inspection, src_id_hint, tgt_id_hint)
        if ok_a2:
            strategy = "inspect_handle_bbox_drag"
            strategy_attempts.append({"id": "A2_inspect_handle_bbox_drag", "status": "hit"})
            logger.info(
                "FlowCanvas connect 执行策略A2(inspect_handle_bbox_drag) | source_node_id=%s | target_node_id=%s",
                src_id_hint,
                tgt_id_hint,
            )
        else:
            strategy_attempts.append({"id": "A2_inspect_handle_bbox_drag", "status": "miss", "reason": a2_reason})

    if strategy not in ("direct_handle_drag_to", "inspect_handle_bbox_drag"):
        try:
            if sh and th and sh.get("bbox") and th.get("bbox"):
                sx, sy = _bbox_center_xy(sh["bbox"])
                tx, ty = _bbox_center_xy(th["bbox"])
                _mouse_drag_line(page, sx, sy, tx, ty)
                strategy = "handle_drag"
                strategy_attempts.append({"id": "B_handle_drag", "status": "hit"})
            else:
                strategy_attempts.append({"id": "B_handle_drag", "status": "miss", "reason": "no reliable handle bbox"})
                if src_node_loc is None or tgt_node_loc is None:
                    strategy_attempts.append({"id": "C_node_edge_drag", "status": "failed", "reason": "node locator missing for anchors"})
                    attempts_text = _attempt_summary(strategy_attempts)
                    logger.warning("FlowCanvas connect 策略轨迹 | %s", attempts_text)
                    return False, f"{FLOW_CANVAS_EXPERIMENTAL} 失败层=无可用 handle/anchor | strategy_attempts={attempts_text}", trace
                src_anchors = compute_node_edge_anchors(src_node_loc)
                tgt_anchors = compute_node_edge_anchors(tgt_node_loc)
                if not src_anchors.get("node_bbox") or not tgt_anchors.get("node_bbox"):
                    strategy_attempts.append({"id": "C_node_edge_drag", "status": "failed", "reason": "node bbox missing"})
                    attempts_text = _attempt_summary(strategy_attempts)
                    logger.warning("FlowCanvas connect 策略轨迹 | %s", attempts_text)
                    return False, f"{FLOW_CANVAS_EXPERIMENTAL} 失败层=无可用 handle/anchor | strategy_attempts={attempts_text}", trace
                spt = src_anchors["right_center"]
                tpt = tgt_anchors["left_center"]
                _mouse_drag_line(page, spt["x"], spt["y"], tpt["x"], tpt["y"])
                strategy = "node_edge_drag"
                strategy_attempts.append({"id": "C_node_edge_drag", "status": "hit"})
        except Exception as exc:
            strategy_attempts.append({"id": "mouse", "status": "failed", "reason": str(exc)})
            attempts_text = _attempt_summary(strategy_attempts)
            logger.warning("FlowCanvas connect 策略轨迹 | %s", attempts_text)
            return False, f"{FLOW_CANVAS_EXPERIMENTAL} 失败层=mouse：拖拽轨迹异常（{strategy}）：{exc} | strategy_attempts={attempts_text}", trace

    attempts_text = _attempt_summary(strategy_attempts)
    trace["strategy_attempts"] = strategy_attempts
    logger.info("FlowCanvas connect 策略轨迹 | strategy_attempts=%s", attempts_text)
    v_result = verify_flow_connection(
        baseline,
        frame,
        config=config,
        wait_ms=post_drag_wait_ms,
        page=page,
        expected_source_node_id=src_id_hint or None,
        expected_target_node_id=tgt_id_hint or None,
    )
    if not v_result["passed"]:
        return False, f"{FLOW_CANVAS_EXPERIMENTAL} 失败层=verify：{v_result.get('detail', '')}（strategy={strategy}） | strategy_attempts={attempts_text}", trace
    v_level, v_detail = v_result["verification_level"], v_result.get("detail", "")
    return True, (
        f"{FLOW_CANVAS_EXPERIMENTAL} Connection attempt completed for {s_text!r} -> {t_text!r} "
        f"(strategy={strategy}, verification_level={v_level}, not_stable; "
        f"strategy_attempts={attempts_text}; source_node_selector={source_node_selector}; target_node_selector={target_node_selector}; "
        f"source_handle_selector={direct_source_handle_selector or 'n/a'}; target_handle_selector={direct_target_handle_selector or 'n/a'}; drag_result=ok; {v_detail})"
    ), trace


__all__ = ["FLOW_CANVAS_EXPERIMENTAL", "connect_flow_nodes", "connect_flow_nodes_with_trace", "verify_flow_connection"]
