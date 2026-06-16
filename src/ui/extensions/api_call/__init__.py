"""api_call 可选扩展：独立提示词 + HTTP 执行。删除本目录并清理 enable_api_call hook 即可移除。"""

from __future__ import annotations

from src.ui.extensions.api_call.catalog import (
    format_api_catalog_for_prompt,
    load_api_catalog,
    resolve_api_base_url,
)
from src.ui.extensions.api_call.executor import execute_api_call, skip_post_verify
from src.ui.extensions.api_call.planner_prompt import API_CALL_PLANNER_ADDON

__all__ = [
    "API_CALL_PLANNER_ADDON",
    "execute_api_call",
    "format_api_catalog_for_prompt",
    "get_planner_addon",
    "load_api_catalog",
    "resolve_api_base_url",
    "skip_post_verify",
]


def get_planner_addon() -> str:
    return API_CALL_PLANNER_ADDON.strip()
