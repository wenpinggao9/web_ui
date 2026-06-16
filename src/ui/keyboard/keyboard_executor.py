from __future__ import annotations

import logging
import re
from typing import Any, Dict, Optional, Tuple

from playwright.sync_api import Page

logger = logging.getLogger(__name__)


class KeyboardActionExecutor:
    """独立的键盘动作执行器（按需加载，不与 click/fill 能力耦合）。"""

    def __init__(self, page: Page) -> None:
        self.page = page

    @staticmethod
    def _normalize_key(raw_key: Optional[str], intent: str = "") -> str:
        key = (raw_key or "").strip()
        if not key:
            if "enter" in intent.lower() or "回车" in intent:
                return "Enter"
            return "Enter"

        aliases = {
            "回车": "Enter",
            "enter": "Enter",
            "esc": "Escape",
            "escape": "Escape",
            "tab": "Tab",
            "空格": "Space",
            "space": "Space",
            "上": "ArrowUp",
            "下": "ArrowDown",
            "左": "ArrowLeft",
            "右": "ArrowRight",
        }
        lower_key = key.lower()
        if lower_key in aliases:
            return aliases[lower_key]
        if key in aliases:
            return aliases[key]
        return key

    @staticmethod
    def _extract_key_from_action(value: Any, extra: Dict[str, Any], intent: str) -> str:
        if isinstance(extra.get("key"), str) and extra.get("key").strip():
            return KeyboardActionExecutor._normalize_key(extra.get("key"), intent)
        if isinstance(value, str) and value.strip():
            return KeyboardActionExecutor._normalize_key(value, intent)

        intent_lower = intent.lower()
        if "enter" in intent_lower or "回车" in intent:
            return "Enter"
        if "esc" in intent_lower or "escape" in intent_lower:
            return "Escape"
        return "Enter"

    @staticmethod
    def _is_global(extra: Dict[str, Any], selector: Optional[str], intent: str) -> bool:
        scope = str(extra.get("scope") or "").strip().lower()
        if scope in ("global", "page"):
            return True
        if scope in ("element", "locator"):
            return False

        if selector and selector not in ("", "body"):
            return False

        return bool(re.search(r"全局|快捷键|global", intent or "", flags=re.IGNORECASE))

    def execute_press(
        self,
        *,
        selector: Optional[str],
        value: Any,
        extra: Optional[Dict[str, Any]],
        intent: str = "",
    ) -> Tuple[bool, str]:
        ext = extra or {}
        key = self._extract_key_from_action(value, ext, intent)
        is_global = self._is_global(ext, selector, intent)
        timeout = int(ext.get("timeout_ms") or 3000)
        logger.info(
            "键盘动作解析 | key=%s | mode=%s | selector=%s | timeout_ms=%s",
            key,
            "global/page" if is_global or not selector or selector == "body" else "element",
            selector or "body",
            timeout,
        )

        if is_global:
            self.page.keyboard.press(key)
            return True, f"全局按键执行成功: {key}"

        if not selector or selector == "body":
            # 无 selector 时退化为页面级按键，避免因缺少元素定位导致失败。
            self.page.keyboard.press(key)
            return True, f"页面级按键执行成功: {key}"

        try:
            loc = self.page.locator(selector).first
            loc.wait_for(state="visible", timeout=timeout)
            try:
                loc.focus(timeout=timeout)
            except Exception:
                loc.click(timeout=timeout)
            loc.press(key, timeout=timeout)
            return True, f"元素级按键执行成功: {key}"
        except Exception as exc:
            logger.warning("元素级按键失败，回退页面级按键 | selector=%s | key=%s | err=%s", selector, key, exc)
            self.page.keyboard.press(key)
            return True, f"元素级失败后已回退页面级按键: {key}"

