"""将用例「前置条件」中非登录类内容解析为若干条操作步骤（供 Action Planner 使用）。"""

from __future__ import annotations

import json
import logging
import re
from typing import Any, List

logger = logging.getLogger(__name__)

PRECONDITION_EXPAND_SYSTEM = """你是测试用例前置条件拆解器。输入为若干条「前置条件」自然语言。

任务：
1. **剔除**仅与「登录」相关的句子（例如：用户已登录、已登录系统、登录账号、进入登录页、完成登录等）。这些由执行器统一处理，不要输出为操作步骤。
2. 若剔除后**没有任何**需要界面操作才能达成的内容，输出：`{"operational_steps": []}`
3. 若有剩余内容，将其拆解为**一条或多条**可执行的操作步骤（自然语言，每条一步），按执行顺序排列。例如「进入设置页面」可拆为「点击设置菜单」等。
4. 只输出 JSON，不要解释。

输出格式严格为：
{"operational_steps": ["步骤1", "步骤2", ...]}
"""


def _fallback_split(preconditions: List[str]) -> List[str]:
    """LLM 失败时的极简规则：去掉明显登录句，其余整段为一步。"""
    login_re = re.compile(
        r"^(?:用户)?(?:已)?登录(?:系统|平台|账号|页面)?$|^(登录系统|登录账号|完成登录|进入登录页|已登入)$",
        re.IGNORECASE,
    )
    kept: List[str] = []
    for line in preconditions:
        t = str(line or "").strip()
        if not t:
            continue
        if login_re.search(t):
            continue
        kept.append(t)
    if not kept:
        return []
    return kept


def expand_preconditions_to_operational_steps(
    preconditions: List[str],
    llm_client: Any,
) -> List[str]:
    """
    将前置条件中非登录部分解析为操作步骤列表；若仅有登录相关则返回 []。
    """
    if not preconditions:
        return []
    lines = [str(p).strip() for p in preconditions if str(p).strip()]
    if not lines:
        return []

    user = "前置条件条目：\n" + "\n".join(f"- {x}" for x in lines)
    try:
        raw = llm_client.llm.chat(
            prompt=user,
            system_prompt=PRECONDITION_EXPAND_SYSTEM,
        )
        data = llm_client._extract_json(raw)
        steps = data.get("operational_steps")
        if not isinstance(steps, list):
            raise ValueError("operational_steps 非列表")
        out = [str(s).strip() for s in steps if str(s).strip()]
        logger.info("前置条件解析为 %d 条操作步骤（LLM）", len(out))
        return out
    except Exception as e:
        logger.warning("前置条件 LLM 解析失败，使用兜底规则: %s", e)
        return _fallback_split(lines)


__all__ = ["expand_preconditions_to_operational_steps", "PRECONDITION_EXPAND_SYSTEM"]
