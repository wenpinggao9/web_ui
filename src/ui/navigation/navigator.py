from __future__ import annotations

import importlib.util
import logging
import re
import time
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional
from urllib.parse import urlparse

from playwright.sync_api import Page

from .feature_selectors import FEATURE_SELECTORS
from .menu_scanner import scan as scan_menu
from .feature_cache import load_cache, save_cache

logger = logging.getLogger(__name__)

_SUBMENU_CLICK_RETRIES = 3
_SUBMENU_RETRY_INTERVAL = 1.0  # 每次重试前等待秒数

# Playwright 浏览器断连相关异常类名前缀
_BROWSER_DISCONNECT_MESSAGES = (
    "browser has been closed",
    "target closed",
    "page crashed",
    "disconnected",
    "connection closed",
)


def _is_browser_disconnected(exc: Exception) -> bool:
    """判断异常是否为浏览器断连/页面崩溃等不可恢复错误"""
    msg = str(exc).lower()
    return any(kw in msg for kw in _BROWSER_DISCONNECT_MESSAGES)


def _build_llm_nav_menu_intent(feature: str, next_feature: Optional[str]) -> str:
    """
    构造菜单导航类 click intent。
    文案仍宜避免与正文同名的泛化描述，以免元素解析器选错；侧栏/顶栏范围已在句中写明。
    """
    parts = [
        f"在侧栏、抽屉菜单或顶栏菜单条中，点击用于切换到「{feature}」模块的可点菜单项。",
        "仅限侧栏与顶栏的菜单区域内的入口，不要点击表格、表单、正文里与菜单同名的文字。",
        "若当前可见区域没有与「",
        feature,
        "」明确对应的可点击菜单项，或无法从候选列表中唯一确定目标，则视为无法定位，不要强行选择任意元素。",
    ]
    if next_feature:
        parts.append(
            f"若更具体的目标是下一级「{next_feature}」，可点击能展开或展示该子项的父级菜单（须仍在侧栏或顶栏菜单区内）。"
        )
    return "".join(parts)


def ensure_menu_cache(page: Page, mapping: Optional[Dict[str, Dict]] = None) -> Dict[str, Dict]:
    """
    登录后调用：检查缓存，过期或不存在则扫描页面菜单并写入缓存。
    返回合并后的映射（scanned + static，static 优先）。

    该函数与导航解耦，即使不需要导航也应调用一次，
    以便后续用例直接命中缓存。
    """
    static_map = mapping or FEATURE_SELECTORS

    domain = "unknown"
    try:
        domain = urlparse(page.url).netloc or "unknown"
        domain = re.sub(r"[^\w.\-]", "_", domain)
    except Exception:
        pass

    scanned_map = load_cache(domain)
    if scanned_map is None:
        logger.info("导航菜单缓存无效或不存在，开始扫描 | domain=%s", domain)
        try:
            scanned_map = scan_menu(page)
            if scanned_map:
                save_cache(domain, scanned_map)
                logger.info("导航菜单扫描完成 | domain=%s | 模块数=%d", domain, len(scanned_map))
            else:
                logger.info("导航菜单扫描未发现菜单结构 | domain=%s", domain)
                scanned_map = {}
        except Exception as e:
            logger.warning("导航菜单扫描失败 | domain=%s | err=%s", domain, e)
            scanned_map = {}

    return {**scanned_map, **static_map}


def _ensure_menu_cache(page: Page, mapping: Optional[Dict[str, Dict]] = None) -> Dict[str, Dict]:
    """内部别名，供 navigate_to_feature 调用。"""
    return ensure_menu_cache(page, mapping)


