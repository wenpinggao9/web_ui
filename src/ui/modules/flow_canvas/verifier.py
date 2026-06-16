"""Flow Canvas 连线验证（保守、分级、可解释）。

================================================================================
验证等级模型（写死边界；禁止在对外文案中夸大）
================================================================================

**L1 — 全局边数量变化（inspection 同源）**
  - 指标：连线前后均通过 ``inspect_flow_canvas_structure`` 采样；比较宽松 ``edge_count`` 或严格 ``strict_edge_count``（仅 ``.vue-flow__edge``）。
  - 通过条件之一：``current > previous``（宽松或严格其一即可）。

**L2 — 边 / path 样本指纹变化（无全局边数增长时）**
  - 当 **未** 观察到边数量增长时，若 ``strict_edge_samples`` / ``edge_samples`` 指纹变化，或 ``path_samples`` 指纹变化，则记为 L2 通过（保守：非 source-target 证明）。
  - **边界**：全局 SVG 重绘可能导致 path 指纹波动；与本次连线未必因果相关。

**L3 — source-target 关系验证**
  - 仅在调用方提供 ``expected_source_node_id`` 与 ``expected_target_node_id``（通常来自节点 ``data-id``）
    **且** DOM 中可解析到边的端点属性时尝试。
  - 实现：扫描 ``.vue-flow__edge`` 上常见 ``data-*``（如 ``data-source`` / ``data-target`` 等），
    若存在一条边同时匹配源、目标 id，则 L3 通过。
  - **若装箱证据不足**（无可用属性、无法解析）：本阶段 **不假装通过** — ``l3_status=skipped_or_unavailable``，
    最高等级仍为 L1/L2。
  - **边界**：仍无法排除「另一条边恰好连接相同 id」的歧义；不是形式化证明。

**L4 — 持久化 / 回读验证**
  - 例如：保存接口 payload、重进页面后图仍存在。
  - **当前默认未实现**：不得做成伪能力。若调用 ``require_l4=True``，将明确失败并说明原因。

================================================================================
假阳性风险控制（无法完全消除时必须在 detail 中提示）
================================================================================

- 页面上已有其他边的新增/删除会干扰 L1。
- 仅 path 变化而边数量不变：本实现 **不** 将「仅 path 变」记为 L1 通过（L1 以边数量为主）。
- 拖拽失败但全局 path 因重绘波动：可能误判；需在 message/detail 中保留保守表述。
- L3 需要显式端点 id；无 id 时不升级等级。

**本模块不宣称 stable / production-ready**：输出仅供自动化决策参考。
"""

from __future__ import annotations

import json
import logging
from typing import Any, Dict, List, Literal, Optional, TypedDict

from playwright.sync_api import Frame, Page

from src.ui.modules.flow_canvas.connection_primitives import EdgeBaseline, edge_baseline_from_inspection
from src.ui.modules.flow_canvas.inspector import InspectorConfig, inspect_flow_canvas_structure

logger = logging.getLogger(__name__)

VerificationLevelCode = Literal["none", "L1", "L2", "L3", "L4"]
L3Status = Literal[
    "not_attempted",
    "skipped_no_ids",
    "matched",
    "no_matching_edge",
]


class VerificationResult(TypedDict, total=False):
    """连线验证统一返回结构（可 JSON 序列化）。"""

    passed: bool
    verification_level: VerificationLevelCode
    """本次观测到的**最高**达成等级（L4 未实现时不会超过 L3）。"""
    detail: str
    l3_status: L3Status
    l4_status: Literal["not_implemented"]


DEFAULT_WAIT_MS = 220


def _edge_samples_fingerprint(samples: List[Dict[str, Any]]) -> str:
    """边样本的稳定指纹（用于 L2 样本集合对比；非密码学安全）。"""
    parts: List[str] = []
    for s in samples:
        data = s.get("data_attrs") or {}
        if isinstance(data, dict):
            data_str = json.dumps(sorted(data.items()), sort_keys=True, ensure_ascii=False)
        else:
            data_str = str(data)
        parts.append(f"{s.get('index')}|{s.get('id')}|{s.get('class')}|{data_str}")
    return "||".join(parts)


