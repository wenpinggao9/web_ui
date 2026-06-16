"""api_call 扩展：通过 Playwright APIRequestContext 发 HTTP 请求。"""

from __future__ import annotations

import json
import logging
from typing import Any, Dict, Optional, Tuple
from urllib.parse import urlencode, urlparse, urlunparse

from playwright.sync_api import Page

logger = logging.getLogger(__name__)


def _json_path_get(data: Any, path: str) -> Any:
    if not path or not path.startswith("$."):
        return None
    cur = data
    for part in path[2:].split("."):
        if not part:
            continue
        if isinstance(cur, dict):
            cur = cur.get(part)
        else:
            return None
    return cur


def _merge_request_spec(
    action: Dict[str, Any],
    catalog: Dict[str, Dict[str, Any]],
    api_base_url: str,
) -> Tuple[Optional[str], str, Dict[str, Any], Optional[Any], Dict[str, str], int]:
    extra = dict(action.get("extra") or {})
    ref = str(extra.get("ref") or "").strip()
    template: Dict[str, Any] = dict(catalog.get(ref) or {}) if ref else {}

    method = str(extra.get("method") or template.get("method") or "").upper().strip()
    if not method:
        raise ValueError("api_call 缺少 extra.method")

    path = str(extra.get("path") or template.get("path") or "").strip()
    url = str(extra.get("url") or template.get("url") or "").strip()
    if url:
        target_url = url
    elif path:
        base = (api_base_url or "").rstrip("/")
        if not base:
            raise ValueError("api_call 使用 path 但未配置 api_base_url")
        target_url = f"{base}/{path.lstrip('/')}"
    else:
        raise ValueError("api_call 缺少 extra.path 或 extra.url（或 ref 对应模板）")

    query = extra.get("query") or template.get("query")
    if isinstance(query, dict) and query:
        parsed = urlparse(target_url)
        qs = urlencode({str(k): v for k, v in query.items()}, doseq=True)
        sep = "&" if parsed.query else ""
        new_query = f"{parsed.query}{sep}{qs}" if parsed.query else qs
        target_url = urlunparse(parsed._replace(query=new_query))

    body = extra.get("body")
    if body is None and "default_body" in template:
        body = template.get("default_body")
    if body is not None and not isinstance(body, (dict, list, str, bytes)):
        body = str(body)

    headers = dict(extra.get("headers") or template.get("headers") or {})
    timeout_ms = int(extra.get("timeout_ms") or template.get("timeout_ms") or 30000)
    return target_url, method, headers, body, extra.get("expect") or {}, timeout_ms


def _check_expect(
    expect: Dict[str, Any],
    status: int,
    response_text: str,
    parsed_json: Any,
) -> Tuple[bool, str]:
    if not expect:
        return True, ""
    if "status" in expect and int(expect["status"]) != status:
        return False, f"期望 status={expect['status']}，实际 {status}"
    if expect.get("contains"):
        needle = str(expect["contains"])
        if needle not in response_text:
            return False, f"响应体未包含「{needle}」"
    if "json_path" in expect and parsed_json is not None:
        actual = _json_path_get(parsed_json, str(expect["json_path"]))
        if "equals" in expect and actual != expect["equals"]:
            return False, f"{expect['json_path']} 期望 {expect['equals']}，实际 {actual!r}"
        if expect.get("exists") is True and actual is None:
            return False, f"{expect['json_path']} 不存在"
    return True, ""


def execute_api_call(
    page: Page,
    action: Dict[str, Any],
    catalog: Dict[str, Dict[str, Any]],
    api_base_url: str,
) -> Tuple[bool, str]:
    """执行 api_call 动作，复用 page.request 的 Cookie 上下文。"""
    intent = str(action.get("intent") or "")
    try:
        url, method, headers, body, expect, timeout_ms = _merge_request_spec(
            action, catalog, api_base_url
        )
    except ValueError as exc:
        return False, str(exc)

    req_headers = {str(k): str(v) for k, v in headers.items()}
    fetch_kwargs: Dict[str, Any] = {
        "method": method,
        "timeout": timeout_ms,
    }
    if req_headers:
        fetch_kwargs["headers"] = req_headers
    if body is not None:
        fetch_kwargs["data"] = body

    logger.info(
        "api_call 请求 | method=%s | url=%s | intent=%s",
        method,
        url,
        intent[:120],
    )
    try:
        response = page.request.fetch(url, **fetch_kwargs)
    except Exception as exc:
        return False, f"api_call 请求失败: {exc}"

    status = response.status
    try:
        response_text = response.text()
    except Exception:
        response_text = ""
    parsed_json: Any = None
    try:
        parsed_json = response.json()
    except Exception:
        pass

    ok, err = _check_expect(expect if isinstance(expect, dict) else {}, status, response_text, parsed_json)
    snippet = response_text[:200].replace("\n", " ")
    if ok:
        return True, f"api_call 成功 | {method} {url} | status={status} | body={snippet!r}"
    return False, f"api_call 校验失败 | {err} | status={status} | body={snippet!r}"


def skip_post_verify(dispatch_success: bool) -> Tuple[bool, None]:
    """api_call 不做 DOM 步骤后校验，以 dispatch 结果为准。"""
    return bool(dispatch_success), None
