from __future__ import annotations

import logging
import re
from typing import Dict
from urllib.parse import urlparse

from playwright.sync_api import Page

logger = logging.getLogger(__name__)


def url_suggests_login_route(url: str) -> bool:
    """识别 hash 路由 SPA 的登录页。仅以 **fragment 首末段** 与 **path 后缀** 判断，避免 query 里嵌套 ``#/login`` 子串导致误判。"""
    if not url or url.strip().lower() in ("about:blank", "chrome://new-tab-page/"):
        return False
    parsed = urlparse(url)
    frag = (parsed.fragment or "").lower()
    if frag:
        parts = [p for p in frag.split("/") if p]
        if parts and (
            parts[0] in ("login", "signin")
            or parts[-1] in ("login", "signin")
        ):
            return True
    path = (parsed.path or "").lower().rstrip("/")
    if path.endswith("/login") or path.endswith("/signin"):
        return True
    return False


def _same_origin(page_url: str, base_url: str) -> bool:
    try:
        h1 = urlparse(page_url or "").netloc
        h2 = urlparse(base_url or "").netloc
        return bool(h1 and h2 and h1 == h2)
    except Exception:
        return False


def login(page: Page, ui_settings: Dict, *, force: bool = True) -> None:
    """
    基于 settings.yaml 的 ui_automation 配置执行登录。
    如缺少账号或密码，直接跳过（记录 warning）。

    - goto 后若 URL 已不在登录路由，则跳过填充（适用于已登录重定向）。
    - force=False 且当前页与 base_url 同域、且 URL 不像登录路由时，**不执行 goto**，
      用于同一浏览器会话内连续跑多条用例，避免把业务页拉回登录入口导致错填、菜单定位失败。
    """
    base_url = ui_settings.get("base_url") or ""
    username = ui_settings.get("login_username") or ui_settings.get("login", {}).get("username")
    password = ui_settings.get("login_password") or ui_settings.get("login", {}).get("password")

    if not base_url:
        logger.warning("未配置 base_url，跳过自动登录")
        return

    cur = (page.url or "").strip()
    if not force and cur and cur.lower() not in ("about:blank",):
        if _same_origin(cur, base_url) and not url_suggests_login_route(cur):
            logger.info("同一会话已在应用内路由，跳过自动登录（force=False）| url=%s", page.url)
            return

    logger.info("执行自动登录，base_url=%s force=%s", base_url, force)
    try:
        page.goto(base_url, wait_until="domcontentloaded", timeout=20000)
    except Exception as goto_exc:
        logger.warning("goto 超时或失败，尝试继续: %s", goto_exc)
        try:
            page.wait_for_load_state("load", timeout=5000)
        except Exception:
            pass

    if not url_suggests_login_route(page.url):
        logger.info("检测到已登录状态（当前非登录路由），跳过登录表单填写 | url=%s", page.url)
        return

    if not username or not password:
        logger.warning("登录账号或密码缺失，跳过自动填充")
        return

    user_selectors = ["input[name='username']", "#username", "input[type='text']"]
    pwd_selectors = ["input[name='password']", "#password", "input[type='password']"]
    btn_selectors = ["button[type='submit']", "button:has-text('登录')", "button:has-text('登入')"]

    def fill_first(selectors, value) -> bool:
        for sel in selectors:
            try:
                page.wait_for_selector(sel, timeout=2000)
                page.fill(sel, value)
                return True
            except Exception:
                continue
        return False

    def fill_by_accessible_user() -> bool:
        for name in (
            "请输入身份证号/手机号",
            "请输入用户名",
            "用户名",
            "手机号",
            "账号",
        ):
            try:
                loc = page.get_by_role("textbox", name=re.compile(re.escape(name)))
                if loc.count():
                    try:
                        loc.first.wait_for(state="visible", timeout=3000)
                    except Exception:
                        continue
                    if loc.first.is_visible():
                        loc.first.fill(username)
                        return True
            except Exception:
                continue
        return False

    def fill_by_accessible_pwd() -> bool:
        for name in ("请输入登录密码", "密码", "登录密码"):
            try:
                loc = page.get_by_role("textbox", name=re.compile(re.escape(name)))
                if loc.count():
                    try:
                        loc.first.wait_for(state="visible", timeout=3000)
                    except Exception:
                        continue
                    if loc.first.is_visible():
                        loc.first.fill(password)
                        return True
            except Exception:
                continue
        try:
            loc = page.get_by_placeholder(re.compile("密码"))
            if loc.count():
                try:
                    loc.first.wait_for(state="visible", timeout=3000)
                except Exception:
                    pass
                else:
                    if loc.first.is_visible():
                        loc.first.fill(password)
                        return True
        except Exception:
            pass
        return False

    filled_user = fill_first(user_selectors, username) or fill_by_accessible_user()
    filled_pwd = fill_first(pwd_selectors, password) or fill_by_accessible_pwd()
    clicked = False
    for sel in btn_selectors:
        try:
            page.wait_for_selector(sel, timeout=1000)
            page.click(sel, timeout=1000)
            clicked = True
            break
        except Exception:
            continue
    if not clicked:
        try:
            btn = page.get_by_role("button", name=re.compile("^登录$|^登入$"))
            if btn.count():
                try:
                    btn.first.wait_for(state="visible", timeout=3000)
                except Exception:
                    pass
                else:
                    if btn.first.is_visible():
                        btn.first.click(timeout=2000)
                        clicked = True
        except Exception:
            pass

    if not (filled_user and filled_pwd and clicked):
        logger.warning("自动登录可能未成功 | user_filled=%s pwd_filled=%s clicked=%s", filled_user, filled_pwd, clicked)
    try:
        page.wait_for_load_state("networkidle", timeout=5000)
    except Exception as exc:
        if _is_browser_disconnected(exc):
            raise
        try:
            page.wait_for_load_state("load", timeout=5000)
        except Exception as exc2:
            if _is_browser_disconnected(exc2):
                raise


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


__all__ = ["login", "url_suggests_login_route"]
