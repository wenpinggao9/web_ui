"""api_call 扩展单元测试。"""

from __future__ import annotations

import pytest

from src.ui.actions.action_types import ALLOWED_ACTIONS, API_CALL_ACTIONS, get_allowed_actions
from src.ui.extensions.api_call.catalog import format_api_catalog_for_prompt, resolve_api_base_url
from src.ui.extensions.api_call.executor import _merge_request_spec


def test_api_call_not_in_default_allowed():
    assert "api_call" not in ALLOWED_ACTIONS
    assert "api_call" in get_allowed_actions(enable_api_call=True)


def test_resolve_api_base_url_from_page_url():
    cfg = {}
    assert resolve_api_base_url(cfg, "http://127.0.0.1:8080/#/login") == "http://127.0.0.1:8080"
    assert resolve_api_base_url({"api_base_url": "https://api.test"}, "") == "https://api.test"


def test_merge_request_spec_with_ref():
    catalog = {
        "create_role": {
            "method": "POST",
            "path": "/api/v1/roles",
            "default_body": {"status": 1},
        }
    }
    action = {
        "extra": {
            "ref": "create_role",
            "body": {"name": "x"},
        }
    }
    url, method, _headers, body, _expect, timeout = _merge_request_spec(
        action, catalog, "https://api.example.com"
    )
    assert method == "POST"
    assert url == "https://api.example.com/api/v1/roles"
    assert body == {"name": "x"}
    assert timeout == 30000


def test_format_api_catalog_for_prompt():
    text = format_api_catalog_for_prompt(
        {"list_roles": {"method": "GET", "path": "/api/v1/roles"}}
    )
    assert "list_roles" in text
    assert "api_call" in text