def navigate_to_feature(
    page: Page,
    feature_titles: Optional[Iterable[str]],
    mapping: Optional[Dict[str, Dict]] = None,
    action_dispatcher: Optional[Any] = None,
) -> Page:
    """
    根据 feature_titles 导航到对应模块。
    若点击后在新标签页打开，会切换到新页面并返回该 page，供后续操作使用。

    当 ``FEATURE_SELECTORS``（或传入的 mapping）中无对应 feature 时：**当前版本已暂时关闭**无映射时走大模型点菜单的逻辑，
    仅打日志并跳过该 title；请依赖 ``feature_selectors.py`` 中的静态配置。

    返回值：当前应使用的 Page（可能为新标签页）。若发生过标签切换，会将 ``action_dispatcher.page``
    同步到新页，便于后续执行阶段一致。
    """
    if not feature_titles:
        return page

    # --- 自动扫描导航菜单 ---
    feature_map = _ensure_menu_cache(page, mapping)


    features = list(feature_titles)
    current_page = page

    for i, feature in enumerate(features):
        next_feature = features[i + 1] if i + 1 < len(features) else None

        mapping_item = feature_map.get(feature)
        if not mapping_item:
            # 取最长匹配的 key（而非第一个子串匹配）
            candidates = [k for k in feature_map if k in feature]
            if candidates:
                mapping_item = feature_map[max(candidates, key=len)]
        if not mapping_item:
            # --- 暂时关闭：无静态映射时由大模型根据语义 DOM 点击侧栏菜单（恢复时取消注释下方块，并删掉 warning+continue）---
            # if action_dispatcher is not None:
            #     logger.info("feature 无静态映射，交由大模型根据页面元素决策是否点击菜单: %s", feature)
            #     pages_snapshot = set(current_page.context.pages)
            #     url_before = current_page.url
            #     intent = _build_llm_nav_menu_intent(feature, next_feature)
            #     success, msg = action_dispatcher.dispatch(
            #         {
            #             "type": "click",
            #             "intent": intent,
            #             "extra": {"feature_titles_menu_nav": True},
            #         },
            #         case_id=None,
            #     )
            #     current_page = action_dispatcher.page
            #     if success:
            #         _wait_page_ready(current_page)
            #         new_page = _wait_for_new_tab(current_page, pages_snapshot, timeout_s=10.0)
            #         if new_page:
            #             current_page = new_page
            #             action_dispatcher.page = current_page
            #             logger.info("LLM 菜单导航后已切换到新标签页，后续操作将在新页面执行")
            #             _wait_page_ready(current_page)
            #         elif current_page.url != url_before:
            #             logger.info("LLM 菜单导航后同页 URL 已变化: %s -> %s", url_before, current_page.url)
            #     else:
            #         logger.info(
            #             "LLM 菜单导航未点击（无法解析、无把握或点击失败），继续下一 title: %s | %s",
            #             feature,
            #             msg,
            #         )
            # else:
            #     logger.warning("未找到 feature 映射且未提供 action_dispatcher，跳过导航: %s", feature)
            logger.warning(
                "未找到 feature 静态映射，跳过该段导航（已暂时关闭 LLM 菜单分支，请在 feature_selectors 中配置）: %s",
                feature,
            )
            continue

        menu_selectors = _split_selectors(mapping_item.get("menu"))
        if menu_selectors:
            url_before = current_page.url
            pages_snapshot = set(current_page.context.pages)
            if _click_first(current_page, menu_selectors):
                logger.info("已点击菜单进入模块: %s", feature)
                _wait_page_ready(current_page)
                new_page = _wait_for_new_tab(current_page, pages_snapshot, timeout_s=10.0)
                if new_page:
                    current_page = new_page
                    logger.info("已切换到新标签页，后续子菜单与操作将在新页面执行")
                    _wait_page_ready(current_page)
                else:
                    if current_page.url != url_before:
                        logger.info("菜单点击后发生同页跳转: %s -> %s", url_before, current_page.url)

        submenus = mapping_item.get("submenus") or {}
        sub_to_click: Optional[str] = None
        if next_feature:
            if next_feature in submenus:
                sub_to_click = next_feature
            else:
                candidates = [
                    k for k in submenus
                    if k in next_feature or next_feature in k
                ]
                if candidates:
                    sub_to_click = max(candidates, key=len)

        target_submenu_selectors: Optional[List[str]] = None
        target_submenu_name: Optional[str] = None

        if sub_to_click:
            target_submenu_selectors = _split_selectors(submenus[sub_to_click])
            target_submenu_name = sub_to_click
        elif submenus:
            # 无 next_feature 时，选择名称最短的子菜单（更泛化的入口）
            for sub_feature in sorted(submenus.keys(), key=len):
                sels = _split_selectors(submenus[sub_feature])
                if sels:
                    target_submenu_selectors = sels
                    target_submenu_name = sub_feature
                    break

        if target_submenu_selectors:
            result_page = _click_submenu_with_retry(
                current_page, target_submenu_selectors,
                feature, target_submenu_name,
            )
            if result_page is not None:
                current_page = result_page
                _wait_page_ready(current_page)

    return current_page


