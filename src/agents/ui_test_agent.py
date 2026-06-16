"""UI 自动化测试 Agent - 重构版本：支持多用例独立处理"""

from __future__ import annotations

import copy
import json
import logging
import os
import time
from datetime import datetime
from html import escape
from pathlib import Path
from typing import Any, Dict, List, Optional

from playwright.sync_api import Browser, Page, Playwright, sync_playwright

from src.ui.login.authenticator import login as ui_login, url_suggests_login_route
from src.ui.modules.file_manager import FileManager
from src.ui.modules.llm_client import LLMClient
from src.ui.modules.playwright_reporter import PlaywrightReporter
from src.ui.modules.playwright_runner import PlaywrightRunner
from src.ui.modules.precondition_expand import expand_preconditions_to_operational_steps
from src.ui.modules.prompt_builder import (
    build_ui_action_prompt,
    get_system_prompt,
    normalize_success_expectation_assertions,
)
from src.ui.navigation.navigator import load_feature_mapping, navigate_to_feature, ensure_menu_cache
from src.ui.parser.case_order_llm import reorder_cases_after_parse
from src.ui.parser.case_prerequisite import collect_prerequisite_chain
from src.ui.parser.test_parser import parse_testcase
from src.ui.resources.auto_upload_resources import maybe_apply_auto_upload_resources
from src.utils.config import load_settings, resolve_config_value, resolve_env_or_value
from src.utils.watermark import apply_watermark_to_report, load_watermark_config, watermark_html_extras, watermark_html_footer
from src.utils.llm_adapter import resolve_thinking_payload

logger = logging.getLogger(__name__)

# 本文件在 src/agents/ 下，向上两级为仓库根（勿用 parents[3]，否则会指到仓库的父目录）
_REPO_ROOT = Path(__file__).resolve().parents[2]