def _path_samples_fingerprint(samples: List[Dict[str, Any]]) -> str:
    parts: List[str] = []
    for s in samples:
        parts.append(
            f"{s.get('index')}|{s.get('d_snippet')}|{s.get('class')}|{s.get('outerHTML_snippet', '')[:80]}"
        )
    return "||".join(parts)


def _edge_samples_for_fp(baseline: EdgeBaseline) -> List[Dict[str, Any]]:
    """验证优先使用 strict_edge_samples，避免宽松 selector 混入 symbol/handle。"""
    if baseline.strict_edge_samples:
        return baseline.strict_edge_samples
    return baseline.edge_samples


def _try_match_l3_endpoints(
    frame: Frame,
    expected_source_id: str,
    expected_target_id: str,
) -> bool:
    """在 frame 内尝试从 ``.vue-flow__edge`` 上解析 source/target（启发式，多属性名）。"""
    return bool(
        frame.evaluate(
            """([srcId, tgtId]) => {
                const edges = Array.from(document.querySelectorAll('.vue-flow__edge'));
                const sourceKeys = ['data-source', 'data-sourcenodeid', 'data-source-node', 'data-start'];
                const targetKeys = ['data-target', 'data-targetnodeid', 'data-target-node', 'data-end'];
                for (const el of edges) {
                    let s = '';
                    let t = '';
                    for (const k of sourceKeys) {
                        const v = el.getAttribute(k);
                        if (v) { s = v; break; }
                    }
                    for (const k of targetKeys) {
                        const v = el.getAttribute(k);
                        if (v) { t = v; break; }
                    }
                    if (!s || !t) {
                        for (const a of Array.from(el.attributes || [])) {
                            const n = a.name.toLowerCase();
                            const val = a.value;
                            if (!s && n.includes('source') && !n.includes('target')) s = val;
                            if (!t && n.includes('target') && !n.includes('source')) t = val;
                        }
                    }
                    if (s && t && s === srcId && t === tgtId) return true;
                }
                return false;
            }""",
            [expected_source_id, expected_target_id],
        )
    )