def load_feature_mapping(path_str: Optional[str]) -> Optional[Dict[str, Dict]]:
    """从配置提供的 python 文件动态加载 FEATURE_SELECTORS"""
    if not path_str:
        return None
    path = Path(path_str)
    if not path.exists():
        logger.warning("feature_mapping_file 不存在: %s", path)
        return None
    spec = importlib.util.spec_from_file_location("dynamic_feature_selectors", path)
    if not spec or not spec.loader:  # pragma: no cover - 防御
        return None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)  # type: ignore
    return getattr(module, "FEATURE_SELECTORS", None)


def _wait_for_new_tab(current_page: Page, pages_before: set, timeout_s: float = 10.0) -> Optional[Page]:
    """等待浏览器新标签页打开并返回它；超时返回 None。跳过已关闭的标签页。"""
    intervals = int(timeout_s / 0.25)
    for _ in range(intervals):
        new_pages = set(current_page.context.pages) - pages_before
        if new_pages:
            # 按创建时间排序取最新标签页，保证确定性；排除已关闭的
            candidates = sorted(new_pages, key=lambda p: p.url)
            for candidate in candidates:
                try:
                    if not candidate.is_closed():
                        return candidate
                except Exception:
                    continue
        time.sleep(0.25)
    return None


def _click_submenu_with_retry(
    page: Page,
    selectors: List[str],
    parent_feature: str,
    sub_name: Optional[str],
) -> Optional[Page]:
    """
    点击子菜单，失败时重试最多 _SUBMENU_CLICK_RETRIES 次。
    若当前页面找不到子菜单，会遍历浏览器所有标签页作为兜底（解决新标签页未被检测到的问题）。
    返回成功点击子菜单的 Page；全部失败返回 None。
    """
    base_timeout = 5000
    for attempt in range(1, _SUBMENU_CLICK_RETRIES + 1):
        timeout = base_timeout + (attempt - 1) * 3000
        if _click_first(page, selectors, timeout=timeout):
            logger.info("已点击子菜单: %s -> %s (attempt=%d)", parent_feature, sub_name, attempt)
            return page
        logger.warning(
            "子菜单点击失败 (attempt=%d/%d): %s -> %s，%.1fs 后重试",
            attempt, _SUBMENU_CLICK_RETRIES, parent_feature, sub_name,
            _SUBMENU_RETRY_INTERVAL,
        )
        time.sleep(_SUBMENU_RETRY_INTERVAL)
        _wait_page_ready(page, timeout=3000)

    logger.info("当前页未找到子菜单，开始扫描所有标签页: %s -> %s", parent_feature, sub_name)
    try:
        other_pages = [p for p in page.context.pages if p is not page and not p.is_closed()]
    except Exception:
        other_pages = []

    for candidate in other_pages:
        try:
            _wait_page_ready(candidate, timeout=5000)
            if _click_first(candidate, selectors, timeout=5000):
                logger.info("在其他标签页找到并点击子菜单: %s -> %s", parent_feature, sub_name)
                return candidate
        except Exception:
            continue

    logger.error("子菜单点击最终失败（含跨标签页扫描）: %s -> %s", parent_feature, sub_name)
    return None


def _wait_page_ready(page: Page, timeout: int = 10000) -> None:
    """
    等待页面就绪。优先 networkidle；超时则回退到 load，避免因轮询/长连接导致永远不 idle。
    浏览器断连等致命错误会向上传播，不被吞掉。
    """
    try:
        page.wait_for_load_state("networkidle", timeout=timeout)
    except Exception as exc:
        # 浏览器断连 / 页面崩溃 — 向上传播，不要吞掉
        if _is_browser_disconnected(exc):
            raise
        try:
            page.wait_for_load_state("load", timeout=2000)
        except Exception as exc2:
            if _is_browser_disconnected(exc2):
                raise
            pass  # 已加载则忽略
        logger.debug("networkidle 超时，已回退到 load 或继续")


def _split_selectors(selector_str: Optional[str]) -> List[str]:
    if not selector_str:
        return []
    return [s.strip() for s in selector_str.split(",") if s.strip()]


def _click_first(page: Page, selectors: List[str], timeout: int = 5000) -> bool:
    """尝试按顺序点击第一个可见的 selector；使用 Locator 避免 wait+click 竞态。"""
    for sel in selectors:
        try:
            loc = page.locator(sel).first
            loc.wait_for(state="visible", timeout=timeout)
            loc.click(timeout=timeout)
            return True
        except Exception:
            continue
    return False


__all__ = ["navigate_to_feature", "load_feature_mapping"]

