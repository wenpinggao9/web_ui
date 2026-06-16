"""从用例依赖文案中解析前置用例 ID，并计算传递闭包（用于重放操作）。"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Set


def resolve_prerequisite_case_ids(
    case_dependencies: List[str],
    ordered_case_ids: List[str],
    current_case_id: str,
) -> List[str]:
    """
    从「用例依赖」自然语言中解析出指向本批次内其它用例的 case_id。
    匹配：1）与 ordered_case_ids 完全一致的片段（在书名号/括号内或全文子串，长 ID 优先）；
    2）书名号/直角括号内的片段若在 id 集合中则命中。
    """
    if not ordered_case_ids:
        return []
    id_set = {str(x).strip() for x in ordered_case_ids if str(x).strip()}
    id_set.discard(str(current_case_id).strip())
    text = "\n".join(str(x) for x in (case_dependencies or []) if str(x).strip())
    if not text.strip():
        return []

    found: Set[str] = set()
    for m in re.finditer(r"[「【]([^」】]+)[」】]", text):
        frag = m.group(1).strip()
        if frag in id_set:
            found.add(frag)
    # 按长度降序做子串匹配，减少短 ID 误匹配
    for cid in sorted(id_set, key=len, reverse=True):
        if cid in text:
            found.add(cid)

    order_index = {cid: i for i, cid in enumerate(ordered_case_ids)}
    return sorted(found, key=lambda x: order_index.get(x, 10**9))


def collect_prerequisite_chain(
    current_case_id: str,
    case_dependencies: List[str],
    ordered_case_ids: List[str],
    registry: Dict[str, Any],
) -> List[str]:
    """
    当前用例的所有前置用例（传递闭包），按批次中的顺序（靠前为先）排列。
    registry[cid] 需可选包含 case_dependencies，用于向下展开。
    """
    needed: Set[str] = set()
    frontier = resolve_prerequisite_case_ids(
        case_dependencies, ordered_case_ids, current_case_id
    )
    for x in frontier:
        needed.add(x)

    changed = True
    while changed:
        changed = False
        for cid in list(needed):
            entry = registry.get(cid) if isinstance(registry.get(cid), dict) else {}
            sub = resolve_prerequisite_case_ids(
                entry.get("case_dependencies") or [],
                ordered_case_ids,
                cid,
            )
            for s in sub:
                if s not in needed:
                    needed.add(s)
                    changed = True

    order_index = {cid: i for i, cid in enumerate(ordered_case_ids)}
    chain = sorted(needed, key=lambda x: order_index.get(x, 10**9))
    chain = [c for c in chain if c != current_case_id]
    return chain


__all__ = [
    "resolve_prerequisite_case_ids",
    "collect_prerequisite_chain",
]
