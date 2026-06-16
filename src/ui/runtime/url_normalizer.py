"""URL 规范化：提取有效路由路径，参数归一化

解决两个问题：
1. hash SPA 的所有页面（`/#/home`、`/#/settings-page`）被 urlparse 解析为 `/`，
   导致 cache/memory 条目混在一起，不同页面间误命中。
2. 路径参数化归一化：`/product/10893` → `/product/{id}`，
   让同组件库的相似页面可部分复用结构规则。
"""

from __future__ import annotations

import re
from urllib.parse import urlparse

# 纯数字段模式：路径中的纯数字段视为 ID
_NUMERIC_SEGMENT_RE = re.compile(r"^\d+$")

# UUID 模式：8-4-4-4-12 格式
_UUID_SEGMENT_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    re.IGNORECASE,
)

# 长十六进制 ID 模式：至少 8 位的连续 hex 字符串或含连字符的 hex ID
# 要求至少包含一位数字，避免匹配纯 a-f 字母组成的英文单词（如 facade, coffee）
_LONG_HEX_ID_RE = re.compile(
    r"^(?=[0-9a-f]*\d)[0-9a-f]{8,}(-[0-9a-f]+)*$",
    re.IGNORECASE,
)


def _parametrize_path(path: str) -> str:
    """
    路径参数归一化：将纯数字段和 UUID 替换为 {id}。

    /product/10893          → /product/{id}
    /order/20240101/detail   → /order/{id}/detail
    /user/abc123-def4-5678-9abc-def0123456789/profile → /user/{id}/profile
    /home                   → /home
    """
    if not path or path == "/":
        return "/"

    segments = path.strip("/").split("/")
    parametrized = []
    for seg in segments:
        if not seg:
            continue
        if _NUMERIC_SEGMENT_RE.match(seg) or _UUID_SEGMENT_RE.match(seg) or _LONG_HEX_ID_RE.match(seg):
            parametrized.append("{id}")
        else:
            parametrized.append(seg)

    if not parametrized:
        return "/"
    return "/" + "/".join(parametrized)


def normalize_page_url(raw_url: str) -> str:
    """
    提取有效路由路径，参数归一化。

    规则：
    - hash 路由：取 parsed.fragment（去掉 # 前缀），/#/home → /home
    - 非 hash 路由：取 parsed.path
    - 参数归一化：纯数字段 /product/10893 → /product/{id}，query 丢弃
    - 短 hash /#/ 或空 → 回退到 /

    Examples:
        http://host:8080/#/product/10893  → /product/{id}
        http://host:8080/#/settings       → /settings
        http://host:8080/home?tab=1       → /home
        http://host:8080/#/               → /
    """
    if not raw_url:
        return "/"

    try:
        parsed = urlparse(raw_url)
    except Exception:
        return "/"

    # hash 路由：fragment 包含 #/xxx
    fragment = (parsed.fragment or "").strip()
    if fragment.startswith("/"):
        # /#/home → home; /#/ → /
        route = fragment
    elif fragment.startswith("#/"):
        # 兼容某些浏览器返回 fragment 为 "#/home" 的情况
        route = fragment[1:]  # 去掉 # 前缀
    else:
        # 非 hash 路由：取 path
        route = parsed.path or "/"

    # 清理路由
    route = route.strip()
    if not route or route == "#" or route == "/#" or route == "/":
        return "/"

    # 确保 route 以 / 开头
    if not route.startswith("/"):
        route = "/" + route

    # 去掉 query 中不影响页面布局的参数（跟踪 token、时间戳等），
    # 保留影响 UI 的参数（如 tab、mode、view）
    query_suffix = ""
    if "?" in route:
        path_part, query_part = route.split("?", 1)
        # 已知不影响页面布局的参数名前缀
        _IGNORE_QUERY_PREFIXES = ("token", "session", "_t", "timestamp", "ts=", "utm_", "ref", "from=")
        kept_params = []
        for param in query_part.split("&"):
            param_lower = param.lower()
            if any(param_lower.startswith(p) for p in _IGNORE_QUERY_PREFIXES):
                continue
            kept_params.append(param)
        route = path_part
        if kept_params:
            query_suffix = "?" + "&".join(kept_params)

    # 参数归一化（仅对 path 部分做，避免 query 被当作路径段处理）
    route = _parametrize_path(route) + query_suffix

    return route