"""页面就绪守卫：确保在抽取语义 DOM 前页面已进入稳定状态"""

from __future__ import annotations

import logging
import re
import time
from typing import Optional

from playwright.sync_api import Page

logger = logging.getLogger(__name__)


class PageNotReadyError(Exception):
    """页面未就绪异常"""
    pass


class PageReadyGuard:
    """页面就绪守卫：确保页面在抽取 DOM 前已进入稳定状态"""
    
    # 页面准备阶段的关键词（如果 intent 包含这些，说明是页面准备阶段，不应该抽取 DOM）
    PREPARATION_KEYWORDS = {
        "登录", "登入", "login", "signin",
        "授权", "认证", "auth",
        "重置密码", "reset password",
        "首次", "first time",
        "欢迎", "welcome",
    }
    
    # 登录页面的特征关键词
    LOGIN_PAGE_INDICATORS = {
        "登录", "登入", "login", "signin", "sign in",
        "用户名", "username", "密码", "password",
        "忘记密码", "forgot password",
    }

    # 页面仍在加载中的常见关键词（中英文）
    LOADING_INDICATORS = {
        "loading", "loading...",
        "加载中", "页面加载中", "请稍候", "请稍等",
        "initializing", "初始化中",
    }
    
    @staticmethod
    def ensure_ready(page: Page, intent: str, max_wait_time: int = 5000) -> None:
        """
        确保页面已就绪，可以安全抽取语义 DOM
        
        Args:
            page: Playwright Page 对象
            intent: 动作意图描述
            max_wait_time: 最大等待时间（毫秒），默认 5 秒
        
        Raises:
            PageNotReadyError: 如果页面未就绪
        """
        # 1. 检查是否是页面准备阶段（不应该抽取 DOM）
        if PageReadyGuard._is_preparation_phase(intent):
            logger.debug("检测到页面准备阶段动作，跳过页面就绪检查: %s", intent)
            return
        
        # 2. 等待页面基础加载完成
        try:
            page.wait_for_load_state("load", timeout=max_wait_time)
            # 额外等待 300ms，确保 SPA 渲染完成
            time.sleep(0.3)
        except Exception as e:
            logger.warning("等待页面 networkidle 超时: %s", e)
            # 即使超时也继续，可能页面已经可用

        # 2.1 轻量“加载中”自动重试机制（最小侵入）
        # 目标：避免在新标签页刚打开、页面还停留在 Loading 壳时就抽取 DOM。
        PageReadyGuard._retry_if_loading(page, intent, max_wait_time=max_wait_time)
        
        # 3. 检查页面内容是否与 intent 匹配
        # 注意：这里只记录警告，不抛出异常，因为：
        # - 导航可能失败，页面停留在首页，但仍可能有可操作元素
        # - 应该尝试抽取 DOM，让 LLM 来判断是否找到目标元素
        # - 只有明确的登录页才返回 False（在 _page_matches_intent 中处理）
        page_match_result = PageReadyGuard._page_matches_intent(page, intent)
        if not page_match_result:
            # 只有在明确检测到登录页时才抛出异常
            logger.error(
                "页面未就绪：检测到登录页面，但 intent 是业务操作。"
                "可能原因：1) 登录未完成 2) 导航失败 3) 页面跳转异常。"
                "意图: %s",
                intent
            )
            raise PageNotReadyError(
                f"页面未就绪：检测到登录页面，但 intent 是业务操作: {intent}。"
                f"可能原因：登录未完成、导航失败或页面跳转异常"
            )
        
        # 4. 检查是否有阻塞性弹窗（登录弹窗、授权弹窗等）
        if PageReadyGuard._has_blocking_dialog(page):
            logger.warning("检测到阻塞性弹窗，页面可能未就绪")
            # 不抛出异常，但记录警告
        
        logger.debug("页面就绪检查通过，intent: %s", intent)

    @staticmethod
    def _retry_if_loading(page: Page, intent: str, max_wait_time: int = 5000) -> None:
        """
        若页面仍处于 Loading 状态，自动等待并重试若干次。
        该机制仅做“延迟抽取”而不改变主流程判断，尽量降低对现有逻辑的干扰。
        """
        # 准备阶段动作（登录/授权）不做此重试，避免影响原有登录流程
        if PageReadyGuard._is_preparation_phase(intent):
            return

        deadline = time.time() + max(max_wait_time, 1000) / 500.0
        retry = 0
        while time.time() < deadline:
            is_loading, reason = PageReadyGuard._is_loading_state(page)
            if not is_loading:
                if retry > 0:
                    logger.info("页面已脱离加载状态，继续后续就绪检查（重试 %d 次）", retry)
                return

            retry += 1
            logger.info("检测到页面仍在加载中（%s），等待后重试（第 %d 次）", reason, retry)
            try:
                # 尝试推动页面事件循环（对 SPA 首屏渲染有帮助）
                page.wait_for_load_state("domcontentloaded", timeout=1000)
            except Exception:
                pass
            time.sleep(0.5)

        # 超过等待预算后不阻断，保留原有“尽量继续执行”的策略
        logger.warning("页面在就绪检查阶段仍疑似处于加载状态，继续后续逻辑以避免过度阻塞")

    @staticmethod
    def _is_loading_state(page: Page) -> tuple[bool, str]:
        """
        判断当前页面是否仍在“加载壳”阶段。
        返回：(是否加载中, 原因说明)
        """
        try:
            current_url = (page.url or "").lower()
            # 典型 token 跳转页，通常会快速重定向
            if "/skip/login" in current_url:
                return True, "URL 仍在 /skip/login 跳转页"

            try:
                visible_text = (page.inner_text("body") or "").strip()
            except Exception:
                visible_text = ""

            text_lower = visible_text.lower()
            for kw in PageReadyGuard.LOADING_INDICATORS:
                if kw in text_lower:
                    return True, f"页面文本包含加载关键词: {kw}"

            # 文本极少且包含 loading 语义，视为加载壳
            if 0 < len(visible_text) <= 30 and ("loading" in text_lower or "加载" in visible_text):
                return True, "页面可见文本过少且疑似加载壳"

            return False, ""
        except Exception as e:
            logger.debug("检测加载状态时出错: %s", e)
            return False, ""
    
    @staticmethod
    def _is_preparation_phase(intent: str) -> bool:
        """
        判断是否是页面准备阶段（登录、授权等）
        
        Args:
            intent: 动作意图
        
        Returns:
            如果是准备阶段返回 True
        """
        intent_lower = intent.lower()
        for keyword in PageReadyGuard.PREPARATION_KEYWORDS:
            if keyword.lower() in intent_lower:
                return True
        return False
    
    @staticmethod
    def _page_matches_intent(page: Page, intent: str) -> bool:
        """
        检查页面内容是否与 intent 匹配
        
        Args:
            page: Playwright Page 对象
            intent: 动作意图
        
        Returns:
            如果匹配返回 True
        """
        try:
            # 获取页面 HTML 内容和可见文本
            html_content = page.content().lower()
            try:
                visible_text = page.inner_text("body").lower()
            except Exception:
                visible_text = html_content
            
            intent_lower = intent.lower()
            
            # 1. 精确检查是否是登录页
            # 使用多重条件判断，提高准确性：
            # - URL 包含 /login（最可靠）
            # - 或（包含登录关键词 + 有登录表单）
            current_url = page.url.lower()
            url_is_login = "/login" in current_url or "/signin" in current_url or current_url.endswith("/login") or current_url.endswith("/signin")
            
            has_login_keywords = any(
                indicator in html_content or indicator in visible_text
                for indicator in PageReadyGuard.LOGIN_PAGE_INDICATORS
            )
            
            # 检查是否有登录表单（密码输入框是登录页的强特征）
            has_login_form = False
            try:
                # 检查是否有可见的密码输入框（登录页的强特征）
                # 使用 locator 检查，更可靠
                password_locator = page.locator("input[type='password']")
                password_count = password_locator.count()
                
                if password_count > 0:
                    # 检查第一个密码输入框是否可见
                    try:
                        password_locator.first.wait_for(state="visible", timeout=500)
                        has_login_form = True
                        logger.debug("检测到登录表单（有可见的密码输入框）")
                    except Exception:
                        # 如果检查可见性失败，认为没有登录表单（避免误判）
                        pass
            except Exception as e:
                logger.debug("检查登录表单时出错: %s", e)
                # 出错时默认认为没有登录表单，避免误判
            
            # 判断是否是登录页：
            # - URL 包含 /login（最可靠）
            # - 或（有登录关键词 + 有登录表单）
            is_login_page = url_is_login or (has_login_keywords and has_login_form)
            
            if is_login_page and not PageReadyGuard._is_preparation_phase(intent):
                logger.warning(
                    "检测到登录页面，但 intent 是业务操作: %s。"
                    "判断依据: URL包含/login=%s, 有登录关键词=%s, 有登录表单=%s。"
                    "页面可能未完成登录或导航。当前URL: %s",
                    intent, url_is_login, has_login_keywords, has_login_form, current_url
                )
                return False
            
            # 如果只有登录关键词但没有登录表单，可能是登录后的首页，记录警告但继续
            if has_login_keywords and not has_login_form and not PageReadyGuard._is_preparation_phase(intent):
                logger.debug(
                    "页面包含登录关键词但无登录表单，可能是登录后的首页。继续执行: %s",
                    intent
                )
            
            # 2. 提取 intent 中的业务关键词（中文词汇）
            # 改进：先提取所有中文字符，然后按常见分隔符和动作词拆分
            # 这样可以避免将 "在删除操作弹窗中点击" 当作一个词
            chinese_text = re.sub(r'[^\u4e00-\u9fff]', ' ', intent)  # 将非中文字符替换为空格
            chinese_text = re.sub(r'\s+', ' ', chinese_text).strip()  # 合并多个空格
            
            # 按常见分隔符和动作词拆分
            # 动作词和分隔符：点击、输入、验证、检查、选择、删除、提交、保存、在、中、的、按钮、弹窗、对话框
            split_pattern = r'[点击输入验证检查选择删除提交保存在中的按钮弹窗对话框操作]+'
            words = re.split(split_pattern, chinese_text)
            # 过滤空字符串和单字符，保留有意义的业务词汇
            chinese_words = [w.strip() for w in words if w.strip() and len(w.strip()) >= 2]
            
            # 如果 intent 包含明显的业务关键词（中文），检查页面是否包含
            if chinese_words and len(chinese_words) > 0:
                # 过滤掉常见的动作词和单字词
                action_words = {"点击", "输入", "验证", "检查", "选择", "删除", "提交", "保存", "操作", "按钮"}
                business_keywords = [w for w in chinese_words if w not in action_words and len(w) >= 2]
                
                if business_keywords:
                    # 检查页面是否包含这些业务关键词
                    matched_keywords = [
                        kw for kw in business_keywords 
                        if kw in html_content or kw in visible_text
                    ]
                    
                    # 如果有关键词但都不匹配，可能页面不对
                    if len(matched_keywords) == 0 and len(business_keywords) >= 1:
                        # 对于单个关键词，可能是提取不准确，只记录警告
                        # 对于多个关键词都不匹配，更可能是页面不对
                        if len(business_keywords) >= 2:
                            logger.warning(
                                "页面内容与 intent 关键词不匹配。Intent: %s, 业务关键词: %s, 页面未包含任何关键词",
                                intent, business_keywords[:3]
                            )
                            # 不直接返回 False，因为可能是页面还在加载中
            
            return True
            
        except Exception as e:
            logger.warning("检查页面内容匹配时出错: %s", e)
            # 出错时默认返回 True，避免过度阻塞
            return True
    
    @staticmethod
    def _has_blocking_dialog(page: Page) -> bool:
        """
        检查是否有阻塞性弹窗（登录弹窗、授权弹窗等）
        
        Args:
            page: Playwright Page 对象
        
        Returns:
            如果有阻塞性弹窗返回 True
        """
        try:
            # 检查常见的弹窗选择器
            dialog_selectors = [
                "div[role='dialog']",
                ".el-dialog",
                ".ant-modal",
                ".modal",
                "[class*='dialog']",
                "[class*='modal']",
            ]
            
            for selector in dialog_selectors:
                try:
                    # 检查弹窗是否可见
                    dialog = page.locator(selector).first
                    dialog.wait_for(state="visible", timeout=500)
                    # 检查弹窗内容是否包含登录/授权相关文本
                    dialog_text = dialog.inner_text(timeout=500).lower()
                    blocking_keywords = ["登录", "登入", "授权", "认证", "login", "auth"]
                    if any(kw in dialog_text for kw in blocking_keywords):
                            logger.warning("检测到阻塞性弹窗: %s", selector)
                            return True
                except Exception:
                    # 选择器不存在或不可见，继续检查下一个
                    continue
            
            return False
            
        except Exception as e:
            logger.debug("检查阻塞性弹窗时出错: %s", e)
            return False


__all__ = ["PageReadyGuard", "PageNotReadyError"]