def verify_flow_connection(
    baseline: EdgeBaseline,
    frame: Frame,
    config: Optional[InspectorConfig] = None,
    wait_ms: int = DEFAULT_WAIT_MS,
    page: Optional[Page] = None,
    expected_source_node_id: Optional[str] = None,
    expected_target_node_id: Optional[str] = None,
    require_l4: bool = False,
) -> VerificationResult:
    """对「连线动作之后」的画布状态做分级验证。

    Args:
        baseline: 连线 **前** 的 inspection 同源 ``EdgeBaseline``（须来自 ``edge_baseline_from_inspection`` / executor 缓存）。
        frame: 画布 iframe 的 ``content_frame()``。
        wait_ms: 连线后等待渲染再采样。
        page: 可选；用于 ``wait_for_timeout``。
        expected_source_node_id / expected_target_node_id: 若均非空，则 **尝试** L3（仍可能因 DOM 无证据而跳过）。
        require_l4: 若为 True，直接返回未通过并说明 L4 未实现。

    Returns:
        ``VerificationResult``：``passed`` 表示至少满足 L1；``verification_level`` 为本次达到的最高等级。
    """
    cfg = config or InspectorConfig()

    if require_l4:
        return {
            "passed": False,
            "verification_level": "none",
            "detail": "L4 持久化/回读验证未实现（需保存接口或重进页面等装箱证据后再接入）",
            "l3_status": "not_attempted",
            "l4_status": "not_implemented",
        }

    owner = page if page is not None else frame.page
    owner.wait_for_timeout(wait_ms)

    current_inspection = inspect_flow_canvas_structure(owner, cfg)
    current = edge_baseline_from_inspection(current_inspection)

    prev_e = baseline.edge_count
    cur_e = current.edge_count
    prev_s = baseline.strict_edge_count
    cur_s = current.strict_edge_count
    prev_p = baseline.svg_path_count
    cur_p = current.svg_path_count

    fp_edge_before = _edge_samples_fingerprint(_edge_samples_for_fp(baseline))
    fp_edge_after = _edge_samples_fingerprint(_edge_samples_for_fp(current))
    fp_path_before = _path_samples_fingerprint(baseline.path_samples)
    fp_path_after = _path_samples_fingerprint(current.path_samples)

    edge_loose_up = cur_e > prev_e
    edge_strict_up = cur_s > prev_s
    edge_sample_changed = fp_edge_after != fp_edge_before
    path_sample_changed = fp_path_after != fp_path_before

    logger.info(
        "FlowCanvas verify 口径来源 | baseline_source=EdgeBaseline(inspection-compatible) | current_source=fresh_inspection"
    )
    logger.info(
        "FlowCanvas verify baseline raw | previous_edge_count=%s | previous_strict_edge_count=%s | previous_path_count=%s",
        prev_e,
        prev_s,
        prev_p,
    )
    logger.info(
        "FlowCanvas verify current raw | current_edge_count=%s | current_strict_edge_count=%s | current_path_count=%s",
        cur_e,
        cur_s,
        cur_p,
    )
    logger.info(
        "FlowCanvas verify sample compare | edge_sample_changed=%s | path_sample_changed=%s | edge_loose_up=%s | edge_strict_up=%s",
        edge_sample_changed,
        path_sample_changed,
        edge_loose_up,
        edge_strict_up,
    )

    observable = edge_loose_up or edge_strict_up or edge_sample_changed or path_sample_changed
    if not observable:
        return {
            "passed": False,
            "verification_level": "none",
            "detail": (
                f"no observable canvas delta (inspection口径): "
                f"edge {prev_e}->{cur_e}, strict_edge {prev_s}->{cur_s}, path_count {prev_p}->{cur_p}; "
                f"edge_fp_changed={edge_sample_changed}, path_fp_changed={path_sample_changed} "
                f"(multi-evidence requires at least one of: loose↑ strict↑ edge_fp path_fp)"
            ),
            "l3_status": "not_attempted",
        }

    if edge_strict_up or edge_loose_up:
        highest: VerificationLevelCode = "L1"
        detail_l1 = (
            f"edge count delta: loose {prev_e}->{cur_e}, strict {prev_s}->{cur_s}"
            + ("; strict edge sample fingerprint changed" if edge_sample_changed else "")
        )
    else:
        highest = "L2"
        detail_l1 = (
            "no global edge count increase; observed DOM delta via fingerprints: "
            f"edge_fp_changed={edge_sample_changed}, path_fp_changed={path_sample_changed} "
            f"(not a source-target proof)"
        )

    parts_detail = [detail_l1]
    if path_sample_changed:
        parts_detail.append("path sample fingerprint changed")
    detail_full = "; ".join(parts_detail)

    src_id = (expected_source_node_id or "").strip()
    tgt_id = (expected_target_node_id or "").strip()

    # -------------------- L3：条件式；装箱证据不足则跳过或标记未匹配 --------------------
    if not src_id or not tgt_id:
        return {
            "passed": True,
            "verification_level": highest,
            "detail": detail_full + "; L3 skipped (expected_source_node_id / expected_target_node_id not provided)",
            "l3_status": "skipped_no_ids",
        }

    matched = _try_match_l3_endpoints(frame, src_id, tgt_id)
    if matched:
        return {
            "passed": True,
            "verification_level": "L3",
            "detail": (
                f"{detail_full}; L3: edge DOM shows endpoints matching "
                f"source={src_id!r} target={tgt_id!r} (heuristic; not formal graph proof)"
            ),
            "l3_status": "matched",
        }

    return {
        "passed": True,
        "verification_level": highest,
        "detail": (
            f"{detail_full}; L3 not achieved: no .vue-flow__edge matched pair "
            f"({src_id!r} -> {tgt_id!r}) under current attribute heuristics; highest remains {highest}"
        ),
        "l3_status": "no_matching_edge",
    }


__all__ = [
    "DEFAULT_WAIT_MS",
    "L3Status",
    "VerificationLevelCode",
    "VerificationResult",
    "verify_flow_connection",
]