class UITestAgent:
    """
    UI 自动化测试 Agent - 重构版本
    
    核心特性：
    - 支持从单个 Markdown/XMind 文件解析多个用例
    - 每个用例独立生成 Prompt 和 LLM 调用
    - 每个用例生成独立的目录结构
    - 记录所有中间环节（解析、Prompt、模型输出、代码、日志、截图、报告）
    - 模块化设计，易于维护和扩展
    """

    def __init__(
        self, 
        config_override: Optional[Dict[str, Any]] = None, 
        save_debug_files: bool = True, 
        task_id: Optional[str] = None,
        upload_files: Optional[Dict[str, Any]] = None,
        local_file_config: Optional[Dict[str, str]] = None,
    ) -> None:
        """
        初始化 Agent，加载配置并初始化浏览器
        
        Args:
            config_override: 可选的配置覆盖字典，支持覆盖以下配置：
                - llm: LLM相关配置（api_key, base_url, model, temperature, max_tokens, timeout, max_retries, retry_delay）
                - browser: 浏览器配置（headless, browser_type, launch_args）
                - ui_automation: UI自动化配置（base_url, login_username, login_password）
            save_debug_files: 是否保存调试文件（parsed_case.json, model_prompt_used.md, model_raw_output.json, process_log.json），默认True
            task_id: 任务ID（可选）
            upload_files: 上传文件映射，格式：{"file_name": Path/str(实际文件路径)}（用于 source="upload" 的资源）
            local_file_config: 本地文件配置映射，格式：{"file_name": "绝对路径"}（用于 source="local" 的资源）
        """
        settings = load_settings()
        format_cfg: Dict[str, Any] = settings.get("format", {}) or {}
        ui_cfg: Dict[str, Any] = settings.get("ui_test", {}) or {}
        ui_auto_cfg: Dict[str, Any] = settings.get("ui_automation", {}) or {}
        base_llm_cfg: Dict[str, Any] = settings.get("llm", {}) or {}
        llm_cfg: Dict[str, Any] = {**base_llm_cfg, **(ui_cfg.get("llm", {}) or {})}
        
        # 应用配置覆盖
        if config_override:
            override_llm = config_override.get("llm", {})
            override_browser = config_override.get("browser", {})
            override_ui_auto = config_override.get("ui_automation", {})
            
            # 覆盖 LLM 配置
            if override_llm:
                llm_cfg = {**llm_cfg, **override_llm}
            
            # 覆盖浏览器配置
            if override_browser:
                ui_cfg = {**ui_cfg, "browser": {**(ui_cfg.get("browser", {}) or {}), **override_browser}}
            
            # 覆盖 UI 自动化配置
            if override_ui_auto:
                ui_auto_cfg = {**ui_auto_cfg, **override_ui_auto}
        
        self.settings_ui_automation = ui_auto_cfg

        self._test_files_library_path: Path = _REPO_ROOT / "test_assets"
        _lib_raw = ui_auto_cfg.get("test_files_library_dir")
        if _lib_raw:
            _lp = Path(str(_lib_raw).strip())
            self._test_files_library_path = _lp if _lp.is_absolute() else (_REPO_ROOT / _lp)
        self._default_upload_file_name: str = str(
            ui_auto_cfg.get("default_upload_file_name") or "sample.docx"
        )
        self._upload_ref_key: str = str(
            ui_auto_cfg.get("upload_ref_key") or "upload_file"
        )
        self._enable_flow_canvas: bool = bool(ui_auto_cfg.get("enable_flow_canvas", False))
        self._enable_api_call: bool = bool(ui_auto_cfg.get("enable_api_call", False))
        from src.ui.modules.flow_canvas.settings_loader import load_flow_canvas_inspector_config
        self._flow_canvas_config = load_flow_canvas_inspector_config(ui_auto_cfg)
        self._asset_library_dirs: List[Path] = []
        if self._test_files_library_path.is_dir():
            self._asset_library_dirs.append(self._test_files_library_path.resolve())

        # 初始化 LLM 客户端
        api_key = resolve_config_value(llm_cfg.get("api_key_env"), llm_cfg.get("api_key"))
        base_url = resolve_config_value(llm_cfg.get("base_url_env"), llm_cfg.get("base_url"))
        model = resolve_config_value(llm_cfg.get("model_env"), llm_cfg.get("model"))
        temperature = llm_cfg.get("temperature", 0.2)
        max_tokens = llm_cfg.get("max_tokens", 1024)
        timeout = float(llm_cfg.get("timeout", 300.0))  # 默认 300 秒
        max_retries = int(llm_cfg.get("max_retries", 3))  # 默认重试 3 次
        retry_delay = float(llm_cfg.get("retry_delay", 2.0))  # 默认延迟 2 秒
        llm_thinking = resolve_thinking_payload(llm_cfg, format_cfg)

        self.llm_client = LLMClient(
            api_key=api_key,
            base_url=base_url,
            model=model,
            temperature=temperature,
            max_tokens=max_tokens,
            timeout=timeout,
            max_retries=max_retries,
            retry_delay=retry_delay,
            thinking=llm_thinking,
            observability=None,  # 稍后在 _observability 初始化后设置
        )

        # 初始化浏览器配置
        browser_cfg: Dict[str, Any] = ui_cfg.get("browser", {}) or {}
        self.headless: bool = bool(browser_cfg.get("headless", True))
        self.browser_type: str = (browser_cfg.get("browser_type") or "chromium").lower()
        self.launch_args: List[str] = browser_cfg.get("launch_args", [])
        _dsf_raw = browser_cfg.get("device_scale_factor", 1)
        _dsf_env = os.environ.get("PW_DEVICE_SCALE_FACTOR", "").strip()
        if _dsf_env:
            try:
                _dsf_raw = float(_dsf_env)
            except ValueError:
                logger.warning("PW_DEVICE_SCALE_FACTOR 无效 %r，使用配置 device_scale_factor", _dsf_env)
        try:
            _dsf = float(_dsf_raw)
        except (TypeError, ValueError):
            _dsf = 1.0
        if _dsf <= 0 or _dsf > 10:
            logger.warning("device_scale_factor=%s 超出合理范围 (0,10]，使用 1", _dsf_raw)
            _dsf = 1.0
        self.device_scale_factor: float = _dsf

        def _viewport_dim(cfg_key: str, env_key: str, default: int) -> int:
            raw = browser_cfg.get(cfg_key, default)
            ev = os.environ.get(env_key, "").strip()
            if ev:
                try:
                    raw = int(ev)
                except ValueError:
                    logger.warning("%s 无效 %r，使用配置 %s", env_key, ev, cfg_key)
            try:
                v = int(raw)
            except (TypeError, ValueError):
                v = default
            if v < 320 or v > 7680:
                logger.warning("%s=%s 超出 [320,7680]，使用 %s", cfg_key, raw, default)
                v = default
            return v

        self.viewport_width: int = _viewport_dim(
            "viewport_width", "PW_VIEWPORT_WIDTH", 2560
        )
        self.viewport_height: int = _viewport_dim(
            "viewport_height", "PW_VIEWPORT_HEIGHT", 1271
        )

        self.base_url: str = ui_auto_cfg.get("base_url", "") or ""
        self._api_catalog: Dict[str, Dict[str, Any]] = {}
        self._api_base_url: str = ""
        if self._enable_api_call:
            from src.ui.extensions.api_call import load_api_catalog, resolve_api_base_url
            self._api_catalog = load_api_catalog(
                ui_auto_cfg.get("api_catalog_file"),
                _REPO_ROOT,
            )
            self._api_base_url = resolve_api_base_url(ui_auto_cfg, self.base_url)
        self.reorder_cases_after_parse: bool = bool(ui_cfg.get("reorder_cases_after_parse", True))
        self._pre_step_readiness: bool = bool(ui_cfg.get("pre_step_readiness", True))
        self._post_step_verify: bool = bool(ui_cfg.get("post_step_verify", True))
        try:
            _pmr = int(ui_cfg.get("post_step_max_retries", 5))
        except (TypeError, ValueError):
            _pmr = 5
        self._post_step_max_retries: int = max(1, min(_pmr, 5))

        # execution_mode 必须从 config_override 显式传入（调度层概念）
        # 不能通过 headless 推断（headless 是浏览器参数）
        self.execution_mode: str = (config_override.get("execution_mode") if config_override else None) or "server"

        # 登录配置
        login_cfg = ui_auto_cfg.get("login", {}) or {}
        self.login_username: str = resolve_env_or_value(
            ui_auto_cfg.get("login_username") or login_cfg.get("username")
        ) or ""
        self.login_password: str = resolve_env_or_value(
            ui_auto_cfg.get("login_password") or login_cfg.get("password")
        ) or ""
        self.feature_mapping = load_feature_mapping(ui_auto_cfg.get("feature_mapping_file"))
        self.enable_navigation: bool = ui_auto_cfg.get("enable_navigation", True)
        self._watermark = load_watermark_config(ui_auto_cfg)

        # 读取输出路径配置
        output_cfg: Dict[str, Any] = ui_cfg.get("output", {}) or {}
        base_output_dir = output_cfg.get("base_dir", "output/ui_test")
        code_output_dir = output_cfg.get("code_dir", "output/ui_test/code")

        # 初始化文件管理器
        self.file_manager = FileManager(
            base_output_dir=base_output_dir,
            code_output_dir=code_output_dir,
            save_debug_files=save_debug_files,
            task_id=task_id,
            repo_root=_REPO_ROOT,
            watermark=self._watermark,
        )

        # 初始化 Playwright
        self.playwright: Optional[Playwright] = None
        self.browser: Optional[Browser] = None
        self.context = None
        self.page: Optional[Page] = None

        # 执行状态
        self.batch_timestamp: Optional[str] = None
        self.all_case_results: List[Dict[str, Any]] = []
        self.generated_code_items: List[Dict[str, Any]] = []
        self._case_actions_registry: Dict[str, Dict[str, Any]] = {}
        self._batch_operation_log: List[Dict[str, Any]] = []
        # 同一浏览器会话内已成功进入过应用（非登录路由）后，后续用例不再 goto 登录页，避免错填与菜单漂移
        self._login_session_established: bool = False

        # 元素定位缓存（跨用例共享，批次开始时加载历史缓存，批次结束时持久化）
        self._selector_cache: Optional[Any] = None

        # 元素定位长期记忆库（跨批次持续生效，无 TTL）
        self._selector_memory: Optional[Any] = None

        # 意图规则映射引擎（确定性规则跳过 LLM）
        self._rule_engine: Optional[Any] = None

        # 页面结构学习器（同页面/相似页面复用规则）
        self._structure_learner: Optional[Any] = None

        # 可观测性收集器（LLM 追踪、DOM 快照、失败归因）
        self._observability: Optional[Any] = None

        # 资源文件配置
        from pathlib import Path
        self.upload_files: Dict[str, Path] = {}
        if upload_files:
            # 将字符串路径转换为 Path 对象
            for file_name, file_path in upload_files.items():
                if isinstance(file_path, str):
                    self.upload_files[file_name] = Path(file_path)
                elif isinstance(file_path, Path):
                    self.upload_files[file_name] = file_path
                else:
                    logger.warning(f"跳过无效的 upload_files 条目: {file_name} = {file_path} (类型: {type(file_path).__name__})")
        
        self.local_file_config: Dict[str, str] = local_file_config or {}

    def _start_tracing(self) -> None:
        """启用 Playwright Tracing（截图 + 快照 + 源码）"""
        if self.context:
            try:
                self.context.tracing.start(screenshots=True, snapshots=True, sources=True)
                logger.info("Playwright tracing 已启动")
            except Exception as e:
                logger.warning("Playwright tracing 启动失败: %s", e)

    def _stop_tracing(self, trace_path: Path) -> None:
        """停止 Playwright Tracing 并保存到 trace_path"""
        if self.context:
            try:
                trace_path.parent.mkdir(parents=True, exist_ok=True)
                self.context.tracing.stop(path=str(trace_path))
                logger.info("Playwright tracing 已保存: %s", trace_path)
            except Exception as e:
                logger.warning("Playwright tracing 停止失败: %s", e)

    def _init_browser(self) -> None:
        """初始化浏览器（延迟初始化）"""
        if self.playwright is None:
            self.playwright = sync_playwright().start()
            browser_launcher = getattr(self.playwright, self.browser_type, self.playwright.chromium)
            self.browser = browser_launcher.launch(headless=self.headless, args=self.launch_args)
            self.context = self.browser.new_context(
                base_url=self.base_url or None,
                viewport={"width": self.viewport_width, "height": self.viewport_height},
                device_scale_factor=self.device_scale_factor,
            )
            # 设置全局默认超时为3秒（3000ms），便于快速演示
            self.context.set_default_timeout(3000)
            self.page = self.context.new_page()
            # 同时设置page级别的默认超时
            self.page.set_default_timeout(3000)

    def _sync_login_session_from_url(self) -> None:
        """根据当前页 URL 更新「是否已离开登录路由」，与 authenticator 判定一致（避免 query 子串误判）。"""
        self._login_session_established = not url_suggests_login_route(self.page.url or "")

    def _record_batch_operations(
        self,
        owner_case_id: str,
        phase: str,
        results: List[Dict[str, Any]],
    ) -> None:
        """将本段动作执行结果写入批次级操作流水（并打 INFO 日志）。"""
        for r in results:
            act = r.get("action") or {}
            self._batch_operation_log.append(
                {
                    "owner_case_id": owner_case_id,
                    "phase": phase,
                    "step_label": r.get("step"),
                    "action_type": act.get("type"),
                    "intent": act.get("intent"),
                    "success": r.get("success"),
                    "message": (r.get("message") or "")[:500],
                    "timestamp": r.get("timestamp"),
                }
            )
        logger.info(
            "[批次操作记录] 当前用例=%s 阶段=%s 本段动作数=%d",
            owner_case_id,
            phase,
            len(results),
        )

    def _strip_leading_feature_menu_clicks(
        self,
        actions: List[Dict[str, Any]],
        feature_titles: List[str],
    ) -> List[Dict[str, Any]]:
        """
        去掉动作开头与 feature_titles 重复的菜单点击，避免“已导航后再次点菜单”导致误跳转。
        仅处理前缀连续 click，不影响后续业务动作。
        """
        if not actions or not feature_titles:
            return actions

        menu_hint_keywords = ("菜单", "侧栏", "顶栏", "模块", "导航")
        cleaned: List[Dict[str, Any]] = []
        skip_count = 0
        feature_idx = 0

        for idx, act in enumerate(actions):
            # 只处理动作前缀；一旦遇到非可跳过动作，后续全部保留
            if idx != skip_count:
                cleaned.extend(actions[idx:])
                break

            act_type = (act.get("type") or "").lower()
            if act_type != "click" or feature_idx >= len(feature_titles):
                cleaned.extend(actions[idx:])
                break

            intent = str(act.get("intent") or "")
            value = str(act.get("value") or "")
            text = f"{intent} {value}"
            target_feature = str(feature_titles[feature_idx] or "").strip()

            is_feature_click = target_feature and target_feature in text
            looks_like_menu = any(k in text for k in menu_hint_keywords)
            if is_feature_click and looks_like_menu:
                skip_count += 1
                feature_idx += 1
                logger.info(
                    "跳过前缀重复菜单动作: idx=%d | feature=%s | intent=%s",
                    idx + 1,
                    target_feature,
                    intent[:100],
                )
                continue

            cleaned.extend(actions[idx:])
            break
        else:
            # 所有动作都被判定为可跳过时，保留第一个动作作为锚点，
            # 避免完全空列表导致后续逻辑误判（但不恢复所有原始动作，否则剥离逻辑失效）
            if actions:
                cleaned = [actions[0]]
            else:
                cleaned = actions

        return cleaned


    def _process_single_case(
        self,
        case_data: Dict[str, Any],
        file_path: str,
        *,
        batch_ordered_case_ids: List[str],
    ) -> Dict[str, Any]:
        """
        处理单个用例的完整流程

        Args:
            case_data: 用例数据（包含 case_id, steps, expectations, feature_titles 等）
            file_path: 测试用例文件路径
            batch_ordered_case_ids: 本文件内用例 ID 顺序（与解析/重排后一致），用于解析前置链

        Returns:
            用例执行结果
        """
        case_id = case_data.get("case_id") or "unknown_case"
        feature_titles = case_data.get("feature_titles", [])
        steps = case_data.get("steps", [])
        expectations = case_data.get("expectations", [])
        priority = case_data.get("priority")
        preconditions = case_data.get("preconditions", [])
        feature_titles_fallback = case_data.get("_feature_titles_fallback", False)

        logger.info("开始处理用例: %s | feature_titles=%s", case_id, feature_titles)

        if not steps:
            logger.warning("用例 %s 无步骤，跳过", case_id)
            return {
                "case_id": case_id,
                "success": False,
                "message": "用例无步骤，无法执行",
            }

        # 创建用例目录
        case_dir = self.file_manager.create_case_dir(feature_titles, case_id)
        logger.info("用例目录已创建: %s", case_dir)

        maybe_apply_auto_upload_resources(
            case_data,
            library_dir=self._test_files_library_path,
            default_file_name=self._default_upload_file_name,
            ref_key=self._upload_ref_key,
        )

        # 1. 保存解析后的用例 JSON（始终保存，即使后续失败）
        try:
            self.file_manager.save_parsed_case(case_dir, case_data)
        except Exception as e:
            logger.warning("保存解析用例失败: %s", e)

        try:
            # 2. 构建 Prompt
            # 从 case_data 中获取 resources（如果存在），用于在 prompt 中告知 LLM 可用的资源
            resources = case_data.get("resources", {})
            if resources:
                logger.info("用例 %s 上传资源: %s", case_id, resources)
            else:
                logger.debug("用例 %s 无 resources（无上传语义或未配置）", case_id)

            leading_prec_step_count = 0
            plan_steps = list(steps)
            if preconditions:
                op_from_pre = expand_preconditions_to_operational_steps(
                    list(preconditions),
                    self.llm_client,
                )
                if op_from_pre:
                    leading_prec_step_count = len(op_from_pre)
                    plan_steps = op_from_pre + plan_steps

            user_prompt = build_ui_action_prompt(
                case_id=case_id,
                steps=plan_steps,
                expectations=expectations,
                feature_titles=feature_titles,
                priority=priority,
                preconditions=preconditions,
                resources=resources,
                leading_precondition_step_count=leading_prec_step_count,
                enable_api_call=self._enable_api_call,
                api_catalog=self._api_catalog if self._enable_api_call else None,
            )

            # 3. 保存 Prompt（始终保存）
            try:
                self.file_manager.save_prompt(case_dir, user_prompt)
            except Exception as e:
                logger.warning("保存 Prompt 失败: %s", e)

            # 4. 调用 LLM 生成动作
            # 说明：自动登录在后续执行阶段（步骤 8），这里仅进行动作规划。
            logger.info("开始调用 LLM 生成动作（当前尚未进入自动登录阶段）")
            from src.ui.actions.action_types import get_allowed_actions

            actions, prompt_used, raw_response = self.llm_client.generate_actions(
                user_prompt=user_prompt,
                system_prompt=get_system_prompt(
                    self._enable_flow_canvas,
                    self._enable_api_call,
                ),
                allowed_actions=get_allowed_actions(enable_api_call=self._enable_api_call),
            )
            actions = normalize_success_expectation_assertions(actions)
            logger.info(
                "LLM 动作生成完成，下一步：自动登录与页面导航（DOM 执行）",
            )

            # 5. 保存模型原始输出（始终保存）
            try:
                self.file_manager.save_raw_output(case_dir, raw_response)
            except Exception as e:
                logger.warning("保存模型输出失败: %s", e)

            # 6. 元素决策解析器
            from src.ui.runtime.element_resolver import ElementDecisionResolver
            element_resolver = ElementDecisionResolver(
                self.llm_client,
            )

            # 7. 生成 Playwright 代码
            runner = PlaywrightRunner(
                page=self.page,
                file_manager=self.file_manager,
                case_dir=case_dir,
                base_url=self.base_url,
                element_resolver=element_resolver,
                execution_mode=self.execution_mode,
                resources=resources,
                upload_files=self.upload_files,
                local_file_config=self.local_file_config,
                asset_library_dirs=self._asset_library_dirs or None,
                selector_cache=self._selector_cache,
                selector_memory=self._selector_memory,
                rule_engine=self._rule_engine,
                structure_learner=self._structure_learner,
                observability=self._observability,
                enable_flow_canvas=self._enable_flow_canvas,
                flow_canvas_config=self._flow_canvas_config,
                enable_api_call=self._enable_api_call,
                api_base_url=self._api_base_url,
                api_catalog=self._api_catalog,
            )
            playwright_code_path = None
            playwright_code = runner.generate_playwright_code(actions, feature_titles, case_id)
            try:
                playwright_code_path = self.file_manager.save_playwright_code(
                    case_dir,
                    playwright_code,
                    feature_titles=feature_titles,
                    case_id=case_id,
                )
                if playwright_code_path:
                    self.generated_code_items.append(
                        {
                            "file_path": playwright_code_path,
                            "feature_titles": feature_titles,
                            "case_id": case_id,
                        }
                    )
            except Exception as e:
                logger.warning("保存 Playwright 代码失败: %s", e)

            # 8. 启用 Playwright Tracing（登录/导航之前）
            self._start_tracing()

            # 登录并导航
            # 在登录前清理多余页面，确保从主标签页开始
            try:
                if self.page and self.page.context:
                    context_pages = list(self.page.context.pages)
                    for p in context_pages:
                        if p is not self.page and not p.is_closed():
                            p.close()
            except Exception as e:
                logger.warning("登录前清理多余页面失败: %s", e)

            # 每个用例都在主标签页上登录并导航
            all_pages = self.page.context.pages
            if not all_pages:
                logger.error("浏览器无可用标签页，跳过用例 | case=%s", case_id)
                return {
                    "case_id": case_id,
                    "success": False,
                    "total_steps": 0,
                    "passed": 0,
                    "failed": 1,
                    "summary": "浏览器无可用标签页",
                }
            main_page = all_pages[0]
            if main_page is not self.page:
                self.page = main_page
                runner.page = main_page
                runner.dispatcher.page = main_page
            logger.info("开始执行自动登录（本用例首次：切换主标签后）")
            ui_login(self.page, self.settings_ui_automation)
            self._sync_login_session_from_url()
            logger.info("自动登录流程执行完成，开始特性导航")

            from src.ui.runtime.semantic_dom import extract_selector_pool

            _dom_exec_kw: Dict[str, Any] = {}
            _aux_llm = self.llm_client if (
                self._pre_step_readiness or self._post_step_verify
            ) else None
            if self._pre_step_readiness:
                _dom_exec_kw["pre_step_readiness"] = True
                _dom_exec_kw["readiness_llm"] = _aux_llm
            else:
                _dom_exec_kw["pre_step_readiness"] = False
            if self._post_step_verify:
                _dom_exec_kw["post_step_verify"] = True
                _dom_exec_kw["post_step_max_retries"] = self._post_step_max_retries
                _dom_exec_kw["post_step_llm"] = _aux_llm
            else:
                _dom_exec_kw["post_step_verify"] = False
            _dom_exec_kw["intent_split_llm"] = self.llm_client

            prereq_chain = collect_prerequisite_chain(
                case_id,
                case_data.get("case_dependencies") or [],
                batch_ordered_case_ids,
                self._case_actions_registry,
            )
            prereq_results_all: List[Dict[str, Any]] = []
            if prereq_chain:
                logger.info("用例 %s 将按依赖重放前置用例动作（链）: %s", case_id, prereq_chain)

            exec_wall_start = time.perf_counter() if prereq_chain else None
            _main_resources = resources

            for prereq_id in prereq_chain:
                entry = self._case_actions_registry.get(prereq_id)
                if not entry:
                    logger.warning(
                        "前置用例 %s 尚无已成功执行的动作缓存，跳过重放（请保证该用例在本批次中已成功跑通）",
                        prereq_id,
                    )
                    continue
                pre_actions = entry.get("actions") or []
                if not pre_actions:
                    continue
                pre_ft = entry.get("feature_titles") or feature_titles
                pre_res = entry.get("resources") or {}

                logger.info(
                    "执行前置用例重放 | 当前用例=%s | 前置用例ID=%s | 待执行动作数=%d",
                    case_id,
                    prereq_id,
                    len(pre_actions),
                )
                for _ai, _act in enumerate(pre_actions, start=1):
                    _intent = str(_act.get("intent") or "").strip()
                    if len(_intent) > 240:
                        _intent = _intent[:240] + "..."
                    logger.info(
                        "  [前置 %s] 操作 %d/%d | type=%s | intent=%s",
                        prereq_id,
                        _ai,
                        len(pre_actions),
                        _act.get("type"),
                        _intent or "(无 intent)",
                    )

                main_page = self.page.context.pages[0]
                if main_page is not self.page:
                    self.page = main_page
                    runner.page = main_page
                    runner.dispatcher.page = main_page

                # 登录后扫描菜单并缓存（无论是否需要导航）
                if self.enable_navigation:
                    ensure_menu_cache(self.page, self.feature_mapping)

                if self.enable_navigation and not feature_titles_fallback and pre_ft:
                    page_after_nav = navigate_to_feature(
                        self.page,
                        pre_ft,
                        mapping=self.feature_mapping,
                        action_dispatcher=runner.dispatcher,
                    )
                    if page_after_nav is not self.page:
                        self.page = page_after_nav
                        runner.page = page_after_nav
                        runner.dispatcher.page = page_after_nav

                prev_res = runner.dispatcher.resources
                runner.dispatcher.resources = copy.deepcopy(pre_res)
                try:
                    runner.dispatcher.prepared_selectors = extract_selector_pool(self.page)
                    sub = runner.execute_actions(
                        copy.deepcopy(pre_actions),
                        f"{case_id}__prereq__{prereq_id}",
                        persist_process_log=False,
                        emit_playwright_report=False,
                        cleanup_uploads_after=False,
                        **_dom_exec_kw,
                    )
                finally:
                    runner.dispatcher.resources = prev_res

                for item in sub:
                    row = dict(item)
                    row["step"] = f"[前置:{prereq_id}] {row.get('step', '')}"
                    prereq_results_all.append(row)
                self._record_batch_operations(case_id, f"prereq:{prereq_id}", sub)

            main_page = self.page.context.pages[0]
            if main_page is not self.page:
                self.page = main_page
                runner.page = main_page
                runner.dispatcher.page = main_page

            # 登录后扫描菜单并缓存（无论是否需要导航）
            if self.enable_navigation:
                ensure_menu_cache(self.page, self.feature_mapping)

            if self.enable_navigation and not feature_titles_fallback and feature_titles:
                page_after_nav = navigate_to_feature(
                    self.page,
                    feature_titles,
                    mapping=self.feature_mapping,
                    action_dispatcher=runner.dispatcher,
                )
                if page_after_nav is not self.page:
                    self.page = page_after_nav
                    runner.page = page_after_nav
                    runner.dispatcher.page = page_after_nav
            else:
                if not self.enable_navigation:
                    logger.info("导航开关已关闭(enable_navigation=false)，跳过导航")
                elif feature_titles_fallback:
                    logger.info("用例无层级标题(feature_titles 为文件名回补)，跳过导航")
                else:
                    logger.info("用例无 feature_titles，跳过导航")

            # 补充登录检查
            if url_suggests_login_route(self.page.url or ""):
                logger.info(
                    "主标签仍处于登录路由，补充执行自动登录 | url=%s",
                    (self.page.url or "")[:220],
                )
                ui_login(self.page, self.settings_ui_automation, force=True)
            else:
                logger.info(
                    "主标签已非登录路由，跳过本用例内第二次自动登录 | url=%s",
                    (self.page.url or "")[:220],
                )
            self._sync_login_session_from_url()
            logger.info("自动登录流程执行完成，开始特性导航")

            runner.dispatcher.resources = copy.deepcopy(_main_resources)
            runner.dispatcher.prepared_selectors = extract_selector_pool(self.page)


            # 9. 执行动作（导航完成后，剔除动作开头重复菜单点击）
            actions_to_execute = self._strip_leading_feature_menu_clicks(actions, feature_titles)
            use_merged_report = bool(prereq_results_all)
            if use_merged_report:
                _t0 = exec_wall_start if exec_wall_start is not None else time.perf_counter()
                main_results = runner.execute_actions(
                    actions_to_execute,
                    case_id,
                    persist_process_log=False,
                    emit_playwright_report=False,
                    **_dom_exec_kw,
                )
                self._record_batch_operations(case_id, "main", main_results)
                execution_results = prereq_results_all + main_results
                total_sec = time.perf_counter() - _t0
                merged_log = {
                    "case_id": case_id,
                    "has_prerequisite_replay": True,
                    "prerequisite_case_ids": list(prereq_chain),
                    "execution_time_seconds": total_sec,
                    "total_actions": len(execution_results),
                    "results": execution_results,
                }
                # 可观测性归因分析 + 附加摘要
                if self._observability:
                    try:
                        self._observability.finalize_case(execution_results, merged_log)
                        merged_log["hit_rate_summary"] = self._observability.get_hit_rate_summary()
                    except Exception as e:
                        logger.warning("observability finalize_case 异常: %s", e)
                self.file_manager.save_process_log(case_dir, merged_log)
                try:
                    batch_ts = (
                        self.file_manager.batch_timestamp
                        if hasattr(self.file_manager, "batch_timestamp")
                        else None
                    )
                    tid = self.file_manager.task_id if hasattr(self.file_manager, "task_id") else None
                    reporter = PlaywrightReporter(
                        case_dir,
                        batch_timestamp=batch_ts,
                        task_id=tid,
                        case_id=case_id,
                        save_debug_files=self.file_manager.save_debug_files,
                    )
                    reporter.generate_html_report(case_id, execution_results, total_sec)
                    logger.info("Playwright HTML 报告已生成（含前置用例动作重放）")
                except Exception as e:
                    logger.warning("生成 Playwright HTML 报告失败: %s", e)
            else:
                main_results = runner.execute_actions(
                    actions_to_execute,
                    case_id,
                    **_dom_exec_kw,
                )
                self._record_batch_operations(case_id, "main", main_results)
                execution_results = main_results


            # 9.5 停止 Playwright Tracing 并保存
            trace_zip_path = case_dir / "trace.zip"
            self._stop_tracing(trace_zip_path)

            # 10. 生成报告
            passed = sum(1 for r in execution_results if r.get("success"))
            failed = len(execution_results) - passed

            # 从 process_log 中获取执行时间
            import json
            process_log_path = case_dir / "process_log.json"
            execution_time = 0
            if process_log_path.exists():
                try:
                    with process_log_path.open("r", encoding="utf-8") as f:
                        log_data = json.load(f)
                        execution_time = log_data.get("execution_time_seconds", 0)
                except Exception:
                    pass

            # 构建截图时间线数据
            screenshot_timeline = []
            for _idx, _step in enumerate(execution_results):
                screenshot_timeline.append({
                    "step_idx": _idx + 1,
                    "success": bool(_step.get("success")),
                    "screenshot": _step.get("screenshot", ""),
                    "message": (_step.get("message") or "")[:200],
                    "action_type": (_step.get("action") or {}).get("type", ""),
                    "intent": (_step.get("action") or {}).get("intent", ""),
                })

            report_data = {
                "case_id": case_id,
                "feature_titles": feature_titles,
                "total_steps": len(execution_results),
                "passed": passed,
                "failed": failed,
                "summary": "通过" if failed == 0 else "失败",
                "execution_time": f"{int(execution_time)}秒" if execution_time > 0 else "0秒",
                "generated_time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "details": execution_results,
                "trace_zip_path": str(trace_zip_path) if trace_zip_path.exists() else "",
                "screenshot_timeline": screenshot_timeline,
            }

            # 附加可观测性数据到 report_data
            if self._observability:
                try:
                    report_data["hit_rate_summary"] = self._observability.get_hit_rate_summary()
                    report_data["llm_call_summary"] = self._observability._get_llm_summary()
                    report_data["llm_call_details"] = self._observability._step_traces
                    report_data["dom_snapshot_summary"] = self._observability._get_dom_summary()
                    merged_log = {}
                    process_log_path2 = case_dir / "process_log.json"
                    if process_log_path2.exists():
                        try:
                            with process_log_path2.open("r", encoding="utf-8") as _f:
                                merged_log = json.load(_f)
                        except Exception:
                            pass
                    report_data["failure_analysis"] = merged_log.get("failure_analysis", {})
                except Exception as e:
                    logger.warning("附加可观测性数据异常: %s", e)

            # 保存报告（JSON 和 HTML）
            self.file_manager.save_report(case_dir, report_data, format="json")
            self.file_manager.save_report(case_dir, report_data, format="html")

            logger.info("用例 %s 处理完成 | passed=%d, failed=%d", case_id, passed, failed)

            if failed == 0:
                self._case_actions_registry[case_id] = {
                    "actions": copy.deepcopy(actions),
                    "feature_titles": list(feature_titles),
                    "resources": copy.deepcopy(resources),
                    "case_dependencies": list(case_data.get("case_dependencies") or []),
                }

            # 构建返回结果，包含详细的报告信息
            result = {
                "case_id": case_id,
                "success": failed == 0,
                "passed": passed,
                "failed": failed,
                "total_steps": len(execution_results),
                "execution_time_seconds": execution_time,
                "execution_time": f"{int(execution_time)}秒" if execution_time > 0 else "0秒",
                "step_success_rate": f"{(passed / len(execution_results) * 100):.1f}%" if execution_results else "0.0%",
                "details": execution_results,
            }
            
            # 获取报告详细信息（包含 task_id、case_id 和 URL）
            try:
                report_info = self.file_manager.get_report_info(case_dir, case_id)
                result["report"] = report_info
            except Exception as e:
                logger.warning(f"获取报告信息失败: {e}")
                # 降级处理：使用旧的 report_path 格式
            result["report_path"] = str(case_dir / "report")
            
            return result

        except Exception as e:
            logger.error("处理用例 %s 时发生异常: %s", case_id, e, exc_info=True)
            
            # 保存错误信息到日志
            error_log = {
                "case_id": case_id,
                "error": str(e),
                "error_type": type(e).__name__,
                "timestamp": datetime.now().isoformat(),
            }
            self.file_manager.save_process_log(case_dir, error_log)

            # 即使在动作生成阶段失败，也生成一份 case 级失败报告，便于汇总报告展示
            fallback_detail = {
                "step": "动作生成阶段",
                "action": {"type": "llm_generate_actions"},
                "success": False,
                "status": "failed",
                "message": f"LLM/解析失败: {str(e)}",
                "timestamp": datetime.now().isoformat(),
            }
            fallback_report_data = {
                "case_id": case_id,
                "feature_titles": feature_titles if 'feature_titles' in dir() else [],
                "total_steps": 1,
                "passed": 0,
                "failed": 1,
                "summary": "失败",
                "execution_time": "0秒",
                "generated_time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "details": [fallback_detail],
            }
            try:
                self.file_manager.save_report(case_dir, fallback_report_data, format="json")
                self.file_manager.save_report(case_dir, fallback_report_data, format="html")
            except Exception as report_err:
                logger.warning("保存失败用例报告异常: %s", report_err)

            result = {
                "case_id": case_id,
                "success": False,
                "passed": 0,
                "failed": 1,
                "total_steps": 1,
                "execution_time_seconds": 0,
                "execution_time": "0秒",
                "step_success_rate": "0.0%",
                "details": [fallback_detail],
                "error": str(e),
            }
            try:
                report_info = self.file_manager.get_report_info(case_dir, case_id)
                result["report"] = report_info
            except Exception as report_info_err:
                logger.warning("获取失败用例报告信息失败: %s", report_info_err)
                result["report_path"] = str(case_dir / "report")
            return result

    def _save_batch_aggregate_report(self, batch_summary: Dict[str, Any]) -> Dict[str, str]:
        """保存文件级总报告（JSON + HTML），用于多 case 展示。"""
        if not self.file_manager.batch_dir:
            raise ValueError("批次目录未创建，无法生成总报告")

        report_json_path = self.file_manager.batch_dir / "report_overview.json"
        report_html_path = self.file_manager.batch_dir / "report_overview.html"

        report_data = {
            "type": "batch_overview",
            "source_file": batch_summary.get("source_file"),
            "batch_timestamp": batch_summary.get("batch_timestamp"),
            "total_cases": batch_summary.get("total_cases"),
            "passed_cases": batch_summary.get("passed_cases"),
            "failed_cases": batch_summary.get("failed_cases"),
            "success_rate": batch_summary.get("success_rate"),
            "execution_time": batch_summary.get("execution_time"),
            "cases": batch_summary.get("cases", []),
            "generated_time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        }
        apply_watermark_to_report(report_data, self._watermark)

        report_json_path.write_text(json.dumps(report_data, ensure_ascii=False, indent=2), encoding="utf-8")

        total_steps = sum(int(c.get("total_steps", 0) or 0) for c in report_data["cases"])
        total_passed_steps = sum(int(c.get("passed", 0) or 0) for c in report_data["cases"])
        total_failed_steps = sum(int(c.get("failed", 0) or 0) for c in report_data["cases"])
        step_success_rate = f"{(total_passed_steps / total_steps * 100):.1f}%" if total_steps else "0.0%"

        case_sections = []
        for idx, case in enumerate(report_data["cases"], start=1):
            case_id = escape(str(case.get("case_id", "")))
            passed = int(case.get("passed", 0) or 0)
            failed = int(case.get("failed", 0) or 0)
            case_total_steps = int(case.get("total_steps", 0) or 0)
            case_execution_time = escape(str(case.get("execution_time", "0秒")))
            case_step_rate = escape(str(case.get("step_success_rate", "0.0%")))
            status = "通过" if case.get("success") else "失败"
            status_color = "#16a34a" if case.get("success") else "#dc2626"
            report_info = case.get("report") or {}

            step_items = []
            details = case.get("details", []) or []
            for step_idx, step in enumerate(details, start=1):
                step_ok = bool(step.get("success"))
                step_status = "成功" if step_ok else "失败"
                step_title = escape(str(step.get("step", f"步骤{step_idx}")))
                step_msg = escape(str(step.get("message", "")))
                step_items.append(
                    f"<li class='bg-white rounded-xl shadow transition hover:shadow-lg'>"
                    f"  <div class='p-4 border-l-4 {'border-green-500 bg-green-50' if step_ok else 'border-red-500 bg-red-50'}'>"
                    f"    <div class='flex flex-col md:flex-row md:items-center justify-between'>"
                    f"      <h4 class='font-medium text-gray-900'>{step_title}</h4>"
                    f"      <span class='mt-2 md:mt-0 px-3 py-1 rounded-full text-xs font-medium {'bg-green-100 text-green-700' if step_ok else 'bg-red-100 text-red-700'}'>{step_status}</span>"
                    f"    </div>"
                    f"    <div class='mt-2 bg-gray-50 rounded-lg p-3 text-sm text-gray-700'>{step_msg}</div>"
                    f"  </div>"
                    f"</li>"
                )

            case_sections.append(
                f"""
<details class="bg-white rounded-xl shadow overflow-hidden group">
  <summary class="cursor-pointer p-5 flex flex-col md:flex-row md:items-center justify-between">
    <div class="font-semibold text-gray-900">{idx}. {case_id}</div>
    <span class="mt-2 md:mt-0 px-3 py-1 rounded-full text-xs font-medium {'bg-green-100 text-green-700' if case.get("success") else 'bg-red-100 text-red-700'}">{status}</span>
  </summary>
  <div class="px-5 pb-5 border-t border-gray-100">
    <div class="grid grid-cols-2 md:grid-cols-5 gap-3 mt-4">
      <div class="bg-gray-50 rounded-lg p-3"><p class="text-xs text-gray-500">执行时长</p><p class="text-base font-semibold">{case_execution_time}</p></div>
      <div class="bg-gray-50 rounded-lg p-3"><p class="text-xs text-gray-500">步骤总数</p><p class="text-base font-semibold">{case_total_steps}</p></div>
      <div class="bg-gray-50 rounded-lg p-3"><p class="text-xs text-gray-500">成功步骤</p><p class="text-base font-semibold text-green-600">{passed}</p></div>
      <div class="bg-gray-50 rounded-lg p-3"><p class="text-xs text-gray-500">失败步骤</p><p class="text-base font-semibold text-red-600">{failed}</p></div>
      <div class="bg-gray-50 rounded-lg p-3"><p class="text-xs text-gray-500">步骤成功率</p><p class="text-base font-semibold">{case_step_rate}</p></div>
    </div>
    <ul class="list-none p-0 mt-4 space-y-3">
      {''.join(step_items) if step_items else '<li class="text-sm text-gray-500">无步骤明细</li>'}
    </ul>
  </div>
</details>
"""
            )

        wm_extras = watermark_html_extras(self._watermark)
        wm_footer = watermark_html_footer(self._watermark)

        html = f"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>文件级总报告</title>
  <script src="https://cdn.tailwindcss.com"></script>
  <link href="https://cdn.jsdelivr.net/npm/font-awesome@4.7.0/css/font-awesome.min.css" rel="stylesheet">
</head>
<body class="bg-gray-100 text-gray-800">
  {wm_extras}
  <div class="max-w-6xl mx-auto px-4 py-8">
    <header class="mb-8">
      <div class="flex flex-col md:flex-row md:items-center justify-between mb-4">
        <div>
          <h1 class="text-3xl font-bold">文件级汇总报告</h1>
          <p class="text-gray-500">来源文件: {escape(str(report_data.get("source_file", "")))}</p>
        </div>
        <span class="px-4 py-1 rounded-full text-sm font-medium {'bg-green-100 text-green-700' if report_data.get('failed_cases', 0) == 0 else 'bg-red-100 text-red-700'}">
          <i class="fa {'fa-check-circle' if report_data.get('failed_cases', 0) == 0 else 'fa-times-circle'} mr-1"></i>{'通过' if report_data.get('failed_cases', 0) == 0 else '失败'}
        </span>
      </div>
      <div class="grid grid-cols-2 md:grid-cols-4 gap-4">
        <div class="bg-white rounded-lg p-4 text-center shadow">
          <p class="text-gray-500 text-sm">用例总数</p>
          <p class="text-2xl font-bold">{report_data.get("total_cases", 0)}</p>
        </div>
        <div class="bg-white rounded-lg p-4 text-center shadow">
          <p class="text-gray-500 text-sm">通过用例</p>
          <p class="text-2xl font-bold text-green-600">{report_data.get("passed_cases", 0)}</p>
        </div>
        <div class="bg-white rounded-lg p-4 text-center shadow">
          <p class="text-gray-500 text-sm">失败用例</p>
          <p class="text-2xl font-bold text-red-600">{report_data.get("failed_cases", 0)}</p>
        </div>
        <div class="bg-white rounded-lg p-4 text-center shadow">
          <p class="text-gray-500 text-sm">用例成功率</p>
          <p class="text-2xl font-bold text-blue-600">{escape(str(report_data.get("success_rate", "0%")))}</p>
        </div>
      </div>
      <div class="grid grid-cols-2 md:grid-cols-4 gap-4 mt-4">
        <div class="bg-white rounded-lg p-4 text-center shadow">
          <p class="text-gray-500 text-sm">步骤总数</p>
          <p class="text-2xl font-bold">{total_steps}</p>
        </div>
        <div class="bg-white rounded-lg p-4 text-center shadow">
          <p class="text-gray-500 text-sm">成功步骤</p>
          <p class="text-2xl font-bold text-green-600">{total_passed_steps}</p>
        </div>
        <div class="bg-white rounded-lg p-4 text-center shadow">
          <p class="text-gray-500 text-sm">失败步骤</p>
          <p class="text-2xl font-bold text-red-600">{total_failed_steps}</p>
        </div>
        <div class="bg-white rounded-lg p-4 text-center shadow">
          <p class="text-gray-500 text-sm">步骤成功率</p>
          <p class="text-2xl font-bold text-blue-600">{step_success_rate}</p>
        </div>
      </div>
      <div class="mt-4 text-sm text-gray-600">
        <p>批次: {escape(str(report_data.get("batch_timestamp", "")))}</p>
        <p>执行时长: {escape(str(report_data.get("execution_time", "0秒")))}</p>
        <p>生成时间: {escape(str(report_data.get("generated_time", "")))}</p>
      </div>
    </header>
    <section class="space-y-4">
    {''.join(case_sections)}
    </section>
    {wm_footer}
  </div>
</body>
</html>
"""
        report_html_path.write_text(html, encoding="utf-8")
        return {"json_path": str(report_json_path), "html_path": str(report_html_path)}

    def run_test(self, file_path: str) -> Dict[str, Any]:
        """
        运行整个测试流程（处理文件中的所有用例）
        
        Args:
            file_path: 测试用例文件路径（.md）
        
        Returns:
            批次执行结果
        """
        if not file_path:
            raise ValueError("文件路径不能为空")

        logger.info("开始执行 UI 测试批次 | file=%s", file_path)

        # 创建批次目录
        self.batch_timestamp = self.file_manager.create_batch()
        logger.info("批次目录已创建: %s", self.file_manager.batch_dir)

        # 初始化元素定位缓存并加载历史缓存
        from src.ui.runtime.selector_cache import SelectorCache
        self._selector_cache = SelectorCache()
        base_output_path = Path(self.file_manager.base_output_dir) if hasattr(self.file_manager, 'base_output_dir') and self.file_manager.base_output_dir else None
        if base_output_path:
            self._selector_cache.load_from_file(base_output_path)
            logger.info("selector_cache 已初始化并加载历史缓存 | size=%d", self._selector_cache.size)

        from src.ui.runtime.selector_memory import SelectorMemory
        self._selector_memory = SelectorMemory()
        if base_output_path:
            self._selector_memory.load_from_file(base_output_path)
            logger.info("selector_memory 已初始化并加载历史记忆 | size=%d", self._selector_memory.size)

        from src.ui.runtime.intent_rule_engine import IntentRuleEngine
        self._rule_engine = IntentRuleEngine()
        logger.info("intent_rule_engine 已初始化 | rules=%d", self._rule_engine.rule_count)

        from src.ui.runtime.page_structure_learner import PageStructureLearner
        self._structure_learner = PageStructureLearner()
        if base_output_path:
            self._structure_learner.load_from_file(base_output_path)
            logger.info("structure_learner 已初始化并加载历史记录 | pages=%d | rules=%d", self._structure_learner.size, self._structure_learner.total_rules)

        # 初始化可观测性收集器
        from src.ui.runtime.observability import ObservabilityCollector
        _run_settings = load_settings()
        obs_cfg = _run_settings.get("observability", {})
        self._observability = ObservabilityCollector(
            case_dir=self.file_manager.batch_dir or self.file_manager.base_output_dir,
            file_manager=self.file_manager,
            trace_llm_calls=obs_cfg.get("trace_llm_calls", True),
            trace_dom_snapshots=obs_cfg.get("trace_dom_snapshots", True),
            failure_analysis=obs_cfg.get("failure_analysis", True),
            repair_suggestions=obs_cfg.get("repair_suggestions", True),
            selector_cache=self._selector_cache,
            selector_memory=self._selector_memory,
            rule_engine=self._rule_engine,
            structure_learner=self._structure_learner,
        )
        logger.info("observability 已初始化 | llm_trace=%s dom_trace=%s failure_analysis=%s",
                     self._observability._trace_llm_calls,
                     self._observability._trace_dom_snapshots,
                     self._observability._failure_analysis)

        # 将可观测性回调注入到已创建的 LLMClient
        self.llm_client.llm._obs_cb = self._observability.on_llm_call

        # 如果 task_id 为 None（命令行调用），基于 batch_timestamp 自动生成
        if self.file_manager.task_id is None or self.file_manager.task_id == "unknown_task":
            auto_task_id = f"task_{self.batch_timestamp}"
            self.file_manager.task_id = auto_task_id
            logger.debug("自动生成 task_id: %s", auto_task_id)

        # 初始化浏览器
        self._init_browser()

        # 解析测试用例文件（返回用例列表）
        cases = parse_testcase(file_path)
        logger.info("解析到 %d 个用例", len(cases))

        if self.reorder_cases_after_parse and len(cases) > 1:
            cases, reorder_status = reorder_cases_after_parse(cases, self.llm_client)
            logger.info("用例依赖排序: %s", reorder_status)

        _order_lines = ["调整后执行顺序（用例ID + 用例依赖）:"]
        for _i, _c in enumerate(cases, start=1):
            _cid = str(_c.get("case_id") or "").strip() or "(无case_id)"
            _deps = _c.get("case_dependencies") or []
            if isinstance(_deps, list) and _deps:
                _dep_s = "；".join(str(d).strip() for d in _deps if str(d).strip())
            else:
                _dep_s = "无"
            _order_lines.append(f"  {_i}. {_cid} | 用例依赖: {_dep_s}")
        logger.info("\n".join(_order_lines))

        if not cases:
            raise ValueError("测试用例文件中没有找到任何用例")

        self._case_actions_registry.clear()
        self._batch_operation_log.clear()
        batch_ordered_case_ids = [str(c.get("case_id") or "").strip() for c in cases]

        # 处理每个用例
        batch_start = datetime.now()
        self.all_case_results = []
        self.generated_code_items = []

        for idx, case_data in enumerate(cases, start=1):
            logger.info("=" * 80)
            logger.info("处理用例 %d/%d", idx, len(cases))
            logger.info("=" * 80)

            result = self._process_single_case(
                case_data,
                file_path,
                batch_ordered_case_ids=batch_ordered_case_ids,
            )
            self.all_case_results.append(result)

        if self.file_manager.batch_dir:
            try:
                _bol = self.file_manager.batch_dir / "batch_operation_log.json"
                _bol.write_text(
                    json.dumps(self._batch_operation_log, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
                logger.info("批次操作流水已写入: %s", _bol)
            except Exception as e:
                logger.warning("写入 batch_operation_log.json 失败: %s", e)

        # 批次结束时持久化 selector_cache
        if self._selector_cache:
            try:
                base_output_path = Path(self.file_manager.base_output_dir) if hasattr(self.file_manager, 'base_output_dir') and self.file_manager.base_output_dir else None
                if base_output_path:
                    self._selector_cache.save_to_file(base_output_path)
                    logger.info("selector_cache 已持久化 | size=%d", self._selector_cache.size)
            except Exception as e:
                logger.warning("selector_cache 持久化失败: %s", e)

        # 批次结束时持久化 selector_memory
        if self._selector_memory:
            try:
                base_output_path = Path(self.file_manager.base_output_dir) if hasattr(self.file_manager, 'base_output_dir') and self.file_manager.base_output_dir else None
                if base_output_path:
                    self._selector_memory.save_to_file(base_output_path)
                    logger.info("selector_memory 已持久化 | size=%d", self._selector_memory.size)
            except Exception as e:
                logger.warning("selector_memory 持久化失败: %s", e)

        # 批次结束时持久化 structure_learner
        if self._structure_learner:
            try:
                base_output_path = Path(self.file_manager.base_output_dir) if hasattr(self.file_manager, 'base_output_dir') and self.file_manager.base_output_dir else None
                if base_output_path:
                    self._structure_learner.save_to_file(base_output_path)
                    logger.info("structure_learner 已持久化 | pages=%d | rules=%d", self._structure_learner.size, self._structure_learner.total_rules)
            except Exception as e:
                logger.warning("structure_learner 持久化失败: %s", e)

        batch_end = datetime.now()
        batch_duration = (batch_end - batch_start).total_seconds()

        # 生成批次汇总报告
        total_cases = len(self.all_case_results)
        passed_cases = sum(1 for r in self.all_case_results if r.get("success"))
        failed_cases = total_cases - passed_cases

        # 构建批次汇总
        batch_dir_url = str(self.file_manager.batch_dir)
        
        batch_summary = {
            "batch_timestamp": self.batch_timestamp,
            "batch_dir": batch_dir_url,
            "source_file": file_path,
            "total_cases": total_cases,
            "passed_cases": passed_cases,
            "failed_cases": failed_cases,
            "success_rate": f"{(passed_cases / total_cases * 100):.1f}%" if total_cases > 0 else "0%",
            "execution_time": f"{int(batch_duration)}秒",
            "start_time": batch_start.isoformat(),
            "end_time": batch_end.isoformat(),
            "cases": self.all_case_results,
        }

        # 报告展示策略：按文件粒度
        # - 单 case：保持 case 级报告
        # - 多 case：生成并展示一个文件级总报告
        if total_cases <= 1:
            batch_summary["report_mode"] = "single_case"
            first_case = self.all_case_results[0] if self.all_case_results else {}
            batch_summary["report"] = first_case.get("report") or {"report_path": first_case.get("report_path")}
        else:
            batch_summary["report_mode"] = "file_level_aggregate"
            overview = self._save_batch_aggregate_report(batch_summary)
            batch_summary["report"] = overview

        # 保存批次汇总
        summary_path = self.file_manager.batch_dir / "batch_summary.json"
        with summary_path.open("w", encoding="utf-8") as f:
            json.dump(batch_summary, f, ensure_ascii=False, indent=2)
        
        logger.info(f"批次汇总已保存到本地: {summary_path}")

        logger.info("=" * 80)
        logger.info("批次执行完成 | total=%d, passed=%d, failed=%d", total_cases, passed_cases, failed_cases)
        logger.info("批次目录: %s", self.file_manager.batch_dir)
        logger.info("=" * 80)

        return batch_summary

    def close(self) -> None:
        """释放浏览器资源。先关 page/context，再 browser.close()，最后 playwright.stop() 兜底。均在同一线程中调用（Playwright 要求）。"""
        # try:
        #     if self.page:
        #         try:
        #             self.page.close()
        #         except Exception as e:
        #             logger.debug("关闭 page 时异常: %s", e)
        #         self.page = None
        # except Exception:
        #     pass
        # try:
        #     if self.context:
        #         try:
        #             self.context.close()
        #         except Exception as e:
        #             logger.debug("关闭 context 时异常: %s", e)
        #         self.context = None
        # except Exception:
        #     pass
        # browser.close() 必须在创建 browser 的同一线程中调用，否则会报 Cannot switch to a different thread
        try:
            if self.browser:
                try:
                    self.browser.close()
                except Exception as e:
                    logger.debug("关闭 browser 时异常: %s", e)
                self.browser = None
        except Exception:
            pass
        # 兜底：强制结束浏览器进程
        try:
            if self.playwright:
                try:
                    self.playwright.stop()
                except Exception as e:
                    logger.debug("关闭 playwright 时异常: %s", e)
                self.playwright = None
        except Exception:
            pass
        try:
            if self.file_manager:
                self.file_manager.cleanup()
        except Exception as exc:
            logger.warning("清理 file_manager 失败: %s", exc)
