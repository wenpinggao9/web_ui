"""解析用例后，由大模型推断依赖边，再对用例列表做稳定拓扑排序。"""

from __future__ import annotations

import json
import logging
from heapq import heapify, heappop, heappush
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

CASE_ORDER_SYSTEM_PROMPT = """你是测试用例执行顺序分析器。根据用例在文档中的顺序（由字段 i 表示）、用例ID、模块路径、前置条件、用例依赖、操作步骤摘要，判断哪些用例必须在另一些用例**之前**执行。

规则：
1. 仅当存在明确依据时才添加依赖边：例如「用例依赖」写明需先执行某用例、前置条件引用其他用例产生的数据/状态、或步骤语义上必须先完成另一用例才有意义。**不要猜测**不确定的关系。
2. 输出格式：仅输出一个 JSON 对象，不要其它文字。格式为：
   {"edges": [[i, j], ...]}
   其中 i、j 为用例在输入中的索引（非负整数）。一条边 [i, j] 表示：**用例 i 必须排在用例 j 之前**（j 依赖 i 完成后的数据或状态）。
3. 若无任何可确定的先后关系，输出 {"edges": []}。
4. 不要产生自环；不要引用输入中不存在的索引。"""


def _preview_steps(steps: List[str], max_n: int, max_chars: int) -> str:
    if not steps:
        return ""
    parts = steps[:max_n]
    text = " | ".join(s.strip() for s in parts if s)
    if len(text) > max_chars:
        return text[: max_chars - 3] + "..."
    return text


def _build_case_order_user_prompt(cases: List[Dict[str, Any]]) -> str:
    payload: List[Dict[str, Any]] = []
    for i, c in enumerate(cases):
        ft = c.get("feature_titles") or []
        pre = c.get("preconditions") or []
        deps = c.get("case_dependencies") or []
        steps = c.get("steps") or []
        payload.append(
            {
                "i": i,
                "case_id": c.get("case_id") or "",
                "feature_titles": ft,
                "preconditions": pre,
                "case_dependencies": deps,
                "steps_preview": _preview_steps(steps, max_n=3, max_chars=280),
            }
        )
    return "以下是用例列表（按当前文档顺序，索引 i 从 0 递增）。请输出 edges JSON。\n" + json.dumps(
        {"cases": payload},
        ensure_ascii=False,
        indent=2,
    )


def _stable_topo_order(n: int, edges: List[List[Any]]) -> Optional[List[int]]:
    """边 [i,j] 表示 i 在 j 之前。多起点时用最小索引优先，以在无约束时保持与原文档顺序一致。"""
    adj: List[List[int]] = [[] for _ in range(n)]
    indeg = [0] * n
    seen_pairs = set()
    for e in edges:
        if not isinstance(e, (list, tuple)) or len(e) != 2:
            continue
        try:
            i, j = int(e[0]), int(e[1])
        except (TypeError, ValueError):
            continue
        if not (0 <= i < n and 0 <= j < n) or i == j:
            continue
        key = (i, j)
        if key in seen_pairs:
            continue
        seen_pairs.add(key)
        adj[i].append(j)
        indeg[j] += 1

    heap = [k for k in range(n) if indeg[k] == 0]
    heapify(heap)
    out: List[int] = []
    while heap:
        u = heappop(heap)
        out.append(u)
        for v in adj[u]:
            indeg[v] -= 1
            if indeg[v] == 0:
                heappush(heap, v)
    if len(out) != n:
        return None
    return out


def reorder_cases_after_parse(
    cases: List[Dict[str, Any]],
    llm_client: Any,
) -> Tuple[List[Dict[str, Any]], str]:
    """
    调用 LLM 得到依赖边，对用例做稳定拓扑排序。

    Returns:
        (cases_reordered_or_original, status_message)
    """
    n = len(cases)
    if n <= 1:
        return cases, "skip_reorder: 用例数<=1"

    user_prompt = _build_case_order_user_prompt(cases)
    try:
        raw = llm_client.llm.chat(
            prompt=user_prompt,
            system_prompt=CASE_ORDER_SYSTEM_PROMPT,
        )
        parsed = llm_client._extract_json(raw)
    except Exception as e:
        logger.warning("用例顺序 LLM 调用或解析失败，保持原顺序: %s", e)
        return cases, f"reorder_failed: {e}"

    edges = parsed.get("edges")
    if not isinstance(edges, list):
        logger.warning("用例顺序 LLM 返回缺少 edges 列表，保持原顺序")
        return cases, "reorder_failed: invalid_edges_type"

    order = _stable_topo_order(n, edges)
    if order is None:
        logger.warning("用例依赖边存在环或与索引无效，保持原顺序 | edges=%s", edges[:20])
        return cases, "reorder_failed: cycle_or_invalid_edges"

    original_ids = [cases[i].get("case_id") for i in range(n)]
    reordered = [cases[i] for i in order]
    new_ids = [reordered[i].get("case_id") for i in range(n)]
    if original_ids == new_ids:
        return reordered, "reorder_unchanged: 拓扑序与原文档顺序一致"

    logger.info(
        "用例执行顺序已按依赖调整: %s -> %s",
        original_ids,
        new_ids,
    )
    return reordered, "reorder_ok"


__all__ = ["reorder_cases_after_parse", "CASE_ORDER_SYSTEM_PROMPT"]
