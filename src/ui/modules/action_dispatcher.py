"""Action Dispatcher：统一分发 Playwright 动作"""

from __future__ import annotations

import json
import logging
import re
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from playwright.sync_api import Locator, Page

from src.ui.actions.action_types import ALLOWED_ACTIONS, WORKFLOW_CANVAS_ACTIONS
from src.ui.keyboard.keyboard_executor import KeyboardActionExecutor

logger = logging.getLogger(__name__)

# 需要元素定位的动作类型（需要 selector）
ELEMENT_REQUIRED_ACTIONS = {"click", "hover", "fill", "assert_text", "assert_count", "assert_table", "upload"}

# element_resolver 在菜单导航中若模型选择不跳转，_resolve_selector 返回此占位符（勿作真实 selector）
SKIP_MENU_NAVIGATION_SELECTOR = "__SKIP_MENU_NAVIGATION__"

# [2026-06-16 新增] assert_count 数量比较符（extra.operator，默认 eq 兼容旧行为）
_COUNT_OPERATORS = frozenset({"eq", "gte", "lte", "gt", "lt"})
_COUNT_OP_SYMBOL = {"eq": "==", "gte": ">=", "lte": "<=", "gt": ">", "lt": "<"}


def _parse_count_operator(extra: Dict[str, Any]) -> str:
    op = str((extra or {}).get("operator") or "eq").lower().strip()
    if op in _COUNT_OPERATORS:
        return op
    if op:
        logger.warning("assert_count 非法 operator=%s，回退 eq", op)
    return "eq"


def _compare_assert_count(actual: int, expected: int, operator: str) -> bool:
    if operator == "gte":
        return actual >= expected
    if operator == "lte":
        return actual <= expected
    if operator == "gt":
        return actual > expected
    if operator == "lt":
        return actual < expected
    return actual == expected


def _count_assert_result(
    ok: bool, actual: int, expected: int, operator: str, label: str
) -> Tuple[bool, str]:
    op_sym = _COUNT_OP_SYMBOL.get(operator, "==")
    if ok:
        return True, f"{label}断言通过: 实际 {actual} {op_sym} 期望 {expected}"
    return False, f"{label}断言失败: 实际 {actual}, 期望 {op_sym} {expected}"


class ActionDispatcher:
    """统一分发 Playwright 动作的执行器"""
    
    def __init__(
        self,
        page: Page,
        base_url: str = "",
        element_resolver: Optional[Any] = None,
        save_semantic_dom_callback: Optional[Any] = None,
        resource_manager: Optional[Any] = None,
        resources: Optional[Dict[str, Dict[str, str]]] = None,
        file_manager: Optional[Any] = None,
        case_dir: Optional[Path] = None,
        selector_cache: Optional[Any] = None,
        selector_memory: Optional[Any] = None,
        rule_engine: Optional[Any] = None,
        structure_learner: Optional[Any] = None,
        observability: Optional[Any] = None,
        enable_flow_canvas: bool = False,
        flow_canvas_config: Optional[Any] = None,
        enable_api_call: bool = False,
        api_base_url: str = "",
        api_catalog: Optional[Dict[str, Dict[str, Any]]] = None,
    ):
        """
        初始化 Action Dispatcher

        Args:
            page: Playwright Page 对象
            base_url: 基础 URL
            element_resolver: 元素决策解析器（可选，用于运行时元素选择）
            save_semantic_dom_callback: 保存语义 DOM 的回调函数（可选，用于调试）
            resource_manager: 资源管理器（可选，用于解析文件资源）
            resources: 资源字典（可选，格式：{"resource_name": {"source": "...", "path": "..."}}）
            file_manager: 文件管理器（可选，用于管理上传文件）
            case_dir: 用例目录（可选，用于构建文件路径）
            selector_cache: 元素定位缓存（可选，用于短期缓存 + 自愈加速）
            selector_memory: 元素定位长期记忆库（可选，跨批次持续生效）
            rule_engine: 意图规则映射引擎（可选，确定性规则跳过 LLM）
            structure_learner: 页面结构学习器（可选，同页面/相似页面复用规则）
        """
        self.page = page
        self.base_url = base_url
        self.element_resolver = element_resolver
        self.save_semantic_dom_callback = save_semantic_dom_callback
        self.resource_manager = resource_manager
        self.resources = resources or {}
        self.file_manager = file_manager
        self.case_dir = case_dir
        self.selector_cache = selector_cache
        self.selector_memory = selector_memory
        self.rule_engine = rule_engine
        self.structure_learner = structure_learner
        self.observability = observability
        self.enable_flow_canvas = enable_flow_canvas
        self.flow_canvas_config = flow_canvas_config
        self.enable_api_call = enable_api_call
        self.api_base_url = api_base_url or ""
        self.api_catalog = api_catalog or {}
        self._fill_history: List[dict] = []  # 内存级 fill 操作历史，用于恢复丢失的值
        if self.resources:
            logger.debug(f"ActionDispatcher 接收到的 resources: {list(self.resources.keys())}")
        else:
            logger.warning("ActionDispatcher 接收到的 resources 为空")
        # 用例状态字典：用于存储用例执行过程中的状态（如初始分页总数等）
        self.case_state: Dict[str, Any] = {}
        # 跟踪需要清理的上传文件
        self.uploaded_files_to_cleanup: List[Path] = []
        # 弹窗感知：记录最近一次触发弹窗的按钮 selector
        self._last_dialog_trigger: Optional[str] = None
        # 键盘能力按需初始化，避免与其他动作耦合
        self._keyboard_executor: Optional[KeyboardActionExecutor] = None
    
    def dispatch(self, action: Dict[str, Any], case_id: Optional[str] = None) -> Tuple[bool, str]:
        """
        分发并执行单个动作
        
        Args:
            action: 动作字典，包含 type, selector, intent, value, extra
            case_id: 用例ID（可选，向后兼容 PlaywrightRunner 的调用）
        
        Returns:
            (success, message) 元组
        """
        # 当前实现无需按 case_id 分桶状态；保留入参用于兼容上层调用
        _ = case_id
        act_type = (action.get("type") or "").lower()

        if act_type == "api_call":
            if not self.enable_api_call:
                return False, (
                    "[api_call_disabled] 未启用 api_call；"
                    "请在 config/settings.yaml 设置 ui_automation.enable_api_call: true"
                )
            from src.ui.extensions.api_call import execute_api_call
            return execute_api_call(self.page, action, self.api_catalog, self.api_base_url)

        if act_type not in ALLOWED_ACTIONS:
            return False, f"未知动作: {act_type}"

        # 工作流画布（可选）：默认关闭，需在 settings.yaml 设置 enable_flow_canvas: true
        if act_type in WORKFLOW_CANVAS_ACTIONS:
            if not self.enable_flow_canvas:
                return False, (
                    "[flow_canvas_disabled] 未启用 flow_canvas；"
                    "请在 config/settings.yaml 设置 ui_automation.enable_flow_canvas: true"
                )
            return self._handle_workflow_canvas(action)

        value = action.get("value")
        extra = action.get("extra") or {}
        
        # 对于 upload 动作，如果 action 顶层有 inputs 字段，也将其合并到 extra 中
        # 这样可以支持两种格式：
        # 1. {"type": "upload", "inputs": {...}} (顶层 inputs)
        # 2. {"type": "upload", "extra": {"inputs": {...}}} (extra 中的 inputs)
        if act_type == "upload" and "inputs" in action and "inputs" not in extra:
            extra["inputs"] = action["inputs"]
        
        # 保存当前 intent，供后续处理使用
        intent = action.get("intent", "")
        self._current_intent = intent
        logger.debug(
            "dispatch 入参 | type=%s | intent=%s | value=%s | has_selector=%s",
            act_type,
            intent,
            (str(value)[:120] if value is not None else None),
            bool(action.get("selector")),
        )
        
        # 对于需要元素的动作，如果 selector 不存在，尝试通过 LLM 元素决策获取
        # upload 动作和 click/fill 一样，需要通过 ElementResolver 生成 selector
        selector = action.get("selector")
        
        if not selector and act_type in ELEMENT_REQUIRED_ACTIONS:
            intent = action.get("intent", "")
            # 否定断言（验证页面「不存在/不包含」某文本）：无需选元素，直接走否定断言逻辑，跳过解析
            _negation_kw = ["无", "不包含", "没有", "不显示", "不存在"]
            is_negative_assert_text = (
                act_type == "assert_text" and value and any(kw in intent for kw in _negation_kw)
            )
            if is_negative_assert_text:
                selector = "NEGATIVE_ASSERT"
            else:
                toast_keywords = ["提示", "toast", "消息", "通知", "成功提示", "失败提示"]
                is_toast_scenario = act_type == "assert_text" and any(kw in intent for kw in toast_keywords)
                if is_toast_scenario:
                    try:
                        selector = self._resolve_selector(action)
                        if selector == SKIP_MENU_NAVIGATION_SELECTOR:
                            msg = (action.get("extra") or {}).get("_menu_nav_skip_reason") or "菜单导航：模型判断无需跳转"
                            return True, msg
                        if not selector:
                            selector = "TOAST_SEARCH"  # 特殊标识，表示需要进行页面文本搜索
                    except Exception:
                        selector = "TOAST_SEARCH"
                else:
                    selector = self._resolve_selector(action)
                    if selector == SKIP_MENU_NAVIGATION_SELECTOR:
                        msg = (action.get("extra") or {}).get("_menu_nav_skip_reason") or "菜单导航：模型判断无需跳转"
                        return True, msg
                    if not selector:
                        return False, f"无法解析元素选择器，动作意图: {action.get('intent', '未知')}"
        
        # 如果还是没有 selector，使用默认值（向后兼容）
        if not selector:
            selector = "body"

        # 供重试逻辑记录「本次实际用于执行」的选择器，便于排除已尝试元素
        action["_resolved_selector_for_exec"] = selector
        
        try:
            if act_type == "goto":
                return self._handle_goto(value, extra, selector)
            elif act_type == "click":
                # 记录可能触发弹窗的按钮 selector
                self._record_dialog_trigger(selector, intent)
                # 仅当用例ID包含 jump 时走 expect_page，等待新页面并切换；否则只执行点击，不等待加载
                if case_id and "jump" in case_id.lower():
                    url_before = self.page.url
                    success, message = False, ""
                    try:
                        with self.page.context.expect_page(timeout=10000) as new_page_info:
                            success, message = self._handle_click(selector, intent)
                        if success:
                            try:
                                self.page = new_page_info.value
                                logger.info(
                                    "点击后检测到新页面/新标签，已切换到新页面，等待新页面加载完成"
                                )
                                try:
                                    self.page.wait_for_load_state("networkidle", timeout=10000)
                                except Exception:
                                    try:
                                        self.page.wait_for_load_state("load", timeout=5000)
                                    except Exception:
                                        pass
                                logger.info("新页面加载完成，后续步骤与预期结果将在新页面执行")
                            except Exception as e:
                                logger.debug("点击未打开新标签: %s", e)
                                self._wait_for_navigation_if_url_changed(url_before)
                    except Exception as e:
                        if not success:
                            raise
                        logger.debug("expect_page 超时或未打开新标签: %s", e)
                        self._wait_for_navigation_if_url_changed(url_before)
                    # click 后全局恢复：下拉选择可能触发框架重渲染，导致之前 fill 的值丢失
                    self._recover_lost_fill_values()
                    return success, message
                else:
                    # 监听 context「page」事件：点击导致同 context 新标签/弹窗时切换 self.page（与 jump 的 expect_page 互补）
                    return self._click_with_context_page_event_listener(selector, intent)
            elif act_type == "hover":
                return self._handle_hover(selector, intent)
            elif act_type == "wait":
                return self._handle_wait(value, extra, action.get("intent", ""))
            elif act_type == "fill":
                logger.debug("dispatch: 准备执行 fill 动作 | selector=%s | value=%s", selector, str(value)[:50] if value else "")
                return self._handle_fill(selector, value, intent)
            elif act_type == "press":
                return self._handle_press(selector, value, extra, intent)
            elif act_type == "assert_text":
                intent = action.get("intent", "")
                if selector == "NEGATIVE_ASSERT" or (value and intent and any(kw in intent for kw in ["无", "不包含", "没有", "不显示", "不存在"])):
                    return self._handle_assert_text_negative(value)
                return self._handle_assert_text(selector, value, intent)
            elif act_type == "assert_count":
                # 检查是否需要记录初始分页总数
                intent = action.get("intent", "")
                if any(kw in intent for kw in ["分页", "总数", "总条数", "总记录"]):
                    # 如果还没有记录初始值，且当前是首次访问列表页，记录初始总数
                    if "initial_count" not in self.case_state:
                        # 尝试获取当前总数并记录
                        try:
                            # 这里先不记录，等 assert_count 执行时再记录
                            # 因为此时可能还没有合适的 selector
                            pass
                        except Exception:
                            pass
                return self._handle_assert_count(selector, value, extra, action.get("intent", ""))
            elif act_type == "assert_table":
                return self._handle_assert_table(selector, value, extra)
            elif act_type == "assets":
                # 若 intent 包含否定词（无/不包含/没有/不显示/不存在），则执行否定断言
                intent = action.get("intent", "")
                if value and any(kw in intent for kw in ["无", "不包含", "没有", "不显示", "不存在"]):
                    return self._handle_assert_text_negative(value)
                return self._handle_assert(selector, value)
            elif act_type == "upload":
                return self._handle_upload(selector, value, extra)
            else:
                return False, f"未实现的动作类型: {act_type}"
        except Exception as e:
            logger.error("执行动作异常: %s | err=%s", action, e)
            return False, f"执行异常: {e}"

    def _handle_workflow_canvas(self, action: Dict[str, Any]) -> Tuple[bool, str]:
        """工作流画布（Vue Flow）专项动作：统一严格门禁后委托编排器。

        以下类型必须先通过 ``check_flow_canvas_prerequisites``，失败则固定返回
        ``[flow_canvas_mode_unavailable] <reason>``，不进入具体能力逻辑：
        analyze_flow_canvas、find_flow_node、drag_flow_node、nudge_flow_node、
        connect_flow_nodes、verify_flow_connection。
        """
        from src.ui.modules.flow_canvas.executor import WorkflowCanvasExecutor, inspector_config_from_extra
        from src.ui.modules.flow_canvas.guard import (
            build_flow_canvas_unavailable_message,
            check_flow_canvas_prerequisites,
            probe_flow_canvas,
        )
        from src.ui.modules.flow_canvas.inspector import (
            inspect_flow_canvas_structure,
            resolve_canvas_content_frame,
        )
        from src.ui.modules.flow_canvas.root_resolver import resolve_canvas_root

        act_type = (action.get("type") or "").lower()
        extra = action.get("extra") or {}
        value = action.get("value")
        cfg = inspector_config_from_extra(extra, self.flow_canvas_config)
        logger.info(
            "FlowCanvas 分支入口 | type=%s | has_value=%s | extra_keys=%s",
            act_type,
            value is not None and str(value) != "",
            sorted(list(extra.keys())) if isinstance(extra, dict) else [],
        )
        inspection_snapshot = inspect_flow_canvas_structure(self.page, cfg)

        gr = check_flow_canvas_prerequisites(self.page, cfg, action_type=act_type)
        gate_ok = bool(gr.get("connect_operable_ok")) if act_type == "connect_flow_nodes" else bool(gr["ok"])
        if not gate_ok:
            probe = probe_flow_canvas(self.page, cfg)
            # 门禁失败时做"只读结构采集"，用于解释 no_canvas_root/node_count=0 等原因。
            # 该采集不执行任何画布动作，不会修改页面状态。
            inspection = inspection_snapshot
            frame, _ = resolve_canvas_content_frame(self.page, cfg)
            resolved_root = resolve_canvas_root(frame, inspection) if frame else None
            dom_aligned = bool(
                inspection.get("editor_mode_guess") == "edit_mode"
                and (int(inspection.get("node_count") or 0) if str(inspection.get("node_count", 0)).isdigit() else False) > 0
                and resolved_root is not None
                and resolved_root.found
            )
            ts = time.strftime("%Y%m%d_%H%M%S")
            base_dir = self.case_dir if self.case_dir else Path.cwd()
            artifacts_dir = base_dir / "artifacts"
            artifacts_dir.mkdir(parents=True, exist_ok=True)
            inspection_path = artifacts_dir / f"flow_canvas_inspection_{ts}.json"
            # 落盘完整证据，便于后续 selector 校准、编辑态识别规则调整与问题复盘。
            inspection_path.write_text(
                json.dumps(inspection, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            logger.warning(
                "FlowCanvas 门禁失败 | type=%s | reason=%s | dom_aligned=%s | probe=%s | editor_mode=%s | likely_failure_reason=%s | node=%s handle=%s edge=%s | selector_hypotheses=%s | resolved_root_selector=%s | resolved_root_kind=%s | resolved_root_confidence_score=%s | root_accepted=%s | root_rejected=%s | query_host_probe=%s | url=%s | inspection=%s",
                act_type,
                gr["reason"],
                dom_aligned,
                probe,
                inspection.get("editor_mode_guess"),
                inspection.get("likely_failure_reason"),
                inspection.get("node_count"),
                inspection.get("handle_count"),
                inspection.get("edge_count"),
                inspection.get("selector_hypotheses"),
                (resolved_root.root_selector if resolved_root else ""),
                (resolved_root.root_kind if resolved_root else ""),
                (resolved_root.confidence_score if resolved_root else 0),
                (resolved_root.accepted_candidates if resolved_root else []),
                (resolved_root.rejected_candidates if resolved_root else []),
                (resolved_root.query_host_probe if resolved_root else {}),
                self.page.url,
                str(inspection_path),
            )
            unavailable = build_flow_canvas_unavailable_message(gr["reason"])
            return (
                False,
                f"{unavailable} | editor_mode_guess={inspection.get('editor_mode_guess')} "
                f"| likely_failure_reason={inspection.get('likely_failure_reason')} "
                f"| inspection={inspection_path}",
            )
        logger.info(
            "FlowCanvas 门禁通过 | type=%s | canvas_root_ok=%s | connect_operable_ok=%s | node_count=%s | root_kind=%s | root_confidence=%s | dom_aligned=%s",
            act_type,
            gr.get("canvas_root_ok"),
            gr.get("connect_operable_ok"),
            gr.get("node_count"),
            gr.get("root_kind"),
            gr.get("root_confidence"),
            True,
        )

        executor = WorkflowCanvasExecutor(
            self.page,
            case_state=self.case_state,
            config_defaults=self.flow_canvas_config,
        )
        ok, msg = executor.execute(act_type, extra, value)
        if not ok:
            ts = time.strftime("%Y%m%d_%H%M%S")
            base_dir = self.case_dir if self.case_dir else Path.cwd()
            artifacts_dir = base_dir / "artifacts"
            artifacts_dir.mkdir(parents=True, exist_ok=True)
            inspection_fail_path = artifacts_dir / f"flow_canvas_inspection_exec_fail_{ts}.json"
            inspection_fail_path.write_text(
                json.dumps(inspection_snapshot, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            connect_trace_path = None
            if act_type == "connect_flow_nodes":
                connect_trace = self.case_state.get("flow_canvas_last_connect_trace") or {}
                connect_trace_path = artifacts_dir / f"flow_canvas_connect_trace_{ts}.json"
                connect_trace_path.write_text(
                    json.dumps(connect_trace, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
                logger.warning(
                    "FlowCanvas 执行失败落盘 | type=%s | inspection_artifact_path=%s | connect_trace_artifact_path=%s",
                    act_type,
                    str(inspection_fail_path),
                    str(connect_trace_path),
                )
                msg = f"{msg} | inspection={inspection_fail_path} | connect_trace={connect_trace_path}"
            else:
                logger.warning(
                    "FlowCanvas 执行失败落盘 | type=%s | inspection_artifact_path=%s | connect_trace_artifact_path=%s",
                    act_type,
                    str(inspection_fail_path),
                    "",
                )
                msg = f"{msg} | inspection={inspection_fail_path}"
        logger.info("FlowCanvas 执行完成 | type=%s | ok=%s | msg=%s", act_type, ok, msg[:240])
        return ok, msg

    def _get_keyboard_executor(self) -> KeyboardActionExecutor:
        if self._keyboard_executor is None:
            self._keyboard_executor = KeyboardActionExecutor(self.page)
            logger.info("键盘能力已按需加载")
        else:
            self._keyboard_executor.page = self.page
        return self._keyboard_executor

    def _handle_press(
        self,
        selector: str,
        value: Any,
        extra: Dict[str, Any],
        intent: str = "",
    ) -> Tuple[bool, str]:
        logger.info(
            "开始执行 press 动作 | selector=%s | value=%s | intent=%s",
            selector,
            value,
            intent[:120] if intent else "",
        )
        executor = self._get_keyboard_executor()
        success, message = executor.execute_press(
            selector=selector,
            value=value,
            extra=extra,
            intent=intent,
        )
        logger.info("press 动作执行完成 | success=%s | message=%s", success, message)
        return success, message
    
    def _wait_dom_stable(self, timeout: int = 10000) -> None:
        """
        等待页面 DOM 进入稳定状态（短时间内无大规模变更）
        用于避免在 SPA 跳转 / 弹窗尚未渲染完成时抽取 DOM
        
        Args:
            timeout: 最大等待时间（毫秒），默认 2000ms
        """
        from src.ui.runtime.semantic_dom import wait_dom_stable

        # 与历史行为一致：连续 5000ms 无 DOM 变更才视为稳定（quiet 窗口较长，适合重操作后整页稳定）
        wait_dom_stable(self.page, timeout=timeout, quiet_ms=5000)
    
    def _wait_for_dialog_ready(self, xpath_candidate: str, timeout: int = 3000) -> bool:
        """
        等待弹窗渲染完成，检查目标元素是否已出现在 DOM 中
        
        Args:
            xpath_candidate: 目标元素的 XPath 选择器
            timeout: 最大等待时间（毫秒），默认 3000ms
        
        Returns:
            如果元素在超时前出现返回 True，否则返回 False
        """
        try:
            # 先等待弹窗容器出现（常见的弹窗容器选择器）
            dialog_containers = [
                '//div[@role="dialog"]',
                '//div[contains(@class, "el-overlay-message-box")]',
                '//div[contains(@class, "el-dialog")]',
                '//div[contains(@class, "modal")]',
                '//div[contains(@class, "el-overlay")]',
            ]
            
            dialog_found = False
            for dialog_sel in dialog_containers:
                try:
                    self.page.locator(dialog_sel).first.wait_for(state="visible", timeout=1000)
                    dialog_found = True
                    logger.debug(f"检测到弹窗容器: {dialog_sel}")
                    break
                except Exception:
                    continue
            
            if not dialog_found:
                logger.debug("未检测到弹窗容器，但继续等待目标元素")
            
            # 等待目标元素出现（使用 xpath_candidate）
            try:
                normalized_selector = self._normalize_xpath_selector(xpath_candidate)
                self.page.locator(normalized_selector).first.wait_for(state="attached", timeout=timeout)
                # 再次检查元素是否可见
                self.page.locator(normalized_selector).first.wait_for(state="visible", timeout=1000)
                logger.info(f"弹窗元素已渲染完成: {xpath_candidate}")
                return True
            except Exception as e:
                logger.debug(f"等待弹窗元素超时: {xpath_candidate}, 错误: {e}")
                return False
        except Exception as e:
            logger.debug(f"等待弹窗渲染失败: {e}")
            return False
    
    def _normalize_xpath_selector(self, selector: str) -> str:
        """
        规范化 XPath 选择器，确保 Playwright 能正确识别
        
        Playwright Python 的识别规则：
        - 以 // 开头的相对路径 XPath：自动识别
        - 以 / 开头（但不是 //）的绝对路径 XPath：需要 xpath= 前缀
        - CSS 选择器或其他格式：保持原样
        
        Args:
            selector: 原始选择器（可能是 XPath 或 CSS）
        
        Returns:
            规范化后的选择器
        """
        if not selector:
            return selector
        
        # 检查是否是绝对路径 XPath（以 / 开头但不是 //）
        if selector.startswith('/') and not selector.startswith('//'):
            return f"xpath={selector}"
        # // 开头的 XPath 在 frame 链式选择器中也应显式加前缀，避免被当成其他选择器语法
        if selector.startswith('//'):
            return f"xpath={selector}"
        # 复合 XPath 如 (//div[...])[1]，需加 xpath= 前缀
        if selector.strip().startswith('(') and '//' in selector:
            return f"xpath={selector}"
        return selector
    
    def _is_unique(self, selector: str, require_unique: bool = True) -> bool:
        """
        验证 selector 是否匹配元素
        
        Args:
            selector: 选择器字符串（CSS 或 XPath）
            require_unique: True 时要求唯一匹配(count==1)，False 时仅要求至少匹配一个(count>=1)

        Returns:
            require_unique=True 时：count==1 返回 True
            require_unique=False 时：count>=1 返回 True
        """
        try:
            normalized_selector = self._normalize_xpath_selector(selector)
            count = self.page.locator(normalized_selector).count()
            if require_unique:
                return count == 1
            return count >= 1
        except Exception:
            return False
    
    def _escape_xpath_string(self, value: str) -> str:
        """
        转义 XPath 字符串中的特殊字符
        
        Args:
            value: 需要转义的字符串
        
        Returns:
            转义后的字符串（适合在 XPath 属性选择器中使用）
        """
        # 优先使用双引号（更常见）
        if '"' not in value:
            return f'"{value}"'
        # 如果包含双引号但不包含单引号，使用单引号
        elif "'" not in value:
            return f"'{value}'"
        else:
            # 如果同时包含两种引号，使用 concat 函数
            # 将字符串按单引号分割，然后用 concat 连接
            parts = []
            segments = value.split("'")
            for i, segment in enumerate(segments):
                if segment:
                    parts.append(f'"{segment}"')
                if i < len(segments) - 1:  # 除了最后一个，每个 segment 后需要添加单引号
                    parts.append('"\'"')
            return f"concat({', '.join(parts)})"
    
    def _extract_quoted_text_from_intent(self, intent: Optional[str]) -> Optional[str]:
        """从 intent 中提取第一个引号内文本（支持中英文引号）。"""
        if not intent:
            return None
        quote_patterns = [
            r"[\"""]([^\"""]+)[\"""]",
            r"[\''']([^\''']+)[\''']",
        ]
        for p in quote_patterns:
            m = re.search(p, intent)
            if m and (m.group(1) or "").strip():
                return m.group(1).strip()
        return None

    def _extract_all_quoted_texts_from_intent(self, intent: Optional[str]) -> List[str]:
        """提取 intent 中所有引号文本（按出现顺序，支持中英文引号）。"""
        if not intent:
            return []
        results: List[str] = []
        for p in (r"[\"""]([^\"""]+)[\"""]", r"[\''']([^\''']+)[\''']"):
            results.extend([m.strip() for m in re.findall(p, intent) if m and m.strip()])
        return results

    def _is_checkbox_tree_intent(self, intent: Optional[str]) -> bool:
        """判断是否为普通 checkbox 勾选意图（不含树节点语义）。"""
        if not intent:
            return False
        intent_lower = intent.lower()
        keywords = ["勾选", "取消勾选", "复选框", "checkbox", "选中", "取消选中"]
        if not any(kw in intent_lower for kw in keywords):
            return False
        tree_markers = ["树节点", "tree", "treeitem", "目录", "节点"]
        return not any(m in intent_lower for m in tree_markers)

    def _is_tree_checkbox_intent(self, intent: Optional[str]) -> bool:
        """判断是否为树节点勾选意图。"""
        if not intent:
            return False
        intent_lower = intent.lower()
        checkbox_keywords = ["勾选", "取消勾选", "复选框", "checkbox", "选中", "取消选中"]
        tree_markers = ["树节点", "tree", "treeitem", "目录", "节点"]
        return any(k in intent_lower for k in checkbox_keywords) and any(m in intent_lower for m in tree_markers)

    def _node_looks_like_tree_checkbox_context(self, node: Optional[Dict[str, Any]]) -> bool:
        """
        根据已选节点判断是否处于"树+复选框"上下文。
        目的：当 intent 仅写"勾选XX复选框"但未显式提"树节点"时，仍能走 tree checkbox 构建链路。
        """
        if not node:
            return False

        role = str(node.get("role") or "").lower()
        tag = str(node.get("tag") or "").lower()
        cls = str(node.get("class") or "").lower()
        xpath = str(node.get("xpath_candidate") or node.get("xpath") or "").lower()
        node_type = str(node.get("type") or "").lower()

        tree_markers = ("tree", "treeitem", "treenode", "tree-node", "ant-tree", "el-tree")
        checkbox_markers = ("checkbox", "menuitemcheckbox", "ant-tree-checkbox", "el-checkbox")

        has_tree = any(m in role for m in tree_markers) or any(m in cls for m in tree_markers) or any(m in xpath for m in tree_markers)
        has_checkbox = (
            ("checkbox" in role)
            or ("checkbox" in node_type)
            or any(m in cls for m in checkbox_markers)
            or any(m in xpath for m in checkbox_markers)
            or tag in {"label", "input"}
        )
        return has_tree and has_checkbox

    def _semantic_dom_has_tree_checkbox_context(
        self,
        semantic_dom: Optional[List[Dict[str, Any]]],
        target_text: Optional[str] = None,
    ) -> bool:
        """
        基于语义 DOM 判断当前页面是否存在"树 + 复选框"上下文。
        用于补强路由：intent 未提"树节点"时也能优先尝试 tree checkbox。
        """
        if not semantic_dom:
            return False

        has_tree = False
        has_checkbox = False
        text = (target_text or "").strip().lower()
        text_hit = not text

        for n in semantic_dom:
            role = str(n.get("role") or "").lower()
            cls = str(n.get("class") or "").lower()
            xpath = str(n.get("xpath_candidate") or n.get("xpath") or "").lower()
            t = str(n.get("text") or "").strip().lower()
            tag = str(n.get("tag") or "").lower()
            typ = str(n.get("type") or "").lower()

            if (not has_tree) and (
                role in {"tree", "treeitem"} or "tree" in cls or "tree" in xpath
            ):
                has_tree = True

            if (not has_checkbox) and (
                role in {"checkbox", "menuitemcheckbox"}
                or (tag == "input" and typ == "checkbox")
                or "checkbox" in cls
                or "checkbox" in xpath
            ):
                has_checkbox = True

            if (not text_hit) and text and t and text in t:
                text_hit = True

            if has_tree and has_checkbox and text_hit:
                return True

        return has_tree and has_checkbox and text_hit

    def _is_tree_node_click_intent(self, intent: Optional[str]) -> bool:
        """判断是否为树节点点击/展开/收起意图（非勾选）。"""
        if not intent:
            return False
        intent_lower = intent.lower()
        tree_markers = ["树节点", "tree", "treeitem", "目录", "节点"]
        click_markers = ["点击", "展开", "收起", "折叠", "expand", "collapse"]
        checkbox_keywords = ["勾选", "取消勾选", "复选框", "checkbox", "选中", "取消选中"]
        return (
            any(m in intent_lower for m in tree_markers)
            and any(c in intent_lower for c in click_markers)
            and not any(k in intent_lower for k in checkbox_keywords)
        )

    def _is_select_dropdown_intent(self, intent: Optional[str]) -> bool:
        """判断是否为下拉选择/展开相关意图（不依赖具体文案，只看"下拉/选择/下拉菜单"等关键词）"""
        if not intent:
            return False
        # 已解析为「点击下拉内的某选项」时，不应再走触发器展开逻辑
        if self._extract_dropdown_option_text_from_intent(intent):
            return False
        intent_lower = intent.lower()
        keywords = ["下拉框", "下拉菜单", "下拉", "dropdown", "选择", "select"]
        return any(kw in intent_lower for kw in keywords)

    def _extract_tree_target_text_from_intent(self, intent: Optional[str]) -> Optional[str]:
        """从树节点勾选意图中提取目标节点文本（如：菜单根）。"""
        if not intent:
            return None
        quoted = self._extract_quoted_text_from_intent(intent)
        if quoted:
            return quoted
        m = re.search(r"(?:勾选|取消勾选|选中|取消选中)\s*([^\s\"'，,。；;]+?)\s*(?:树节点|节点|复选框)?$", intent)
        if m:
            return (m.group(1) or "").strip()
        return None

    def _extract_tree_node_click_text_from_intent(self, intent: Optional[str]) -> Optional[str]:
        """从"点击/展开/收起XXX树节点"提取目标节点文本。"""
        if not intent:
            return None
        quoted = self._extract_quoted_text_from_intent(intent)
        if quoted:
            return quoted
        for pattern in [
            r"(?:点击|展开|收起|折叠)\s*([^\s\"'，,。；;]+?)\s*(?:树节点|节点)",
            r"(?:点击|展开|收起|折叠)\s*([^\s\"'，,。；;]+?)$",
        ]:
            m = re.search(pattern, intent)
            if m:
                return (m.group(1) or "").strip()
        return None

    def _is_switch_intent(self, intent: Optional[str]) -> bool:
        """判断是否为状态开关操作意图（启用/停用/switch）。"""
        if not intent:
            return False
        keywords = ["状态开关", "开关", "switch", "启用", "停用", "禁用"]
        intent_lower = intent.lower()
        return any(kw in intent_lower for kw in keywords)

    def _extract_dropdown_option_text_from_intent(self, intent: Optional[str]) -> Optional[str]:
        """从「点击XXX下拉选项」类 intent 中提取选项文案 XXX，用于强制按选项构建 selector，避免解析器选到列表中的同名 div。"""
        if not intent:
            return None

        def _normalize_option_text(raw: str) -> Optional[str]:
            t = (raw or "").strip().strip('"\'').strip()
            if not t:
                return None
            for sep in ("中的", "中"):
                if sep in t:
                    t = t.split(sep)[-1].strip()
            while True:
                nt = re.sub(r"(下拉选项|选项|下拉菜单|下拉框|下拉栏|下拉)$", "", t).strip()
                if nt == t:
                    break
                t = nt
            t = t.strip("，。；;、")
            if 1 <= len(t) <= 200:
                return t
            return None

        for pattern in [
            # 兼容：点击XX下拉栏/下拉框/下拉菜单中的YYY选项
            r"点击.+?下拉(?:栏|框|菜单).*?中的\s*[\"']?(.+?)[\"']?\s*选项",
            r"选择.+?下拉(?:栏|框|菜单).*?中的\s*[\"']?(.+?)[\"']?\s*选项",
            r"点击.+?下拉(?:栏|框|菜单).*?中的\s*[\"']?(.+?)[\"']?\s*下拉选项",
            r"选择.+?下拉(?:栏|框|菜单).*?中的\s*[\"']?(.+?)[\"']?\s*下拉选项",
            # 兼容：点击XX下拉框中的销售按钮（以「按钮」收尾，非「选项」）
            r"点击.+?下拉(?:栏|框|菜单).*?中的\s*[\"']?(.+?)[\"']?\s*按钮",
            r"选择.+?下拉(?:栏|框|菜单).*?中的\s*[\"']?(.+?)[\"']?\s*按钮",
            r"点击.+?下拉(?:栏|框|菜单).*?中\s*[\"']?(.+?)[\"']?\s*按钮",
            r"选择.+?下拉(?:栏|框|菜单).*?中\s*[\"']?(.+?)[\"']?\s*按钮",
            # 兼容：点击XX下拉栏中YYY选项（无"的"）
            r"点击.+?下拉(?:栏|框|菜单).*?中\s*[\"']?(.+?)[\"']?\s*选项",
            r"选择.+?下拉(?:栏|框|菜单).*?中\s*[\"']?(.+?)[\"']?\s*选项",
            r"点击.+?下拉(?:栏|框|菜单).*?中\s*[\"']?(.+?)[\"']?\s*下拉选项",
            r"选择.+?下拉(?:栏|框|菜单).*?中\s*[\"']?(.+?)[\"']?\s*下拉选项",
            r"点击\s*[\"']?(.+?)[\"']?\s*下拉选项",
            r"选择\s*[\"']?(.+?)[\"']?\s*下拉选项",
            r"点击\s*[\"']?(.+?)[\"']?\s*选项$",
            r"选择\s*[\"']?(.+?)[\"']?\s*选项$",
        ]:
            m = re.search(pattern, intent)
            if m:
                t = _normalize_option_text(m.group(1))
                if t:
                    return t
        return None

    def _is_dropdown_option_click_intent(self, intent: Optional[str]) -> bool:
        """判断是否为「在下拉栏里点击某一选项」的场景（如选择高风险、点击高风险），用于优先用 role=option[name=...]。"""
        if not intent:
            return False
        if self._extract_dropdown_option_text_from_intent(intent):
            return True
        # 「选择XX」多为下拉选选项
        if "选择" in intent:
            return True
        if "下拉" in intent and any(k in intent for k in ("选项", "项", "选")):
            return True
        return False

    def _node_looks_like_dropdown_option(self, node: Dict[str, Any]) -> bool:
        """节点是否为下拉选项（由解析器或 DOM 特征判断），用于即使用户只写「点击高风险」也走 role=option。"""
        if node.get("role") in ("option", "menuitem"):
            return True
        c = (node.get("class") or "")
        if isinstance(c, str) and "el-select-dropdown__item" in c:
            return True
        if isinstance(c, str) and "el-cascader-node" in c:
            return True
        x = (node.get("xpath_candidate") or node.get("xpath") or "")
        if isinstance(x, str) and ("el-select-dropdown" in x or "listbox" in x.lower()):
            return True
        if isinstance(x, str) and "cascader" in x.lower():
            return True
        return False

    def _is_fill_filterable_select_intent(self, intent: Optional[str]) -> bool:
        """是否为「在筛选下拉栏/下拉框填写」类 intent，需用 el-select（filterable）的输入框。"""
        if not intent:
            return False
        keywords = ["筛选下拉", "下拉栏填写", "下拉框填写", "可筛选下拉", "下拉框输入", "下拉栏输入", "筛选框"]
        return any(kw in intent for kw in keywords)

    def _extract_fill_label_from_intent(self, intent: Optional[str]) -> Optional[str]:
        """从 fill 类 intent 中提取「输入框/下拉栏」前的字段名（label），如「在源文件名称输入框填写」->「源文件名称」。"""
        if not intent or len(intent) < 4:
            return None
        for pattern in [
            r'在["\']?(.+?)["\']?\s*(?:筛选)?下拉(?:栏|框)?\s*(?:填写|输入)',
            # 「输入框中填写」中间有「中」，需单独匹配
            r'在\s*["\']?(.+?)["\']?\s*输入框中(?:填写|输入)',
            r'在["\']?(.+?)["\']?\s*输入框\s*(?:填写|输入)',
            r'向["\']?(.+?)["\']?\s*输入框',
            r'(?:填写|输入)\s*["\']?(.+?)["\']?\s*(?:为|到|到输入框)',
        ]:
            m = re.search(pattern, intent)
            if m:
                label = m.group(1).strip().strip('"\'')
                # 「在XX弹窗中的YY输入框」→ 取 YY
                if "的" in label:
                    label = label.split("的")[-1].strip()
                label = re.sub(r"(输入框|输入栏|文本框|字段)$", "", label).strip()
                if 2 <= len(label) <= 40:
                    return label
        return None

    def _build_selector_for_dropdown_option_from_intent(
        self,
        intent: Optional[str],
        semantic_dom: Optional[List[Dict[str, Any]]] = None,
    ) -> Optional[str]:
        """
        根据 intent 构建下拉/级联选项 selector。
        优先调用 skill（组件库适配逻辑），本地仅保留通用兜底（不绑定 Element UI）。
        """
        option_text = self._extract_dropdown_option_text_from_intent(intent)
        if not option_text:
            return None
        option_text_norm = str(option_text).strip()[:200]
        text_escaped = self._escape_xpath_string(option_text_norm)
        name_escaped = option_text_norm.replace("\\", "\\\\").replace('"', '\\"')

        candidates: List[str] = []

        # 本地通用兜底（组件库无关）
        candidates.extend(
            [
                f'role=option[name="{name_escaped}"]',
                f'role=menuitem[name="{name_escaped}"]',
                f'role=menuitemcheckbox[name="{name_escaped}"]',
                f'role=treeitem[name="{name_escaped}"]',
                f"(//*[@role='option' and contains(normalize-space(.), {text_escaped})])[1]",
                f"(//*[@role='menuitem' and contains(normalize-space(.), {text_escaped})])[1]",
                f"(//*[@role='menuitemcheckbox' and contains(normalize-space(.), {text_escaped})])[1]",
                f"(//*[@role='treeitem' and contains(normalize-space(.), {text_escaped})])[1]",
                f"(//*[@role='listbox']//*[(@role='option' or @role='menuitem' or @role='menuitemcheckbox' or @role='treeitem') and contains(normalize-space(.), {text_escaped})])[1]",
                f"(//*[@role='menu' or @role='menubar']//*[(@role='menuitem' or @role='menuitemcheckbox') and contains(normalize-space(.), {text_escaped})])[1]",
                f"(//*[@role='tree']//*[@role='treeitem' and contains(normalize-space(.), {text_escaped})])[1]",
                f"(//option[contains(normalize-space(.), {text_escaped})])[1]",
                f"(//*[contains(@class,'option') and contains(normalize-space(.), {text_escaped})])[1]",
                f"(//*[contains(@class,'menu-item') and contains(normalize-space(.), {text_escaped})])[1]",
                f"(//*[contains(@class,'dropdown-item') and contains(normalize-space(.), {text_escaped})])[1]",
            ]
        )

        # 去重保持顺序
        candidates = list(dict.fromkeys([c for c in candidates if c]))

        for sel in candidates:
            try:
                if self._is_unique(sel, require_unique=False):
                    logger.debug("点击下拉选项：从 intent 构建选项 selector（命中）: %s", sel)
                    return sel
            except Exception:
                pass

        logger.debug("点击下拉选项：所有候选 selector 均未命中（count=0），返回 None")
        return None

    def _build_selector_for_checkbox_from_intent(
        self,
        intent: Optional[str],
        node: Optional[Dict[str, Any]] = None,
        semantic_dom: Optional[List[Dict[str, Any]]] = None,
    ) -> Optional[str]:
        """
        根据 intent 构建"普通 checkbox"selector。
        优先调用 skill（组件库适配逻辑），本地仅保留通用兜底（不绑定 Element UI）。
        """
        target_text = self._extract_quoted_text_from_intent(intent) or self._extract_click_target_from_intent(intent)
        candidates: List[str] = []

        # 本地通用兜底（组件库无关）
        if target_text:
            text_escaped = self._escape_xpath_string(target_text)
            candidates.extend(
                [
                    f"(//*[@role='checkbox' and contains(normalize-space(.), {text_escaped})])[1]",
                    f"(//*[@role='menuitemcheckbox' and contains(normalize-space(.), {text_escaped})])[1]",
                    f"(//*[@role='listbox']//*[(@role='checkbox' or @role='menuitemcheckbox') and contains(normalize-space(.), {text_escaped})])[1]",
                    f"(//*[contains(@class,'checkbox') and not(ancestor::*[@role='tree' or @role='treeitem' or contains(@class,'tree')]) and contains(normalize-space(.), {text_escaped})])[1]",
                ]
            )
        candidates.extend(
            [
                "(//*[@role='checkbox'])[1]",
                "(//*[@role='menuitemcheckbox'])[1]",
            ]
        )

        # 3) 若有当前节点上下文，优先在其上下文内找 checkbox 控件
        if node:
            candidate_xpath = node.get("xpath_candidate") or node.get("xpath")
            if isinstance(candidate_xpath, str) and candidate_xpath.strip():
                candidates.extend(
                    [
                        f"({candidate_xpath}//*[@role='checkbox'])[1]",
                        f"({candidate_xpath}//*[@role='menuitemcheckbox'])[1]",
                        f"({candidate_xpath}//*[contains(@class,'checkbox')])[1]",
                        f"({candidate_xpath}/ancestor::*[@role='listitem'][1]//*[@role='checkbox'])[1]",
                    ]
                )

        candidates = list(dict.fromkeys([c for c in candidates if c]))
        for sel in candidates:
            try:
                full_sel = self._maybe_prefix_frame(sel, node or {}) or sel
                if self._is_unique(full_sel):
                    logger.debug("checkbox 场景：构建 selector 命中: %s", full_sel)
                    return full_sel
            except Exception:
                continue
        return None

    def _build_selector_for_tree_checkbox_from_intent(
        self,
        intent: Optional[str],
        node: Optional[Dict[str, Any]] = None,
        semantic_dom: Optional[List[Dict[str, Any]]] = None,
    ) -> Optional[str]:
        """
        根据 intent 构建"树节点勾选"selector。
        """
        target_text = self._extract_tree_target_text_from_intent(intent)
        candidates: List[str] = []

        if target_text:
            text_escaped = self._escape_xpath_string(target_text)
            candidates.extend(
                [
                    f"(//*[contains(normalize-space(.), {text_escaped})]/ancestor::*[@role='treeitem'][1]//*[(@role='checkbox' or @role='menuitemcheckbox') or ((self::label or self::span or self::button) and contains(@class,'checkbox'))])[1]",
                    f"(//*[@role='treeitem'][.//*[contains(normalize-space(.), {text_escaped})]]//*[@role='checkbox'])[1]",
                    f"(//*[@role='treeitem'][.//*[contains(normalize-space(.), {text_escaped})]]//*[@role='menuitemcheckbox'])[1]",
                    f"(//*[@role='treeitem'][.//*[contains(normalize-space(.), {text_escaped})]]//*[self::label or self::span or self::button][contains(@class,'checkbox')])[1]",
                    f"(//*[@role='tree']//*[@role='treeitem'][.//*[contains(normalize-space(.), {text_escaped})]]//*[@role='checkbox'])[1]",
                    f"(//*[@role='tree']//*[@role='treeitem'][.//*[contains(normalize-space(.), {text_escaped})]]//*[self::label or self::span or self::button][contains(@class,'checkbox')])[1]",
                    f"(//*[contains(@class,'tree') and .//*[contains(normalize-space(.), {text_escaped})]]//*[contains(@class,'checkbox')])[1]",
                    f"(//*[contains(normalize-space(.), {text_escaped})]/ancestor::*[.//*[contains(normalize-space(.), {text_escaped})] and .//*[contains(@class,'checkbox')]][1]//*[self::label or self::span or self::button][contains(@class,'checkbox')])[1]",
                    f"(//*[contains(normalize-space(.), {text_escaped})]/ancestor::*[@role='treeitem' or contains(@class,'tree')][1]//span[contains(@class,'el-checkbox__input')])[1]",
                    f"(//*[contains(normalize-space(.), {text_escaped})]/ancestor::*[@role='treeitem' or contains(@class,'tree')][1]//span[contains(@class,'ant-tree-checkbox')])[1]",
                ]
            )
        candidates.extend(
            [
                "(//*[@role='treeitem']//*[@role='checkbox'])[1]",
                "(//*[@role='tree']//*[@role='checkbox'])[1]",
            ]
        )

        if node:
            candidate_xpath = node.get("xpath_candidate") or node.get("xpath")
            if isinstance(candidate_xpath, str) and candidate_xpath.strip():
                candidates.extend(
                    [
                        f"({candidate_xpath}/ancestor::*[@role='treeitem'][1]//*[@role='checkbox'])[1]",
                        f"({candidate_xpath}/ancestor::*[@role='treeitem'][1]//*[@role='menuitemcheckbox'])[1]",
                        f"({candidate_xpath}/ancestor::*[@role='treeitem' or contains(@class,'tree')][1]//*[self::label or self::span or self::button][contains(@class,'checkbox')])[1]",
                        f"({candidate_xpath}/ancestor::*[.//*[contains(@class,'checkbox')]][1]//*[self::label or self::span or self::button][contains(@class,'checkbox')])[1]",
                    ]
                )

        candidates = list(dict.fromkeys([c for c in candidates if c]))
        for sel in candidates:
            try:
                full_sel = self._maybe_prefix_frame(sel, node or {}) or sel
                if self._is_unique(full_sel):
                    logger.debug("tree checkbox 场景：构建 selector 命中: %s", full_sel)
                    return full_sel
            except Exception:
                continue
        return None

    def _build_selector_for_tree_node_click_from_intent(
        self,
        intent: Optional[str],
        node: Optional[Dict[str, Any]] = None,
        semantic_dom: Optional[List[Dict[str, Any]]] = None,
    ) -> Optional[str]:
        """
        根据 intent 构建"树节点点击/展开"selector，优先点击展开图标（svg/i/switcher）。
        """
        target_text = self._extract_tree_node_click_text_from_intent(intent)
        candidates: List[str] = []

        if target_text:
            text_escaped = self._escape_xpath_string(target_text)
            candidates.extend(
                [
                    # Ant Tree：标题精确匹配 -> switcher
                    f"(//*[contains(@class,'ant-tree-treenode')][.//*[contains(@class,'ant-tree-title') and normalize-space(.)={text_escaped}]]//*[contains(@class,'ant-tree-switcher')])[1]",
                    f"(//*[contains(@class,'ant-tree-treenode')][.//*[contains(@class,'ant-tree-title') and normalize-space(.)={text_escaped}]]//*[contains(@class,'ant-tree-switcher')]//*[local-name()='svg'])[1]",
                    # Element/custom tree：同一 content 行标题精确匹配 -> expand-icon
                    f"(//div[contains(@class,'el-tree-node__content')][.//*[contains(@class,'custom-tree-node__name') and normalize-space(.)={text_escaped}]]//*[contains(@class,'el-tree-node__expand-icon')])[1]",
                    f"(//div[contains(@class,'el-tree-node__content')][.//*[contains(@class,'el-tree-node__label') and normalize-space(.)={text_escaped}]]//*[contains(@class,'el-tree-node__expand-icon')])[1]",
                    f"(//div[contains(@class,'el-tree-node__content')][.//p[normalize-space(.)={text_escaped}]]//*[contains(@class,'el-tree-node__expand-icon')])[1]",
                    f"(//div[contains(@class,'el-tree-node__content')][.//*[contains(@class,'custom-tree-node__name') and normalize-space(.)={text_escaped}] or .//*[contains(@class,'el-tree-node__label') and normalize-space(.)={text_escaped}] or .//p[normalize-space(.)={text_escaped}]]//*[contains(@class,'el-tree-node__expand-icon')]//*[local-name()='svg'])[1]",
                    # 通用 role=treeitem
                    f"(//*[@role='treeitem'][.//*[contains(@class,'tree-title') and normalize-space(.)={text_escaped}] or .//*[normalize-space(.)={text_escaped}]]//*[contains(@class,'switcher') or contains(@class,'expand-icon') or contains(@class,'caret')])[1]",
                    f"(//*[@role='treeitem'][.//*[normalize-space(.)={text_escaped}]]//*[@aria-label='caret-down' or @aria-label='caret-right' or contains(@aria-label,'caret')])[1]",
                ]
            )

        if node:
            candidate_xpath = node.get("xpath_candidate") or node.get("xpath")
            if isinstance(candidate_xpath, str) and candidate_xpath.strip():
                candidates.extend(
                    [
                        f"({candidate_xpath}/ancestor::*[@role='treeitem'][1]//*[contains(@class,'switcher')])[1]",
                        f"({candidate_xpath}/ancestor::*[@role='treeitem'][1]//*[contains(@class,'expand-icon') or contains(@class,'caret')])[1]",
                        f"({candidate_xpath}/ancestor::div[contains(@class,'el-tree-node__content')][1]//*[contains(@class,'el-tree-node__expand-icon')])[1]",
                        f"({candidate_xpath}/ancestor::*[contains(@class,'ant-tree-treenode')][1]//*[contains(@class,'ant-tree-switcher')])[1]",
                    ]
                )

        candidates = list(dict.fromkeys([c for c in candidates if c]))
        for sel in candidates:
            try:
                full_sel = self._maybe_prefix_frame(sel, node or {}) or sel
                if self._is_unique(full_sel, require_unique=False):
                    logger.debug("tree node click 场景：构建 selector 命中: %s", full_sel)
                    return full_sel
            except Exception:
                continue
        return None

    def _extract_dropdown_trigger_label_from_intent(self, intent: Optional[str]) -> Optional[str]:
        """从「点击XXX下拉框/下拉菜单」类 intent 提取字段名 XXX。"""
        if not intent:
            return None
        for pattern in [
            # 弹窗/对话框/抽屉内的字段名（避免整段「新建条目弹窗中的分类标签」被当成 label）
            r"(?:弹窗|对话框|抽屉|窗口)中的\s*[\"']?(.+?)[\"']?\s*下拉框",
            r"(?:弹窗|对话框|抽屉|窗口)中的\s*[\"']?(.+?)[\"']?\s*下拉菜单",
            r"(?:弹窗|对话框|抽屉|窗口)中的\s*[\"']?(.+?)[\"']?\s*下拉栏",
            r"中的\s*[\"']?(.+?)[\"']?\s*下拉框\s*展开",
            r"中的\s*[\"']?(.+?)[\"']?\s*下拉菜单\s*展开",
            r"点击\s*[\"']?(.+?)[\"']?\s*下拉框",
            r"点击\s*[\"']?(.+?)[\"']?\s*下拉菜单",
            r"点击\s*[\"']?(.+?)[\"']?\s*下拉栏",
            r"展开\s*[\"']?(.+?)[\"']?\s*下拉框",
            r"展开\s*[\"']?(.+?)[\"']?\s*下拉菜单",
            r"展开\s*[\"']?(.+?)[\"']?\s*下拉栏",
            # 兼容：点击XX下拉栏中的YYY选项 -> 提取 XX
            r"点击\s*[\"']?(.+?)[\"']?\s*下拉(?:栏|框|菜单).*?中",
        ]:
            m = re.search(pattern, intent)
            if m:
                label = (m.group(1) or "").strip().strip('"\'')
                if 1 <= len(label) <= 50:
                    return label
        return None

    def _build_click_selector_for_dropdown_trigger(self, intent: Optional[str]) -> Optional[str]:
        """为「点击XX下拉框」构建触发器 selector，优先限定到弹窗表单项，兼容 el-select/el-cascader。"""
        if not self._is_select_dropdown_intent(intent):
            return None
        if intent and "下拉选项" in intent:
            return None
        label = self._extract_dropdown_trigger_label_from_intent(intent)
        if not label:
            return None
        text_escaped = self._escape_xpath_string(label)
        candidates = [
            f"(//div[@role='dialog']//div[contains(@class,'el-form-item')][.//*[contains(normalize-space(.), {text_escaped})]]//*[contains(@class,'el-cascader')]//*[contains(@class,'el-input__wrapper')])[1]",
            f"(//div[contains(@class,'el-dialog')]//div[contains(@class,'el-form-item')][.//*[contains(normalize-space(.), {text_escaped})]]//*[contains(@class,'el-cascader')]//*[contains(@class,'el-input__wrapper')])[1]",
            f"(//*[contains(@class,'el-overlay-dialog')]//div[contains(@class,'el-form-item')][.//*[contains(normalize-space(.), {text_escaped})]]//*[contains(@class,'el-select__wrapper')])[1]",
            f"(//div[@role='dialog']//div[contains(@class,'el-form-item')][.//*[contains(normalize-space(.), {text_escaped})]]//*[contains(@class,'el-select__wrapper')])[1]",
            f"(//div[contains(@class,'el-dialog')]//div[contains(@class,'el-form-item')][.//*[contains(normalize-space(.), {text_escaped})]]//*[contains(@class,'el-select__wrapper')])[1]",
            f"(//div[@role='dialog']//div[contains(@class,'el-form-item')][.//*[contains(normalize-space(.), {text_escaped})]]//*[contains(@class,'el-input__wrapper')])[1]",
            f"(//div[contains(@class,'el-dialog')]//div[contains(@class,'el-form-item')][.//*[contains(normalize-space(.), {text_escaped})]]//*[contains(@class,'el-input__wrapper')])[1]",
            f"(//div[contains(@class,'el-form-item')][.//*[contains(normalize-space(.), {text_escaped})]]//*[contains(@class,'el-cascader')]//*[contains(@class,'el-input__wrapper')])[1]",
            f"(//div[contains(@class,'el-form-item')][.//*[contains(normalize-space(.), {text_escaped})]]//*[contains(@class,'el-select__wrapper')])[1]",
            f"(//div[contains(@class,'el-form-item')][.//*[contains(normalize-space(.), {text_escaped})]]//*[contains(@class,'el-input__wrapper')])[1]",
        ]
        for sel in candidates:
            try:
                if self._is_unique(sel, require_unique=False):
                    logger.debug("点击下拉框：按字段名+表单项构建触发器 selector: %s", sel)
                    return sel
            except Exception:
                pass

        # 通过 placeholder 属性查找（适用于表单 label 不可见、或 el-form-item 内无字段文本的场景）
        placeholder_candidates = [
            f"(//input[contains(@placeholder, {text_escaped})]/ancestor::*[contains(@class,'el-cascader')][1]//div[contains(@class,'el-input__wrapper')])[1]",
            f"(//input[contains(@placeholder, {text_escaped})]/ancestor::*[contains(@class,'el-cascader')][1])[1]",
            f"(//input[contains(@placeholder, {text_escaped})]/ancestor::*[contains(@class,'el-select')][1]//div[contains(@class,'el-select__wrapper')])[1]",
            f"(//input[contains(@placeholder, {text_escaped})]/ancestor::div[contains(@class,'el-input__wrapper')][1])[1]",
            f"(//input[contains(@placeholder, {text_escaped})])[1]",
        ]
        for sel in placeholder_candidates:
            try:
                if self._is_unique(sel, require_unique=False):
                    logger.debug("点击下拉框：按 placeholder 属性构建触发器 selector: %s", sel)
                    return sel
            except Exception:
                pass

        return None

    def _is_el_select_non_clickable_internal_node(self, node: Dict[str, Any]) -> bool:
        """Element Plus 内部用于测宽等隐藏节点，不可作为 click 目标。"""
        cls = ((node.get("class") or "") if isinstance(node.get("class"), str) else "").lower()
        if "el-select__input-calculator" in cls:
            return True
        if "el-select__input-wrapper" in cls and (node.get("text") or "").strip() == "":
            tag = (node.get("tag") or "").lower()
            if tag == "span":
                return True
        return False

    def _promote_el_select_internal_click_selector(
        self, node: Dict[str, Any], intent: Optional[str]
    ) -> Optional[str]:
        """
        将落在 el-select 内部隐藏节点上的语义节点，改写为 .el-select__wrapper 或 combobox input。
        """
        if not self._is_el_select_non_clickable_internal_node(node):
            return None
        cand = node.get("xpath_candidate") or node.get("xpath")
        promoted: List[str] = []
        if cand:
            inner = self._normalize_xpath_selector(cand)
            promoted.extend(
                [
                    f"({inner}/ancestor::div[contains(@class,'el-select__wrapper')][1])",
                    f"({inner}/ancestor::div[contains(@class,'el-select')][not(contains(@class,'el-select__dropdown'))][1]//div[contains(@class,'el-select__wrapper')])[1]",
                    f"({inner}/ancestor::div[contains(@class,'el-select__wrapper')][1]//input[@role='combobox'])[1]",
                    f"({inner}/ancestor::div[contains(@class,'el-select__wrapper')][1]//input[contains(@class,'el-select__input')])[1]",
                ]
            )
        if self._is_select_dropdown_intent(intent):
            trig = self._build_click_selector_for_dropdown_trigger(intent)
            if trig:
                promoted.append(trig)
        for sel in promoted:
            try:
                full_sel = self._maybe_prefix_frame(sel, node) or sel
                if self._is_unique(full_sel, require_unique=False):
                    return full_sel
            except Exception:
                continue
        return None

    def _build_fill_selector_for_filterable_select(self, intent: Optional[str]) -> Optional[str]:
        """当 intent 为「在筛选下拉栏填写」时，用 el-select（filterable）内的 input 构建 selector；若有字段名则限定到该表单项。
        支持任意多个下拉：按 intent 中的 label（如「源文件名称」「目标文件名称」「负责人」）匹配表单项，不依赖顺序。"""
        if not self._is_fill_filterable_select_intent(intent):
            return None
        # el-select filterable 的 input：wrapper 带 is-filterable，或父级 .el-select 带 is-filterable；兜底用任意 el-select 的 input
        base_inputs = [
            "//div[contains(@class,'el-select__wrapper') and contains(@class,'is-filterable')]//input[contains(@class,'el-select__input') or @role='combobox']",
            "//div[contains(@class,'el-select') and contains(@class,'is-filterable')]//input[contains(@class,'el-select__input') or @role='combobox']",
            "//div[contains(@class,'el-select__wrapper')]//input[contains(@class,'el-select__input') or @role='combobox']",
        ]
        label = self._extract_fill_label_from_intent(intent)
        candidates = []
        if label:
            # 仅用完整 label 区分弹窗内多个筛选下拉；可选尝试去掉「名称」后缀以兼容 DOM 简短文案
            labels_to_try = [label]
            if label.endswith("名称") and len(label) > 2:
                short = label[:-2]
                if short not in labels_to_try:
                    labels_to_try.append(short)
            for lb in labels_to_try:
                text_escaped = self._escape_xpath_string(lb)
                for base in base_inputs:
                    candidates.extend([
                        f"(//div[contains(@class,'el-dialog')]//div[contains(@class,'el-form-item')][.//*[contains(normalize-space(.), {text_escaped})]]{base})[1]",
                        f"(//div[@role='dialog']//div[contains(@class,'el-form-item')][.//*[contains(normalize-space(.), {text_escaped})]]{base})[1]",
                        f"(//div[contains(@class,'el-form-item')][.//*[contains(normalize-space(.), {text_escaped})]]{base})[1]",
                    ])
        else:
            # 仅当未提取到 label 时才用「弹窗内第一个」兜底，避免有 label 时误填第一个下拉
            for base in base_inputs:
                candidates.extend([
                    f"(//div[contains(@class,'el-dialog')]{base})[1]",
                    f"(//div[@role='dialog']{base})[1]",
                ])
                candidates.append(f"({base})[1]")
        for sel in candidates:
            try:
                if self._is_unique(sel, require_unique=False):
                    logger.debug("fill 筛选下拉栏：使用 el-select is-filterable 输入框 selector: %s", sel)
                    return sel
            except Exception:
                pass
        logger.debug("fill 筛选下拉栏：未找到匹配的 el-select 输入框（弹窗可能未打开或结构不符），将回退到元素解析器")
        return None

    def _build_fill_selector_by_label(self, intent: Optional[str]) -> Optional[str]:
        """按 intent 中的表单字段名（label）构建 fill 选择器（普通输入框），优先弹窗内表单项。"""
        if self._is_fill_filterable_select_intent(intent):
            return None  # 筛选下拉栏走 _build_fill_selector_for_filterable_select
        label = self._extract_fill_label_from_intent(intent)
        if not label:
            return None
        text_escaped = self._escape_xpath_string(label)
        candidates = [
            f"(//div[contains(@class,'el-dialog')]//div[contains(@class,'el-form-item')][.//*[contains(normalize-space(.), {text_escaped})]]//input[not(@type='hidden')])[1]",
            f"(//div[contains(@class,'el-overlay-dialog')]//div[contains(@class,'el-form-item')][.//*[contains(normalize-space(.), {text_escaped})]]//input[not(@type='hidden')])[1]",
            f"(//div[@role='dialog']//div[contains(@class,'el-form-item')][.//*[contains(normalize-space(.), {text_escaped})]]//input[not(@type='hidden')])[1]",
            f"(//div[contains(@class,'el-form-item')][.//*[contains(normalize-space(.), {text_escaped})]]//input[not(@type='hidden')])[1]",
            # 发布记录等弹窗中常见 textarea 字段
            f"(//div[contains(@class,'el-dialog')]//div[contains(@class,'el-form-item')][.//*[contains(normalize-space(.), {text_escaped})]]//textarea)[1]",
            f"(//div[contains(@class,'el-overlay-dialog')]//div[contains(@class,'el-form-item')][.//*[contains(normalize-space(.), {text_escaped})]]//textarea)[1]",
            f"(//div[@role='dialog']//div[contains(@class,'el-form-item')][.//*[contains(normalize-space(.), {text_escaped})]]//textarea)[1]",
            f"(//div[contains(@class,'el-form-item')][.//*[contains(normalize-space(.), {text_escaped})]]//textarea)[1]",
            # 兼容 role=textbox 的实现
            f"(//div[contains(@class,'el-dialog')]//div[contains(@class,'el-form-item')][.//*[contains(normalize-space(.), {text_escaped})]]//*[@role='textbox'])[1]",
            f"(//div[contains(@class,'el-overlay-dialog')]//div[contains(@class,'el-form-item')][.//*[contains(normalize-space(.), {text_escaped})]]//*[@role='textbox'])[1]",
            f"(//div[@role='dialog']//div[contains(@class,'el-form-item')][.//*[contains(normalize-space(.), {text_escaped})]]//*[@role='textbox'])[1]",
        ]
        for sel in candidates:
            try:
                if self._is_unique(sel, require_unique=False):
                    logger.debug("fill 按 intent 字段名（表单项 label）构建 selector: %s", sel)
                    return sel
            except Exception:
                pass
        return None

    def _is_auto_generated_id(self, id_str: str) -> bool:
        """检测是否为框架自动生成的 id（如 Element UI 的 el-id-xxx），此类 id 会随渲染变化，不宜用作 selector。"""
        if not id_str or not isinstance(id_str, str):
            return False
        s = id_str.strip()
        if re.match(r"^el-id-\d+-\d+$", s):
            return True  # Element UI 自动生成
        return False

    def _extract_id_from_xpath_selector(self, selector: Optional[str]) -> Optional[str]:
        """从 XPath 选择器中提取 @id 值，如 //*[@id="el-id-1-2"] -> el-id-1-2。"""
        if not selector or not isinstance(selector, str):
            return None
        m = re.search(r'@id\s*=\s*["\']([^"\']+)["\']', selector)
        if not m:
            return None
        return (m.group(1) or "").strip() or None

    def _extract_click_target_from_intent(self, intent: Optional[str]) -> Optional[str]:
        """从 click 类 intent 中提取目标文本（无引号时），如「点击设置按钮」->「设置」。"""
        if not intent or len(intent) < 4:
            return None
        # 点击XXX按钮、点击XXX链接、点击XXX选项、点击XXX、选择XXX
        for prefix in ("点击", "选择", "进入"):
            if prefix in intent:
                m = re.search(rf"{re.escape(prefix)}(.+?)(?:按钮|链接|选项|菜单项|菜单|项)?(?:$|，|。|、)", intent)
                if m:
                    t = m.group(1).strip().strip("\"'""''")
                    if 2 <= len(t) <= 100:
                        return t
        return None

    def _extract_row_anchor_from_intent(self, intent: Optional[str]) -> Optional[str]:
        """从「XXX这一行的删除/操作」类 intent 中提取行锚文本（如角色名、名称），用于锁定表格行。"""
        if not intent or len(intent) < 4:
            return None
        for pattern in [
            r"名称为\s*([^\s，。\"'、]+?)(?:这一行|的行|，|$)",
            r"为\s*([^\s，。\"'、]+?)(?:这一行|的行|，|$)",
        ]:
            m = re.search(pattern, intent)
            if m:
                t = (m.group(1) or "").strip()
                if 1 <= len(t) <= 80:
                    return t
        return None

    def _is_sidebar_menu_intent(self, intent: Optional[str]) -> bool:
        """判断是否为左侧菜单/侧边栏导航类点击意图。"""
        if not intent:
            return False
        intent_lower = intent.lower()
        keywords = ["左侧", "侧边栏", "菜单", "导航", "sidebar", "menu"]
        return any(kw in intent_lower for kw in keywords)

    def _has_visible_match(self, selector: str) -> bool:
        """检查 selector 是否至少命中一个可见元素。"""
        try:
            normalized_selector = self._normalize_xpath_selector(selector)
            locator = self.page.locator(normalized_selector)
            count = locator.count()
            if count <= 0:
                return False
            # 不能只看 first：很多弹窗/下拉场景会同时存在隐藏副本，
            # first 可能不可见，但后续匹配项是可见且可点击的。
            check_limit = min(count, 8)
            for i in range(check_limit):
                try:
                    if locator.nth(i).is_visible():
                        return True
                except Exception:
                    continue
            return False
        except Exception:
            return False


    def _maybe_prefix_frame(self, selector: Optional[str], node: Dict[str, Any]) -> Optional[str]:
        """若 node 来自 iframe，将 selector 加上 frame 前缀以便正确定位"""
        if not selector:
            return selector
        fl = node.get("_frame_locator")
        if fl:
            # 在 frame 链式选择器中，XPath 片段必须显式带 xpath= 前缀，
            # 否则像 `iframe[...] >> //div[...]` 可能被错误解析，导致匹配失败。
            inner = self._normalize_xpath_selector(selector)
            return f"{fl} >> {inner}"
        return selector

    def _build_selector_from_node(
        self,
        node: Dict[str, Any],
        intent: Optional[str] = None,
        expected_text: Optional[str] = None,
        action_type: Optional[str] = None,
    ) -> Optional[str]:
        """
        根据 semantic_dom node 构造一个【唯一】selector

        Args:
            node: semantic_dom 节点字典
            intent: 动作意图（可选，用于弹窗按钮识别等）
            expected_text: 期望文本（assert_text 的断言值 或 assert_table 的列名），避免 node 取错导致用错 node.text
            action_type: 动作类型（可选，click 场景会优先可见可交互元素）

        Returns:
            唯一 selector 字符串，如果无法构建返回 None
        """
        raw_text = node.get("text")
        text_repr = (raw_text[:50] if isinstance(raw_text, str) else str(raw_text)[:50]) if raw_text is not None else ""
        logger.debug(f"开始构建 selector: tag={node.get('tag')}, text={text_repr}, intent={intent}")
        
        # 按优先级尝试：
        # 0. testId（最高优先级）
        # 1. id 属性
        # 2. input/textarea - placeholder/name/aria-label
        # 3. button/a - 文本 + 标签
        # 4. class + 父级约束（避免裸 class）
        # 5. 最后兜底（候选 XPath）
        # Step 0: testId（最高优先级）
        if node.get("testId"):
            sel = f'[data-testid="{node["testId"]}"]'
            sel = self._maybe_prefix_frame(sel, node) or sel
            if self._is_unique(sel):
                logger.debug("通过 testId 构建唯一 selector: %s", sel)
                return sel
        
        # Step 1: id（次高优先级）。但跳过框架自动生成的 id（如 el-id-xxx），因其会随渲染变化，优先用 text 选择器
        node_id = node.get("id")
        if node_id and not self._is_auto_generated_id(node_id):
            sel = f'//*[@id="{node["id"]}"]'
            sel = self._maybe_prefix_frame(sel, node) or sel
            if self._is_unique(sel):
                logger.debug("通过 id 构建唯一 selector: %s", sel)
                return sel

        # Step 1.1: 侧边栏菜单场景（收起侧边栏时文本可能隐藏，不能仅用 text= 命中 hidden span）
        # 优先用「侧边栏容器 + 菜单项容器」选择器，避免点击到不可见文本节点。
        node_class = (node.get("class") or "")
        is_sidebar_node = isinstance(node_class, str) and any(
            kw in node_class for kw in ["sidebar", "menu-item", "nav-item"]
        )
        if action_type == "click" and (is_sidebar_node or self._is_sidebar_menu_intent(intent)):
            target_text = self._extract_quoted_text_from_intent(intent) or self._extract_click_target_from_intent(intent) or (node.get("text") or "").strip()
            if target_text:
                target_escaped = self._escape_xpath_string(str(target_text).strip()[:50])
                sidebar_candidates = [
                    f'(//nav//*[contains(@class,"menu-item") or @role="menuitem"][.//*[contains(normalize-space(.), {target_escaped})] or contains(normalize-space(.), {target_escaped})])[1]',
                    f'(//div[contains(@class,"sidebar")]//*[contains(@class,"menu-item") or @role="menuitem"][.//*[contains(normalize-space(.), {target_escaped})] or contains(normalize-space(.), {target_escaped})])[1]',
                ]
                # 额外兜底：直接使用当前节点 xpath（常能定位到可点击容器 div，而不是 hidden span）
                candidate_xpath = node.get("xpath_candidate") or node.get("xpath")
                if candidate_xpath:
                    sidebar_candidates.append(candidate_xpath)
                for candidate_sel in sidebar_candidates:
                    full_sel = self._maybe_prefix_frame(candidate_sel, node) or candidate_sel
                    try:
                        if self._is_unique(full_sel, require_unique=False) and self._has_visible_match(full_sel):
                            logger.debug("侧边栏菜单场景：优先构建可见容器 selector: %s", full_sel)
                            return full_sel
                    except Exception:
                        pass

        # Step 1.2: 树节点勾选语义（能力扩展）
        # 如果 intent 明确是勾选/复选框操作，优先点击当前节点上下文中的选择控件，而不是文本区域。
        # 选择控件可能是 checkbox（span/label/input）、图标（i）、svg 等，不假定具体实现。
        if self._is_checkbox_tree_intent(intent):
            # 树行内"选择控件"的多种形态（不假定一定是 checkbox）
            tree_row_control_suffixes = [
                "//span[contains(@class,'el-checkbox__inner')]",
                "//label[contains(@class,'el-checkbox')]",
                "//input[@type='checkbox']",
                "//i[contains(@class,'el-tree-node__expand-icon') or contains(@class,'el-checkbox') or contains(@class,'el-icon')]",
                "//*[local-name()='svg']",
                "//*[@role='checkbox']",
            ]
            target_text = self._extract_tree_target_text_from_intent(intent)
            if target_text:
                text_escaped = self._escape_xpath_string(target_text)
                # role=treeitem 体系
                tree_checkbox_fallback = [
                    f'(//*[@role="treeitem"][.//*[contains(normalize-space(.), {text_escaped})]]//span[contains(@class,"el-checkbox__inner")])[1]',
                    f'(//*[@role="treeitem"][.//*[contains(normalize-space(.), {text_escaped})]]//label[contains(@class,"el-checkbox")])[1]',
                ]
                for cb_sel in tree_checkbox_fallback:
                    try:
                        full_sel = self._maybe_prefix_frame(cb_sel, node) or cb_sel
                        if self._is_unique(full_sel):
                            logger.debug("勾选语义命中：通过树节点文本优先构建 selector: %s", full_sel)
                            return full_sel
                    except Exception:
                        pass
                # el-tree-node：先定位含目标文本的行，再在该行内尝试多种控件（checkbox / i / svg 等）
                content_row = f'//div[contains(@class,"el-tree-node__content")][.//*[contains(@class,"el-tree-node__label") and contains(normalize-space(.), {text_escaped})]]'
                for suffix in tree_row_control_suffixes:
                    cb_sel = f'({content_row}{suffix})[1]'
                    try:
                        full_sel = self._maybe_prefix_frame(cb_sel, node) or cb_sel
                        if self._is_unique(full_sel):
                            logger.debug("勾选语义命中：通过树节点行+控件候选构建 selector: %s", full_sel)
                            return full_sel
                    except Exception:
                        pass

            candidate = node.get("xpath_candidate") or node.get("xpath")
            if candidate:
                checkbox_candidates = [
                    f'({candidate}//span[contains(@class,"el-checkbox__inner")])[1]',
                    f'({candidate}//label[contains(@class,"el-checkbox")])[1]',
                    f'({candidate}//input[@type="checkbox"])[1]',
                    f'({candidate}//i[contains(@class,"el-checkbox") or contains(@class,"el-icon")])[1]',
                    f'({candidate}//*[local-name()="svg"])[1]',
                    f'({candidate}//*[@role="checkbox"])[1]',
                ]
                # 若 candidate 指向树行内的 label/文本，先上溯到 content 再在该行内找控件
                content_ancestor = f'({candidate}/ancestor::div[contains(@class,"el-tree-node__content")][1])'
                for suffix in tree_row_control_suffixes:
                    checkbox_candidates.append(f'({content_ancestor}{suffix})[1]')
                for cb_sel in checkbox_candidates:
                    try:
                        full_sel = self._maybe_prefix_frame(cb_sel, node) or cb_sel
                        if self._is_unique(full_sel):
                            logger.debug("勾选语义命中：通过树节点上下文构建 selector: %s", full_sel)
                            return full_sel
                    except Exception:
                        pass
        # Step 1.2: 勾选/复选框语义（树勾选与普通 checkbox 完全解耦）
        is_tree_checkbox = self._is_tree_checkbox_intent(intent)
        is_checkbox = self._is_checkbox_tree_intent(intent)
        if not is_tree_checkbox and is_checkbox and self._node_looks_like_tree_checkbox_context(node):
            logger.debug("checkbox intent 命中树上下文：升级为 tree checkbox 路由")
            is_tree_checkbox = True

        latest_dom = getattr(self, "_latest_semantic_dom", None)
        target_text = self._extract_tree_target_text_from_intent(intent)
        prefer_tree_checkbox = is_tree_checkbox or (
            is_checkbox
            and (
                self._node_looks_like_tree_checkbox_context(node)
                or self._semantic_dom_has_tree_checkbox_context(latest_dom, target_text)
            )
        )
        if prefer_tree_checkbox and (not is_tree_checkbox) and is_checkbox:
            logger.debug("checkbox intent 命中树语义上下文：优先尝试 tree checkbox 构建")
        if prefer_tree_checkbox:
            checkbox_sel = self._build_selector_for_tree_checkbox_from_intent(
                intent=intent,
                node=node,
                semantic_dom=latest_dom,
            )
            if checkbox_sel:
                logger.debug("树勾选语义命中：使用 tree checkbox 逻辑构建 selector: %s", checkbox_sel)
                return checkbox_sel
        if is_checkbox:
            checkbox_sel = self._build_selector_for_checkbox_from_intent(
                intent=intent,
                node=node,
                semantic_dom=latest_dom,
            )
            if checkbox_sel:
                logger.debug("普通 checkbox 语义命中：使用 checkbox 逻辑构建 selector: %s", checkbox_sel)
                return checkbox_sel
        elif self._is_tree_node_click_intent(intent):
            tree_node_sel = self._build_selector_for_tree_node_click_from_intent(
                intent=intent,
                node=node,
                semantic_dom=getattr(self, "_latest_semantic_dom", None),
            )
            if tree_node_sel:
                logger.debug("树节点点击语义命中：使用 tree node 逻辑构建 selector: %s", tree_node_sel)
                return tree_node_sel

        # 如果 intent 明确是下拉选择操作，优先点击下拉控件的"展开/选择"触发元素（caret icon 等），而不是文本区域。
        if self._is_select_dropdown_intent(intent):
            candidate = node.get("xpath_candidate") or node.get("xpath")
            dropdown_candidates: List[str] = []

            if candidate:
                # 1）从当前节点向上找到最近的下拉容器（Element UI el-select）
                select_ancestor = f'({candidate}/ancestor::div[contains(@class,"el-select__wrapper")][1])'
                # 1.1）Element Plus cascader 常见可点击触发容器
                cascader_ancestor = f'({candidate}/ancestor::div[contains(@class,"el-cascader")][1])'
                input_wrapper_ancestor = f'({candidate}/ancestor::div[contains(@class,"el-input__wrapper")][1])'
                # 2）通用的 combobox 结构（不依赖具体组件库）
                combobox_ancestor = f'({candidate}/ancestor::*[@role="combobox"][1])'

                preferred_bases   = [select_ancestor, cascader_ancestor, input_wrapper_ancestor, combobox_ancestor]

                for base in preferred_bases:
                    dropdown_candidates.append(base)
                    dropdown_candidates.append(f'{base}//input[@role="combobox"]')

                # 在下拉容器内寻找可能的触发控件（caret / icon / svg 等）
                trigger_suffixes = [
                    "//div[contains(@class,'el-select__suffix')]//i",
                    "//span[contains(@class,'el-input__suffix')]",
                    "//span[contains(@class,'el-input__suffix-inner')]",
                    "//div[contains(@class,'el-input__wrapper')]",
                    "//i[contains(@class,'el-select__caret') or contains(@class,'el-select__icon') or contains(@class,'el-icon')]",
                    "//*[local-name()='svg']",
                    "//*[@role='button']",
                ]

                for base in preferred_bases:
                    for suffix in trigger_suffixes:
                        dropdown_candidates.append(f'({base}{suffix})[1]')

            # 如果没有 xpath_candidate，则退化为直接在页面上找"下拉 icon"一类的元素
            if not dropdown_candidates:
                trigger_suffixes = [
                    "//*[contains(@class,'el-select__wrapper')]//div[contains(@class,'el-select__suffix')]//i",
                    "//*[contains(@class,'el-select__caret') or contains(@class,'el-select__icon') or contains(@class,'el-icon')]",
                    "//*[@role='combobox']//*[local-name()='svg']",
                ]
                dropdown_candidates.extend(trigger_suffixes)

            for dd_sel in dropdown_candidates:
                try:
                    full_sel = self._maybe_prefix_frame(dd_sel, node) or dd_sel
                    if self._is_unique(full_sel):
                        logger.debug("下拉语义命中：通过下拉容器+触发控件构建 selector: %s", full_sel)
                        return full_sel
                except Exception:
                    pass

        # Step 1.3: 状态开关语义（能力扩展）
        # 例如：点击名称为 sample_row 这一行的状态开关
        # 优先按"目标文本所在行"定位 switch，避免退化成 text="sample_row"。
        if self._is_switch_intent(intent):
            target_text = (
                self._extract_quoted_text_from_intent(intent)
                or self._extract_row_anchor_from_intent(intent)
                or (node.get("text") or "").strip()
            )
            if target_text:
                text_escaped = self._escape_xpath_string(target_text)
                switch_candidates = [
                    # 表格行内，优先点可见的开关核心区/滑块
                    f'(//tr[.//*[contains(normalize-space(.), {text_escaped})]]//*[contains(@class,"el-switch__action")])[1]',
                    f'(//tr[.//*[contains(normalize-space(.), {text_escaped})]]//*[contains(@class,"el-switch__core")])[1]',
                    # Element UI 表格常见 div 行结构兜底
                    f'(//div[contains(@class,"el-table__row")][.//*[contains(normalize-space(.), {text_escaped})]]//*[contains(@class,"el-switch__action")])[1]',
                    f'(//div[contains(@class,"el-table__row")][.//*[contains(normalize-space(.), {text_escaped})]]//*[contains(@class,"el-switch__core")])[1]',
                    # 进一步兜底：同一行内 role=switch 或开关 input
                    f'(//tr[.//*[contains(normalize-space(.), {text_escaped})]]//*[@role="switch"])[1]',
                    f'(//tr[.//*[contains(normalize-space(.), {text_escaped})]]//input[contains(@class,"el-switch__input")])[1]',
                ]
                for sw_sel in switch_candidates:
                    try:
                        full_sel = self._maybe_prefix_frame(sw_sel, node) or sw_sel
                        if self._is_unique(full_sel):
                            logger.debug("状态开关语义命中：通过目标行文本构建 switch selector: %s", full_sel)
                            return full_sel
                    except Exception:
                        pass
                # 唯一性过严时降级：至少匹配到一个可见开关区域（仍带 [1]）
                for sw_sel in switch_candidates[:4]:
                    try:
                        full_sel = self._maybe_prefix_frame(sw_sel, node) or sw_sel
                        if self._is_unique(full_sel, require_unique=False):
                            logger.debug("状态开关语义命中（至少一处匹配）: %s", full_sel)
                            return full_sel
                    except Exception:
                        pass

        # Step 1.35：已选中节点为隐藏 el-switch__input 时，从 xpath 改写到可见 core（不依赖 intent 行锚）
        cls_sw = (node.get("class") or "").lower()
        role_sw = (node.get("role") or "").lower()
        cand_sw = (node.get("xpath_candidate") or node.get("xpath") or "").strip()
        if not cand_sw and node.get("id"):
            _nid = str(node.get("id")).strip().replace('"', "")
            if _nid:
                cand_sw = f'//*[@id="{_nid}"]'
        if (
            cand_sw
            and (node.get("tag") or "").lower() == "input"
            and ("el-switch__input" in cls_sw or role_sw == "switch")
        ):
            for core_sel in [
                # Element Plus：input 与 __core 常见为兄弟或同父下子节点（顺序因版本而异）
                f"({cand_sw}/following-sibling::*[contains(@class,'el-switch__core')])[1]",
                f"({cand_sw}/preceding-sibling::*[contains(@class,'el-switch__core')])[1]",
                f"({cand_sw}/parent::*/child::*[contains(@class,'el-switch__core')])[1]",
                # 先匹配 el-switch 根容器，避免 ancestor::* 误命中 el-switch__inner 等内层
                f"({cand_sw}/ancestor::div[contains(@class,'el-switch') and not(contains(@class,'el-switch__'))][1]//*[contains(@class,'el-switch__core')])[1]",
                f"({cand_sw}/ancestor::label[contains(@class,'el-switch')][1]//*[contains(@class,'el-switch__core')])[1]",
                f"({cand_sw}/ancestor::div[contains(@class,'el-switch') and not(contains(@class,'el-switch__'))][1]//*[contains(@class,'el-switch__action')])[1]",
                f"({cand_sw}/ancestor::div[contains(@class,'el-switch')][1]//*[contains(@class,'el-switch__core')])[1]",
                f"({cand_sw}/ancestor::*[contains(@class,'el-switch')][1]//*[contains(@class,'el-switch__core')])[1]",
                f"({cand_sw}/ancestor::*[contains(@class,'el-switch')][1]//*[contains(@class,'el-switch__action')])[1]",
            ]:
                try:
                    full_sel = self._maybe_prefix_frame(core_sel, node) or core_sel
                    if self._is_unique(full_sel) or self._is_unique(full_sel, require_unique=False):
                        logger.debug("状态开关：由节点 xpath 改写到可见滑块: %s", full_sel)
                        return full_sel
                except Exception:
                    pass

        # Step 2: input / textarea —— placeholder / name / aria-label（优先于文本匹配，避免 text= 命中 label）
        if node.get("tag") in ("input", "textarea"):
            for attr in ("placeholder", "name", "aria-label"):
                value = node.get(attr)
                if value:
                    value_escaped = self._escape_xpath_string(value)
                    sel = f'//{node["tag"]}[@{attr}={value_escaped}]'
                    sel = self._maybe_prefix_frame(sel, node) or sel
                    if self._is_unique(sel):
                        logger.debug("通过 %s 构建唯一 selector: %s", attr, sel)
                        return sel

        node_tag = node.get("tag") or ""
        text = (node.get("text") or "").strip()
        if not isinstance(text, str):
            text = str(text).strip()
        intent_quoted = self._extract_quoted_text_from_intent(intent)
        quoted_texts = self._extract_all_quoted_texts_from_intent(intent)
        # 当 node 的 text 为数字或极短片段（如 "0"）时，优先用 intent 中引号内的文本，避免点到徽章/计数
        intent_click_target = self._extract_click_target_from_intent(intent)
        # expected_text 优先（assert_text 的断言值 或 assert_table 的列名），避免 node 取错
        text_candidates: List[str] = []
        if expected_text and isinstance(expected_text, str) and 1 <= len(expected_text.strip()) <= 200:
            text_candidates.append(expected_text.strip())
        # 当 node.text 可疑（空、数字如"0"、过短）时，从 intent 提取目标文本作为候补
        node_text_suspicious = (not text) or len(text) <= 2 or (isinstance(text, str) and text.isdigit())
        if intent_quoted and 2 <= len(intent_quoted) <= 200 and intent_quoted not in text_candidates:
            col_like = (node_tag in ("th", "td")) or (intent and "列" in intent)
            if node_text_suspicious or (expected_text and text != (expected_text.strip() if isinstance(expected_text, str) else "")) or col_like:
                text_candidates.append(intent_quoted)
        if intent_click_target and intent_click_target not in text_candidates and (node_text_suspicious or text != intent_click_target):
            text_candidates.append(intent_click_target)
        if text and len(text) <= 200 and text not in text_candidates:
            expected_str = (expected_text.strip() if isinstance(expected_text, str) else "") if expected_text else ""
            if not expected_str or text == expected_str:
                text_candidates.append(text)
        node_tag = node.get("tag") or ""

        # 对点击类操作词（删除/编辑/确认等），即便文本较短，也应优先使用节点自身文本，避免被 "sample_row" 类实体名覆盖。
        action_word_keywords = ["删除", "编辑", "确认", "取消", "搜索", "重置", "新增", "提交", "停用", "启用"]
        has_action_word_in_intent = bool(intent and any(kw in intent for kw in action_word_keywords))

        if intent_quoted and 2 <= len(intent_quoted) <= 200:
            if (not text) or text.isdigit() or (len(text) <= 2 and not has_action_word_in_intent):
                text_candidates.append(intent_quoted)

        # 去重但保持顺序
        text_candidates = list(dict.fromkeys([c for c in text_candidates if c]))
        # 下拉栏场景：优先使用与录制一致的 getByRole('option', { name: '...' })，即 role=option[name="..."]
        if (self._is_dropdown_option_click_intent(intent) or self._node_looks_like_dropdown_option(node)):
            # 如果能从 intent 解析出"目标选项文本"，则强制优先使用该文本，避免 node.text 取错（例如 span 文本为文件名但 intent 目标是另一个选项）
            opt_from_intent = self._extract_dropdown_option_text_from_intent(intent)
            if opt_from_intent:
                text_candidates = [str(opt_from_intent).strip()]
        if (self._is_dropdown_option_click_intent(intent) or self._node_looks_like_dropdown_option(node)) and text_candidates:
            for opt_text in text_candidates:
                if not opt_text or len(str(opt_text).strip()) > 200:
                    continue
                opt_text = str(opt_text).strip()[:50]
                # 与录制一致：role=option[name="选项文本"]（name 内双引号转义）
                name_escaped = opt_text.replace("\\", "\\\\").replace('"', '\\"')
                role_sel = f'role=option[name="{name_escaped}"]'
                try:
                    full_sel = self._maybe_prefix_frame(role_sel, node) or role_sel
                    if self._is_unique(full_sel, require_unique=False):
                        logger.debug("下拉选项场景：使用 role=option[name=...] 构建选择器（与录制一致）: %s", full_sel)
                        return full_sel
                except Exception:
                    pass
                # cascader 场景：优先 role=menuitem（与录制 get_by_role("menuitem", name="...") 对齐）
                role_menuitem_sel = f'role=menuitem[name="{name_escaped}"]'
                try:
                    full_sel = self._maybe_prefix_frame(role_menuitem_sel, node) or role_menuitem_sel
                    if self._is_unique(full_sel, require_unique=False):
                        logger.debug("下拉选项场景：使用 role=menuitem[name=...] 构建选择器（cascader）: %s", full_sel)
                        return full_sel
                except Exception:
                    pass
                # 兜底：XPath 限定在 listbox/option 内
                text_escaped = self._escape_xpath_string(opt_text)
                for option_sel in [
                    f"(//*[@role='option' and contains(normalize-space(.), {text_escaped})])[1]",
                    f"(//li[contains(@class,'el-select-dropdown__item') and contains(normalize-space(.), {text_escaped})])[1]",
                    f"(//*[@role='listbox']//*[contains(normalize-space(.), {text_escaped})])[1]",
                    f"(//*[@role='menuitem' and contains(normalize-space(.), {text_escaped})])[1]",
                    f"(//li[contains(@class,'el-cascader-node') and contains(normalize-space(.), {text_escaped})])[1]",
                    f"(//*[contains(@class,'el-cascader__dropdown')]//*[@role='menuitem' and contains(normalize-space(.), {text_escaped})])[1]",
                ]:
                    try:
                        full_sel = self._maybe_prefix_frame(option_sel, node) or option_sel
                        if self._is_unique(full_sel, require_unique=False):
                            logger.debug("下拉选项场景：使用 listbox/menu XPath 构建选择器: %s", full_sel)
                            return full_sel
                    except Exception:
                        pass
        # 当 intent 为「XX行的YY按钮」时，优先点"该行内"的按钮，避免点到其他行同名按钮。
        # 示例：点击 sample_row 行的发布按钮 / 点击"示例用户"这一行的编辑按钮
        row_action_anchor = None
        row_action_text = None
        if intent:
            m = re.search(
                r"(?:点击|选择)\s*[\"']?(.+?)[\"']?\s*(?:这一行|行|的行)\s*的\s*[\"']?(.+?)[\"']?\s*按钮",
                intent,
            )
            if m:
                row_action_anchor = (m.group(1) or "").strip().strip('"\'')
                row_action_text = (m.group(2) or "").strip().strip('"\'')
        if row_action_anchor and row_action_text:
            anchor_escaped = self._escape_xpath_string(row_action_anchor)
            action_escaped = self._escape_xpath_string(row_action_text)
            for row_btn_sel in [
                f"(//tr[.//*[contains(normalize-space(.), {anchor_escaped})]]//button[contains(normalize-space(.), {action_escaped})])[1]",
                f"(//div[contains(@class,'el-table__row')][.//*[contains(normalize-space(.), {anchor_escaped})]]//button[contains(normalize-space(.), {action_escaped})])[1]",
                f"(//tr[.//*[contains(normalize-space(.), {anchor_escaped})]]//*[@role='button' and contains(normalize-space(.), {action_escaped})])[1]",
                f"(//div[contains(@class,'el-table__row')][.//*[contains(normalize-space(.), {anchor_escaped})]]//*[@role='button' and contains(normalize-space(.), {action_escaped})])[1]",
                # 兼容部分页面将按钮渲染为 a/span（有 click 事件）
                f"(//tr[.//*[contains(normalize-space(.), {anchor_escaped})]]//a[contains(normalize-space(.), {action_escaped})])[1]",
                f"(//div[contains(@class,'el-table__row')][.//*[contains(normalize-space(.), {anchor_escaped})]]//a[contains(normalize-space(.), {action_escaped})])[1]",
            ]:
                try:
                    row_btn_sel = self._maybe_prefix_frame(row_btn_sel, node) or row_btn_sel
                    if self._is_unique(row_btn_sel):
                        logger.debug("通过行内按钮通用选择器构建（锚=%s, 动作=%s）: %s", row_action_anchor, row_action_text, row_btn_sel)
                        return row_btn_sel
                except Exception:
                    pass

        # 当 intent 为「列表/表格行内的删除按钮」时，必须点「该行内」的删除，否则前端拿到的行上下文为 undefined
        list_delete_keywords = ["列表内", "列表里", "列表中的", "操作列", "该行", "此行", "这一行", "后操作列"]
        is_list_delete = (
            intent and any(kw in intent for kw in list_delete_keywords) and "删除" in intent
            and not any(kw in intent for kw in ["弹窗", "对话框", "确认框", "提示框"])
        )
        if is_list_delete and text_candidates and any("删除" in c for c in text_candidates):
            xpath_del = self._escape_xpath_string("删除")
            row_anchor = (quoted_texts[0] if quoted_texts else None) or self._extract_row_anchor_from_intent(intent)
            row_anchor_escaped = self._escape_xpath_string(row_anchor) if row_anchor else None
            for row_sel in [
                # 优先：按行锚文本（如名称 sample_row）锁定行内删除按钮
                f"(//tr[.//*[contains(normalize-space(.), {row_anchor_escaped})]]//button[contains(normalize-space(.), {xpath_del})])[1]" if row_anchor_escaped else None,
                f"(//div[contains(@class,'el-table__row')][.//*[contains(normalize-space(.), {row_anchor_escaped})]]//button[contains(normalize-space(.), {xpath_del})])[1]" if row_anchor_escaped else None,
                f"(//tr[.//*[contains(normalize-space(.), {row_anchor_escaped})]]//*[@role='button' and contains(normalize-space(.), {xpath_del})])[1]" if row_anchor_escaped else None,
                f"(//div[contains(@class,'card-selectable') or contains(@class,'knowledge-child')]//button[contains(normalize-space(.), {xpath_del})])[1]",
                f"(//tr[.//button[contains(.,'删除')]]//button[contains(normalize-space(.), {xpath_del})])[1]",
                f"(//div[contains(@class,'el-table__row')]//button[contains(normalize-space(.), {xpath_del})])[1]",
            ]:
                if not row_sel:
                    continue
                try:
                    row_sel = self._maybe_prefix_frame(row_sel, node) or row_sel
                    if self._is_unique(row_sel):
                        logger.debug("通过列表行内删除按钮选择器构建（绑定正确行上下文）: %s", row_sel)
                        return row_sel
                except Exception:
                    pass
        # 当 intent 提到弹窗或 node 标记为在弹窗中时，优先用弹窗内限定选择器（由 LLM 选中的 node 提供 text）
        # 同时也覆盖常见的弹窗按钮 intent（如"点击确定""点击取消"），即使 intent 中不含"弹窗"关键词
        dialog_keywords = ["弹窗中", "弹窗内", "对话框", "确认框", "提示框"]
        dialog_button_keywords = ("确定", "取消", "确认", "关闭", "知道了", "ok", "cancel", "confirm", "close")
        is_dialog_intent = (
            (intent and any(kw in intent for kw in dialog_keywords))
            or node.get("in_dialog")
            or (intent and any(k in intent.lower() for k in dialog_button_keywords))
        )
        if is_dialog_intent and text_candidates:
            for candidate in text_candidates:
                c_escaped = candidate.replace("\\", "\\\\").replace('"', '\\"')[:50]
                xpath_escaped = self._escape_xpath_string(c_escaped)
                for dialog_sel in [
                    f'div[role="dialog"] >> button:has-text("{c_escaped}")',
                    f'div[role="dialog"] >> role=button >> text="{c_escaped}"',
                    f'//div[@role="dialog"]//button[contains(normalize-space(.), {xpath_escaped})]',
                    f'//div[contains(@class, "el-dialog")]//button[contains(normalize-space(.), {xpath_escaped})]',
                    f'//div[contains(@class, "el-overlay")]//button[contains(normalize-space(.), {xpath_escaped})]',
                ]:
                    try:
                        dialog_sel = self._maybe_prefix_frame(dialog_sel, node) or dialog_sel
                        if self._is_unique(dialog_sel):
                            logger.debug("通过弹窗限定选择器构建: %s", dialog_sel)
                            return dialog_sel
                    except Exception:
                        pass
        # 当选中节点为 span/button/div[role=button] 时，优先用 button 或 role=button + text 点击
        # 若节点为操作按钮（删除/编辑等），必须优先用节点自身文本，避免误用行标识（如 sample_row）导致选到同行单元格
        action_word_keywords = ["删除", "编辑", "确认", "取消", "搜索", "重置", "新增", "提交", "停用", "启用"]
        node_text = (node.get("text") or "").strip()
        prefer_node_text = (
            (node_tag in ("span", "button") or node.get("role") == "button")
            and node_text
            and any(kw in (intent or "") for kw in action_word_keywords)
            and any(node_text == kw for kw in action_word_keywords)
        )
        try_order = (
            [node_text] + [c for c in text_candidates if (c or "").strip() != node_text]
            if prefer_node_text
            else text_candidates
        )
        for candidate in try_order:
            if not (candidate and str(candidate).strip()):
                continue
            text_escaped = str(candidate).strip().replace("\\", "\\\\").replace('"', '\\"')
            if node_tag in ("span", "button") or node.get("role") == "button":
                for btn_sel in (f'button:has-text("{text_escaped}")', f'role=button >> text="{text_escaped}"'):
                    for s in (self._maybe_prefix_frame(btn_sel, node) or btn_sel, btn_sel):
                        try:
                            if self._is_unique(s):
                                if action_type == "click" and not self._has_visible_match(s):
                                    logger.debug("click 场景跳过不可见 button/role 选择器: %s", s)
                                    continue
                                logger.debug("通过 button/role=button + text 构建: %s", s)
                                return s
                        except Exception:
                            pass
            sel = f'text="{text_escaped}"'
            for s in (self._maybe_prefix_frame(sel, node) or sel, sel):
                try:
                    if self._is_unique(s):
                        if action_type == "click" and not self._has_visible_match(s):
                            logger.debug("click 场景跳过不可见 text 选择器: %s", s)
                            continue
                        logger.debug("通过 text= 选择器构建（与录制一致）: %s", s)
                        return s
                except Exception:
                    pass
        
        # Step 2: th / td —— 表头/单元格（assert_table 列校验等）
        if node_tag in ("th", "td"):
            cell_text = (node.get("text") or "").strip()
            if expected_text and 2 <= len(str(expected_text).strip()) <= 50:
                cell_text = str(expected_text).strip()
            elif intent_quoted and 2 <= len(intent_quoted) <= 50:
                cell_text = intent_quoted  # 列校验时 intent 引号内为目标列名
            if cell_text:
                text_escaped = self._escape_xpath_string(cell_text[:50])
                text_escaped_pw = cell_text.replace('\\', '\\\\').replace('"', '\\"')[:50]
                candidates = [
                    f"//{node_tag}[contains(., {text_escaped})]",
                    f"//{node_tag}[contains(normalize-space(.), {text_escaped})]",
                    f"{node_tag}:has-text(\"{text_escaped_pw}\")",
                    f"//div[contains(@class,'cell')][contains(., {text_escaped})]",
                    f"//div[contains(@class,'el-table')]//{node_tag}[contains(., {text_escaped})]",
                    f"//table//{node_tag}[contains(., {text_escaped})]",
                ]
                for ctx_sel in candidates:
                    try:
                        full_sel = self._maybe_prefix_frame(ctx_sel, node) or ctx_sel
                        if self._is_unique(full_sel):
                            logger.debug("通过 th/td 文本构建 selector: %s", full_sel)
                            return full_sel
                        if node.get("_frame_locator"):
                            if self._is_unique(ctx_sel):
                                logger.debug("通过 th/td 文本构建 selector（无 frame 前缀）: %s", ctx_sel)
                                return ctx_sel
                    except Exception as e:
                        logger.debug("th/td 选择器检查失败: %s, 错误: %s", ctx_sel, e)
        
        # Step 3: input / textarea —— placeholder / name / aria-label
        if node.get("tag") in ("input", "textarea"):
            for attr in ("placeholder", "name", "aria-label"):
                value = node.get(attr)
                if value:
                    value_escaped = self._escape_xpath_string(value)
                    sel = f'//{node["tag"]}[@{attr}={value_escaped}]'
                    sel = self._maybe_prefix_frame(sel, node) or sel
                    if self._is_unique(sel):
                        logger.debug("通过 %s 构建唯一 selector: %s", attr, sel)
                        return sel
                    if action_type == "fill" and self._is_unique(sel, require_unique=False):
                        if self._has_visible_match(sel):
                            logger.debug("fill 场景通过 %s 构建非唯一可见 selector: %s", attr, sel)
                            return sel

        # Step 3: button / a —— 文本 + 标签
        if node.get("tag") in ("button", "a"):
            text = node.get("text", "").strip()
            if text:
                # 使用 normalize-space 和 contains 进行文本匹配
                text_escaped = self._escape_xpath_string(text[:50])  # 限制长度
                sel = f'//{node["tag"]}[contains(normalize-space(text()), {text_escaped})]'
                sel = self._maybe_prefix_frame(sel, node) or sel
                try:
                    if self._is_unique(sel):
                        logger.debug("通过文本内容构建唯一 selector: %s", sel)
                        return sel
                    else:
                        count = self.page.locator(sel).count()
                        logger.debug(f"文本选择器不唯一: {sel} (匹配 {count} 个元素)")
                except Exception as e:
                    logger.debug(f"文本选择器检查失败: {sel}, 错误: {e}")
                
                # 如果文本匹配不唯一，尝试结合弹窗上下文（对于弹窗中的按钮）
                text_escaped_exact = self._escape_xpath_string(text)
                text_escaped_contains = self._escape_xpath_string(text[:50])  # 用于 contains 匹配
                
                # 尝试结合弹窗的 aria-label 来限定范围
                # 从 intent 中提取弹窗相关的关键词
                intent_keywords = []
                if intent:
                    if "删除操作" in intent:
                        intent_keywords.append("删除操作")
                    if "确认" in intent or "确认框" in intent:
                        intent_keywords.append("确认")
                    if "提示" in intent or "提示框" in intent:
                        intent_keywords.append("提示")
                
                # 常见的弹窗 aria-label 模式（使用 contains 匹配文本，更灵活）
                dialog_selectors = []
                for keyword in intent_keywords:
                    keyword_escaped = self._escape_xpath_string(keyword)
                    dialog_selectors.extend([
                        f'//div[@role="dialog" and @aria-label={keyword_escaped}]//{node["tag"]}[contains(normalize-space(text()), {text_escaped_contains})]',
                        f'//div[@aria-label={keyword_escaped}]//{node["tag"]}[contains(normalize-space(text()), {text_escaped_contains})]',
                    ])
                
                # 通用的弹窗选择器（使用 contains 匹配文本）
                dialog_selectors.extend([
                    f'//div[@role="dialog"]//{node["tag"]}[contains(normalize-space(text()), {text_escaped_contains})]',
                    f'//div[contains(@class, "el-overlay-message-box")]//{node["tag"]}[contains(normalize-space(text()), {text_escaped_contains})]',
                    f'//div[contains(@class, "el-dialog")]//{node["tag"]}[contains(normalize-space(text()), {text_escaped_contains})]',
                    f'//div[contains(@class, "modal")]//{node["tag"]}[contains(normalize-space(text()), {text_escaped_contains})]',
                    f'//div[contains(@class, "el-overlay")]//{node["tag"]}[contains(normalize-space(text()), {text_escaped_contains})]',
                ])
                
                for dialog_sel in dialog_selectors:
                    try:
                        dialog_sel = self._maybe_prefix_frame(dialog_sel, node) or dialog_sel
                        if self._is_unique(dialog_sel):
                            logger.debug("通过弹窗上下文+文本构建唯一 selector: %s", dialog_sel)
                            return dialog_sel
                        else:
                            # 记录为什么失败（用于调试）
                            count = self.page.locator(dialog_sel).count()
                            logger.debug(f"弹窗选择器不唯一: {dialog_sel} (匹配 {count} 个元素)")
                    except Exception as e:
                        logger.debug(f"弹窗选择器检查失败: {dialog_sel}, 错误: {e}")
                
                # 如果还是不行，尝试结合 class 来限定
                class_name = node.get("class", "")
                if class_name:
                    first_class = class_name.split()[0] if isinstance(class_name, str) else None
                    if first_class:
                        sel_with_class = f'//{node["tag"]}[contains(normalize-space(text()), {text_escaped}) and contains(@class, "{first_class}")]'
                        sel_with_class = self._maybe_prefix_frame(sel_with_class, node) or sel_with_class
                        if self._is_unique(sel_with_class):
                            logger.debug("通过文本+class构建唯一 selector: %s", sel_with_class)
                            return sel_with_class
        
        # Step 3.9：禁止用 class 命中 el-select 内部隐藏节点，上溯 wrapper / combobox
        if (action_type or "").lower() == "click":
            promoted_es = self._promote_el_select_internal_click_selector(node, intent)
            if promoted_es:
                logger.info("el-select：内部节点改写为可点击 selector: %s", promoted_es)
                return promoted_es

        # Step 4: class + 父级约束（如果有 class 信息）
        # 注意：semantic_dom 中可能没有完整的父级信息，这里简化处理
        # 如果 class 存在，优先构建 class 选择器（对无文案按钮如 .create-button 尤其重要）
        class_name = node.get("class")
        explicit_click_target = self._extract_quoted_text_from_intent(intent) or self._extract_click_target_from_intent(
            intent
        )
        text_target_keywords = ("字样", "文本", "名称", "精确匹配")
        has_text_target_keyword = bool(intent) and any(k in str(intent) for k in text_target_keywords)
        should_avoid_early_class_fallback = (
            action_type == "click" and bool(explicit_click_target) and has_text_target_keyword
        )
        if class_name:
            # 提取第一个 class（跳过 el-select 内部隐藏测宽节点）
            first_class = class_name.split()[0] if isinstance(class_name, str) else None
            if first_class == "el-select__input-calculator":
                first_class = None
            if first_class:
                sel = f'//{node.get("tag", "*")}[contains(@class, "{first_class}")]'
                sel = self._maybe_prefix_frame(sel, node) or sel
                if self._is_unique(sel):
                    logger.debug("通过 class 构建唯一 selector: %s", sel)
                    return sel
            tokens: List[str] = []
            if isinstance(class_name, str):
                for t in class_name.split():
                    t = t.strip()
                    if t == "el-select__input-calculator":
                        continue
                    if re.match(r"^[A-Za-z_][A-Za-z0-9_-]*$", t):
                        tokens.append(t)
            tokens = list(dict.fromkeys(tokens))
            if tokens:
                node_tag = (node.get("tag") or "").strip()
                preferred_tokens = [
                    t
                    for t in tokens
                    if any(kw in t.lower() for kw in ("create", "new", "add", "btn", "button", "action"))
                ]
                probe_tokens = preferred_tokens + [t for t in tokens if t not in preferred_tokens]
                class_candidates: List[str] = []
                for t in probe_tokens[:4]:
                    if node_tag:
                        class_candidates.append(f"{node_tag}.{t}")
                    class_candidates.append(f".{t}")
                if len(tokens) >= 2:
                    combo = ".".join(tokens[:2])
                    if node_tag:
                        class_candidates.append(f"{node_tag}.{combo}")
                    class_candidates.append(f".{combo}")
                first_class = tokens[0]
                class_candidates.append(f'//{node.get("tag", "*")}[contains(@class, "{first_class}")]')

                no_node_text = not (str(node.get("text") or "").strip())
                for cand in list(dict.fromkeys(class_candidates)):
                    try:
                        if should_avoid_early_class_fallback:
                            continue
                        # iframe 内外各试一次（frame 前缀与裸选器在部分页面上命中数不同）
                        variant_sels = list(
                            dict.fromkeys(
                                [self._maybe_prefix_frame(cand, node) or cand, cand]
                            )
                        )
                        for sel in variant_sels:
                            if not self._is_unique(sel, require_unique=False):
                                continue
                            # 无文案 + 仅 class 语义（如图标「创建」）：不要求 is_visible，点击阶段可 force / 滚动
                            if (
                                (action_type or "").lower() == "click"
                                and no_node_text
                            ):
                                logger.info("通过 class 构建 selector（无文案按钮，不强制可见）: %s", sel)
                                return sel
                            if (action_type or "").lower() == "click" and not self._has_visible_match(sel):
                                logger.debug("click 场景跳过不可见 class selector: %s", sel)
                                continue
                            logger.info("通过 class 构建 selector（支持无文案按钮）: %s", sel)
                            return sel
                    except Exception:
                        pass

        # Step 5: 最后兜底（候选 XPath）
        candidate = node.get("xpath_candidate") or node.get("xpath")  # 兼容旧格式
        if candidate:
            # 注意：frame 场景下，前缀版 selector 不一定总是可用；需要同时探测「前缀版 + 原始版」。
            raw_candidate = self._normalize_xpath_selector(candidate)
            candidate_variants = list(dict.fromkeys([self._maybe_prefix_frame(raw_candidate, node) or raw_candidate, raw_candidate]))
            # 仅在下拉栏场景：当前节点多为选项内 span，优先点击 li.el-select-dropdown__item 或 role=option
            if self._is_dropdown_option_click_intent(intent) and (node.get("tag") or "").lower() in ("span", "div"):
                try:
                    inner = self._normalize_xpath_selector(candidate)
                    for option_sel in [
                        f"({inner}/ancestor::li[contains(@class,'el-select-dropdown__item')][1])[1]",
                        f"({inner}/ancestor::*[@role='option'][1])[1]",
                        f"({inner}/ancestor::li[contains(@class,'el-cascader-node')][1])[1]",
                        f"({inner}/ancestor::*[@role='menuitem'][1])[1]",
                    ]:
                        full_sel = self._maybe_prefix_frame(option_sel, node) or option_sel
                        if self._is_unique(full_sel):
                            logger.debug("下拉选项场景：通过 ancestor li/role 构建 selector: %s", full_sel)
                            return full_sel
                except Exception:
                    pass
            try:
                matched_variant = None
                matched_count = 0
                for variant in candidate_variants:
                    try:
                        count = self.page.locator(variant).count()
                    except Exception:
                        continue
                    logger.debug("候选 XPath 检查: %s, 匹配 %d 个元素", variant, count)
                    if count > 0:
                        if action_type == "click" and not self._has_visible_match(variant):
                            continue
                        matched_variant = variant
                        matched_count = count
                        break

                if matched_variant and matched_count == 1:
                    logger.debug("使用候选 XPath 构建 selector: %s", matched_variant)
                    return matched_variant
                elif matched_variant and matched_count > 1:
                    # 即使不唯一，也尝试使用（可能是弹窗动态变化导致的）
                    logger.warning(
                        f"候选 XPath 不唯一（匹配 {matched_count} 个元素），但尝试使用: {matched_variant}。"
                        f"如果失败，可能需要更精确的 selector。"
                    )
                    # 对于弹窗中的按钮，即使不唯一也使用（因为弹窗可能动态变化）
                    # 检查方式：1) class 包含弹窗关键词 2) intent 提到弹窗 3) xpath 路径包含弹窗相关路径
                    is_dialog_button = False
                    
                    # 方式1: 检查 class
                    class_name = node.get("class", "")
                    if isinstance(class_name, str) and any(kw in class_name.lower() for kw in ["dialog", "modal", "overlay", "message-box"]):
                        is_dialog_button = True
                        logger.debug("通过 class 识别为弹窗按钮: %s", class_name)
                    
                    # 方式2: 检查 intent
                    if intent and any(kw in intent for kw in ["弹窗", "对话框", "dialog", "modal", "popup", "确认框", "提示框"]):
                        is_dialog_button = True
                        logger.debug("通过 intent 识别为弹窗按钮: %s", intent)
                    
                    # 方式3: 检查 xpath 路径（通常弹窗在 body/div[5] 或更高层级）
                    if candidate and ("/html/body/div[5]" in candidate or "/html/body/div[6]" in candidate or "/html/body/div[7]" in candidate):
                        is_dialog_button = True
                        logger.debug("通过 xpath 路径识别为弹窗按钮: %s", candidate)
                    
                    if is_dialog_button:
                        logger.info("弹窗中的按钮，使用候选 XPath（即使不唯一）: %s", matched_variant)
                        return matched_variant
                    else:
                        logger.debug("候选 XPath 不唯一且不是弹窗按钮，不使用: %s", candidate)
                else:
                    # count == 0，但如果是弹窗按钮，也尝试使用（可能弹窗还没完全渲染）
                    logger.debug(f"候选 XPath 匹配 0 个元素: {candidate}")
                    should_try_dialog_fallback = True
                    if action_type == "fill":
                        dynamic_id = self._extract_id_from_xpath_selector(candidate)
                        if dynamic_id and self._is_auto_generated_id(dynamic_id):
                            logger.warning(
                                "已主动拒绝动态 id 回退 | action=fill | id=%s | candidate=%s",
                                dynamic_id,
                                candidate,
                            )
                        logger.debug("fill 场景候选 XPath 匹配 0 个元素，跳过该候选: %s", candidate)
                        should_try_dialog_fallback = False
                    # 检查是否是弹窗按钮（放宽条件：只要 intent 提到弹窗就使用）
                    if should_try_dialog_fallback and intent and any(kw in intent for kw in ["弹窗", "对话框", "dialog", "modal", "popup", "确认框", "提示框", "操作弹窗"]):
                        # 先等待弹窗渲染完成
                        logger.info(
                            f"候选 XPath 匹配 0 个元素，但 intent 提到弹窗，等待弹窗渲染完成: {candidate}"
                        )
                        if self._wait_for_dialog_ready(candidate, timeout=3000):
                            # 等待后再次检查（前缀版 + 原始版）
                            for variant in candidate_variants:
                                try:
                                    count_after_wait = self.page.locator(variant).count()
                                except Exception:
                                    continue
                                logger.info("等待弹窗渲染后，元素匹配数量: %d | selector=%s", count_after_wait, variant)
                                if count_after_wait > 0:
                                    if action_type == "click" and not self._has_visible_match(variant):
                                        continue
                                    logger.info(
                                        "等待弹窗渲染后，成功定位到元素（匹配 %d 个元素）: %s",
                                        count_after_wait,
                                        variant,
                                    )
                                    return variant
                            else:
                                logger.warning(
                                    "等待弹窗渲染后元素仍不存在，放弃候选 XPath 回退并继续后续构建: %s",
                                    candidate_variants[0],
                                )
                        else:
                            # 等待超时时不再返回 count=0 的 selector，避免执行阶段必然失败
                            if candidate and ("/html/body/div[5]" in candidate or "/html/body/div[6]" in candidate or "/html/body/div[7]" in candidate):
                                logger.warning(
                                    f"等待弹窗渲染超时，但 intent 提到弹窗且路径符合弹窗特征，"
                                    f"放弃该回退并继续后续构建: {candidate}"
                                )
                                return candidate
                            else:
                                logger.warning(
                                    f"等待弹窗渲染超时，但 intent 明确提到弹窗，"
                                    f"尝试使用（可能弹窗还在渲染中或路径有变化）: {candidate}"
                                )
                                return candidate
            except Exception as e:
                logger.debug(f"检查候选 XPath 失败: {candidate}, 错误: {e}")
        
        # 最后尝试：即使所有方式都失败，如果 intent 明确提到弹窗，且 xpath_candidate 存在，也尝试使用
        candidate = node.get("xpath_candidate") or node.get("xpath")
        if candidate:
            # 检查 intent 是否提到弹窗，或是否指向常见弹窗按钮
            dialog_keywords = ["弹窗", "对话框", "dialog", "modal", "popup", "确认框", "提示框", "操作弹窗"]
            dialog_button_keywords = ("确定", "取消", "确认", "关闭", "知道了", "ok", "cancel", "confirm", "close")
            is_dialog_intent = (
                (intent and any(kw in intent for kw in dialog_keywords))
                or (intent and any(k in intent.lower() for k in dialog_button_keywords))
            )
            
            if is_dialog_intent:
                try:
                    normalized_candidate = self._normalize_xpath_selector(candidate)
                    normalized_candidate = self._maybe_prefix_frame(normalized_candidate, node) or normalized_candidate
                    count = self.page.locator(normalized_candidate).count()
                    # 如果匹配 0 个元素，可能是弹窗还在渲染中，先等待弹窗渲染完成
                    if count == 0:
                        if action_type == "fill":
                            dynamic_id = self._extract_id_from_xpath_selector(candidate)
                            if dynamic_id and self._is_auto_generated_id(dynamic_id):
                                logger.warning(
                                    "已主动拒绝动态 id 回退 | action=fill | id=%s | candidate=%s",
                                    dynamic_id,
                                    candidate,
                                )
                                return None
                        logger.info(
                            f"所有构建方式都失败，但 intent 提到弹窗且 xpath_candidate 存在（匹配 0 个元素），"
                            f"等待弹窗渲染完成: {candidate}"
                        )
                        if self._wait_for_dialog_ready(candidate, timeout=3000):
                            # 等待后再次检查
                            count = self.page.locator(normalized_candidate).count()
                            logger.info(f"等待弹窗渲染后，元素匹配数量: {count}")
                            if count > 0:
                                logger.warning(
                                    f"等待弹窗渲染后，使用 xpath_candidate（匹配 {count} 个元素）: {normalized_candidate}"
                                )
                                return normalized_candidate
                        else:
                            logger.warning(
                                f"等待弹窗渲染超时，放弃 xpath_candidate 回退并继续后续构建: {normalized_candidate}"
                            )
                            # 不要返回 count=0 的选择器，继续后续构建
                    else:
                        # 即使匹配多个元素，如果是弹窗按钮也尝试使用
                        logger.warning(
                            f"所有构建方式都失败，但 intent 提到弹窗且 xpath_candidate 存在，"
                            f"尝试使用（匹配 {count} 个元素）: {normalized_candidate}"
                        )
                        return normalized_candidate
                except Exception as e:
                    logger.debug(f"最后尝试使用 xpath_candidate 失败: {e}")
            else:
                logger.debug(f"xpath_candidate 存在但 intent 未提到弹窗，不使用: {candidate}, intent={intent}")
        
        # Step 5.5: 创建方式弹窗卡片专用兜底（文本可见但 class 容器重复时）
        if action_type == "click" and intent and any(kw in intent for kw in ["创建方式", "创建工作流", "创建任务"]):
            target_text = self._extract_quoted_text_from_intent(intent) or ""
            target_head = target_text.split("（", 1)[0].split("(", 1)[0].strip() if target_text else ""
            if target_head:
                te = self._escape_xpath_string(target_head[:50])
                dialog_card_candidates = [
                    f'//div[@role="dialog"]//*[contains(@class,"card-item")][.//*[contains(normalize-space(.), {te})]]',
                    f'//div[contains(@class,"el-overlay")]//*[contains(@class,"card-item")][.//*[contains(normalize-space(.), {te})]]',
                    f'//*[contains(@class,"card-item-title") and contains(normalize-space(.), {te})]/ancestor::*[contains(@class,"card-item")][1]',
                ]
                for cand in dialog_card_candidates:
                    for s in (self._maybe_prefix_frame(cand, node) or cand, cand):
                        try:
                            if self._is_unique(s, require_unique=False) and self._has_visible_match(s):
                                logger.info("创建方式弹窗兜底：使用卡片选择器 %s", s)
                                return s
                        except Exception:
                            continue

        # 放宽回退：页面上常有多个相同元素，允许返回匹配>=1 的 selector
        text = (node.get("text") or "").strip()[:50]
        if expected_text and isinstance(expected_text, str) and 1 <= len(expected_text.strip()) <= 50:
            text = expected_text.strip()
        elif intent_quoted and 2 <= len(intent_quoted) <= 50:
            text = intent_quoted if not text or len(text) <= 2 else text
        node_tag = node.get("tag") or ""
        lenient_candidates: List[str] = []
        explicit_target = self._extract_quoted_text_from_intent(intent) or self._extract_click_target_from_intent(intent)
        # 处理"创建工作流（...）"这类文案：提取主文案，提高文本匹配命中率
        target_variants: List[str] = []
        if explicit_target:
            target_variants.append(explicit_target.strip())
            for sep in ("（", "(", "，", ","):
                if sep in explicit_target:
                    head = explicit_target.split(sep, 1)[0].strip()
                    if head and head not in target_variants:
                        target_variants.append(head)
        if action_type == "click" and target_variants:
            for tv in target_variants[:2]:
                tv = tv[:50]
                if not tv:
                    continue
                te = tv.replace("\\", "\\\\").replace('"', '\\"')
                # 有明确目标文本时，优先用文本型 selector（允许非唯一，由 click 逻辑取 first）
                lenient_candidates.extend([
                    f'text="{te}"',
                    f'role=button >> text="{te}"',
                    f'button:has-text("{te}")',
                    f'//div[contains(normalize-space(.), {self._escape_xpath_string(tv)})]',
                    f'//span[contains(normalize-space(.), {self._escape_xpath_string(tv)})]',
                ])
                if node.get("in_dialog"):
                    lenient_candidates.extend([
                        f'div[role="dialog"] >> text="{te}"',
                        f'//div[@role="dialog"]//*[contains(normalize-space(.), {self._escape_xpath_string(tv)})]',
                    ])
        if text:
            te = text.replace("\\", "\\\\").replace('"', '\\"')
            lenient_candidates.extend([
                f'button:has-text("{te}")', f'text="{te}"',
                f'role=button >> text="{te}"',
            ])
            if node_tag:
                lenient_candidates.append(
                    f'//{node_tag}[contains(., {self._escape_xpath_string(text)})]'
                )
        if node.get("id"):
            lenient_candidates.append(f'//*[@id="{node["id"]}"]')
        if node.get("testId"):
            lenient_candidates.append(f'[data-testid="{node["testId"]}"]')
        class_name = node.get("class")
        if isinstance(class_name, str) and class_name.strip():
            class_tokens = []
            for t in class_name.split():
                t = t.strip()
                if re.match(r"^[A-Za-z_][A-Za-z0-9_-]*$", t):
                    class_tokens.append(t)
            class_tokens = list(dict.fromkeys(class_tokens))
            tag_for_class = (node.get("tag") or "").strip()
            # 仅在"文本导向点击"场景，禁用放宽模式 class 回退，避免点偏到同类容器（如 checkbox）
            text_target_keywords = ("字样", "文本", "名称", "精确匹配")
            has_text_target_keyword = bool(intent) and any(k in str(intent) for k in text_target_keywords)
            skip_class_in_lenient = action_type == "click" and bool(explicit_target) and has_text_target_keyword
            for t in class_tokens[:3]:
                if skip_class_in_lenient:
                    continue
                if tag_for_class:
                    lenient_candidates.append(f"{tag_for_class}.{t}")
                lenient_candidates.append(f".{t}")
        c = node.get("xpath_candidate") or node.get("xpath")
        if c:
            lenient_candidates.append(self._normalize_xpath_selector(c))
        for cand in list(dict.fromkeys(lenient_candidates)):
            if not cand:
                continue
            for s in (self._maybe_prefix_frame(cand, node) or cand, cand):
                try:
                    if self._is_unique(s, require_unique=False):
                        if action_type == "click" and not self._has_visible_match(s):
                            logger.debug("click 放宽模式跳过不可见 selector: %s", s)
                            continue
                        logger.info("放宽模式：使用非唯一 selector (匹配>=1) | %s", s)
                        return s
                except Exception:
                    pass

        # assert_text 场景兜底：提示/Toast 等瞬时元素可能在构建 selector 时尚未出现或已消失，
        # 此时 count=0 会导致无法构建 selector。对断言类 intent，直接返回 text= 选择器，让断言逻辑负责等待出现。
        if expected_text and isinstance(expected_text, str) and 1 <= len(expected_text.strip()) <= 200:
            if intent and any(kw in intent for kw in ["验证", "断言", "提示", "显示", "出现", "文案", "信息"]):
                te = expected_text.strip().replace("\\", "\\\\").replace('"', '\\"')[:200]
                sel = f'text="{te}"'
                sel = self._maybe_prefix_frame(sel, node) or sel
                logger.info("assert_text 兜底：瞬时元素直接返回 text 选择器（不做 count 校验）| %s", sel)
                return sel

        logger.warning("无法为 node 构建 selector (tag=%s, id=%s, text=%s, intent=%s)",
                      node.get("tag"), node.get("id"), node.get("text", "")[:50], intent)
        return None
    
    def _resolve_selector(self, action: Dict[str, Any]) -> Optional[str]:
        """
        通过 LLM 元素决策选择节点，然后构建唯一 selector
        
        流程：
        1. 调用 element_resolver.resolve 获取选中的 node_index
        2. 从 semantic_dom 中获取对应的 node
        3. 使用 _build_selector_from_node 构建唯一 selector
        
        Args:
            action: 动作字典，包含 type, intent
        
        Returns:
            唯一 selector 字符串（CSS 或 XPath），如果解析失败返回 None
        """
        if not self.element_resolver:
            logger.warning("元素解析器未配置，无法解析 selector")
            return None
        
        intent = action.get("intent") or ""
        if not intent:
            logger.warning("动作缺少 intent，无法解析 selector")
            return None
        
        # 本函数仅在缺少 selector 且 type 为 click/fill/upload/assert_* 等「必须定位元素」时由 dispatch 调用，
        # 一律走 DOM 抽取 + 解析。已移除「页面推进型 intent 子串匹配则 return None」的短路，避免
        # 「点击下一步，进入某步骤」等文案因含「进入」而无法解析 selector。

        # ── 缓存查询：在 DOM 抽取 + LLM 之前尝试命中缓存 ──
        action_type = action.get("type") or ""
        if self.selector_cache and intent and action_type:
            try:
                cached_selector = self.selector_cache.lookup(
                    self.page, self.page.url, action_type, intent
                )
                if cached_selector:
                    logger.info(
                        "selector_cache 命中，跳过 DOM 抽取 + LLM | type=%s | intent=%s | selector=%s",
                        action_type, str(intent)[:80], cached_selector[:120],
                    )
                    # 记录缓存来源，供上层判断
                    action["_selector_from_cache"] = True
                    return cached_selector
            except Exception as cache_err:
                logger.debug("selector_cache 查询异常，跳过缓存: %s", cache_err)

        # ── 记忆库查询：缓存 miss 后，尝试命中长期记忆库 ──
        if self.selector_memory and intent and action_type:
            try:
                mem_selector = self.selector_memory.lookup(
                    self.page, self.page.url, action_type, intent
                )
                if mem_selector:
                    # 回填短期缓存
                    if self.selector_cache:
                        self.selector_cache.put(
                            self.page.url, action_type, intent, mem_selector,
                        )
                    logger.info(
                        "selector_memory 命中，回填缓存并跳过 DOM 抽取 + LLM | type=%s | intent=%s | selector=%s",
                        action_type, str(intent)[:80], mem_selector[:120],
                    )
                    action["_selector_from_memory"] = True
                    return mem_selector
            except Exception as mem_err:
                logger.debug("selector_memory 查询异常，跳过记忆库: %s", mem_err)

        try:
            # 1. 页面就绪检查：确保页面已进入稳定状态
            from src.ui.runtime.page_guard import PageReadyGuard, PageNotReadyError
            
            try:
                PageReadyGuard.ensure_ready(self.page, intent, max_wait_time=5000)
            except PageNotReadyError as e:
                # 检测到登录页但 intent 为业务操作，等待页面跳转后重试
                logger.warning(
                    "检测到登录页但 intent 为业务操作，等待页面跳转后重试 selector 解析: %s", e
                )
                try:
                    # 等待 URL 离开 login
                    self.page.wait_for_function(
                        "() => !location.href.includes('/login') && !location.href.includes('/signin')",
                        timeout=10000
                    )
                    logger.info("页面已离开登录页，重新尝试解析 selector")
                    # 页面导航成功后，继续执行后续的 DOM 稳定等待和抽取逻辑
                    # 注意：这里不 return，继续执行下面的代码
                except Exception as wait_error:
                    logger.error("等待离开登录页超时，放弃解析 selector: %s", wait_error)
                    return None
            except Exception as e:
                logger.warning("页面就绪检查失败，继续尝试抽取 DOM: %s", e)
                # 即使检查失败也继续，避免过度阻塞
            
            # 2. 等待 DOM 稳定：避免在 SPA 跳转 / 弹窗尚未渲染完成时抽取 DOM
            self._wait_dom_stable(timeout=2000)
            
            # 3. 抽取当前页面的语义 DOM（带重试机制）
            from src.ui.runtime.semantic_dom import extract
            
            semantic_dom = None
            for attempt in range(3):
                semantic_dom = extract(self.page)
                if semantic_dom:
                    break
                if attempt < 2:  # 前两次失败才等待
                    logger.debug("语义 DOM 抽取为空，等待 300ms 后重试 (尝试 %d/3)", attempt + 1)
                    self.page.wait_for_timeout(300)
            
            if not semantic_dom:
                logger.warning("多次尝试仍无法抽取语义 DOM，无法解析 selector")
                return None

            # 保存当前语义 DOM，供后续按意图构建 selector（如 checkbox/dropdown）时调用 skill 使用
            self._latest_semantic_dom = semantic_dom

            # 可观测性：记录 DOM 快照
            if self.observability and semantic_dom:
                try:
                    self.observability.record_dom_snapshot(
                        semantic_dom,
                        self.page.url if self.page else "",
                        success=True,
                    )
                except Exception as e:
                    logger.debug("observability record_dom_snapshot 异常: %s", e)

            # 4. 增加可观测日志
            logger.info(
                "抽取语义 DOM | url=%s | intent=%s | dom_nodes=%d",
                self.page.url,
                intent,
                len(semantic_dom)
            )
            
            # 保存语义 DOM 到文件（用于调试）
            if self.save_semantic_dom_callback:
                try:
                    self.save_semantic_dom_callback(semantic_dom, intent, action.get("type"))
                except Exception as e:
                    logger.warning("保存语义 DOM 失败: %s", e)
            _retry_skip_h = bool((action.get("extra") or {}).get("_retry_skip_heuristic_selectors"))
            # ── 规则引擎查找：DOM 抽取后、LLM 调用前，确定性规则直接构建 selector ──
            if self.rule_engine and intent and action_type and not _retry_skip_h:
                try:
                    rule_selector = self.rule_engine.resolve(
                        page=self.page,
                        intent=intent,
                        action_type=action_type,
                        semantic_dom=semantic_dom,
                    )
                    if rule_selector:
                        logger.info(
                            "intent_rule_engine 命中，跳过 LLM | rule=%s | type=%s | intent=%s | selector=%s",
                            self.rule_engine.last_matched_rule() or "unknown",
                            action_type, str(intent)[:80], rule_selector[:120],
                        )
                        action["_selector_from_rule_engine"] = True
                        self._maybe_write_cache(action, rule_selector)
                        return rule_selector
                except Exception as rule_err:
                    logger.debug("intent_rule_engine 查询异常，回退到 LLM: %s", rule_err)

            # ── 结构学习查找：规则引擎未命中，尝试从已学习的页面结构中复用规则 ──
            if self.structure_learner and intent and action_type and not _retry_skip_h:
                try:
                    from src.ui.runtime.url_normalizer import normalize_page_url

                    learned_selector = self.structure_learner.resolve_from_learned(
                        route=normalize_page_url(self.page.url),
                        intent=intent,
                        action_type=action_type,
                        semantic_dom=semantic_dom,
                    )
                    if learned_selector:
                        logger.info(
                            "structure_learner 命中，跳过 LLM | type=%s | intent=%s | selector=%s",
                            action_type, str(intent)[:80], learned_selector[:120],
                        )
                        action["_selector_from_structure_learner"] = True
                        self._maybe_write_cache(action, learned_selector)
                        return learned_selector
                except Exception as struct_err:
                    logger.debug("structure_learner 查询异常，回退到 LLM: %s", struct_err)

            logger.info(
                "selector 策略链 | phase=resolver_start | type=%s | intent=%s",
                action.get("type"),
                str(intent or "")[:160],
            )

            # ── 弹窗感知：若 intent 指向弹窗内按钮但弹窗已消失，先重新触发弹窗 ──
            if action.get("type") == "click" and semantic_dom:
                has_dialog_node = any(
                    str(n.get("role", "")).lower() == "dialog"
                    or bool(n.get("in_dialog"))
                    for n in semantic_dom
                )
                if not has_dialog_node and self._intent_targets_dialog_button(intent):
                    trigger_sel = self._try_find_dialog_trigger(intent)
                    if trigger_sel:
                        logger.info(
                            "弹窗感知：intent 指向弹窗按钮但 DOM 中无弹窗，重新触发弹窗 | trigger=%s",
                            trigger_sel[:120],
                        )
                        try:
                            self.page.locator(trigger_sel).first.click(timeout=3000)
                            self.page.wait_for_timeout(800)
                            # 重新抽取 DOM 并验证弹窗确实出现了
                            new_dom = extract(self.page) or semantic_dom
                            has_dialog_now = any(
                                str(n.get("role", "")).lower() == "dialog"
                                or bool(n.get("in_dialog"))
                                for n in new_dom
                            )
                            logger.info(
                                "弹窗感知：重新抽取 DOM | dom_nodes=%d | has_dialog=%s",
                                len(new_dom),
                                has_dialog_now,
                            )
                            if has_dialog_now:
                                semantic_dom = new_dom
                                self._latest_semantic_dom = semantic_dom
                            else:
                                # 弹窗未出现（可能是 toggle 导致关闭），恢复并跳过重触发
                                logger.warning("弹窗感知：触发后仍未检测到弹窗，可能是 toggle 切换，不再重触发")
                        except Exception as e:
                            logger.warning("弹窗感知：触发弹窗失败: %s", e)
            # 调用元素决策解析器（只返回 node_index，不返回 selector）
            # 传入 action_type 以便根据动作类型过滤候选元素
            # 传入 action_value（对于 assert_text）以便更准确地选择包含期望文本的元素
            action_value = action.get("value") if action.get("type") == "assert_text" else None
            _extra = action.get("extra") or {}
            _excl_sel = list(_extra.get("_retry_excluded_selectors") or [])
            _rh = str(_extra.get("_post_verify_resolver_hint") or "").strip() or None
            result = self.element_resolver.resolve(
                semantic_dom,
                intent,
                action.get("type"),
                action_value,
                feature_titles_menu_nav=bool(_extra.get("feature_titles_menu_nav")),
                excluded_selectors=_excl_sel or None,
                resolver_hint=_rh,
            )
            if result.get("skip_navigation"):
                extra_nav = action.setdefault("extra", {})
                extra_nav["_menu_nav_skip_reason"] = str(result.get("reason") or "").strip()
                logger.info(
                    "菜单导航：模型选择不跳转，不生成 selector | %s",
                    (extra_nav["_menu_nav_skip_reason"] or "(无 reason)")[:160],
                )
                return SKIP_MENU_NAVIGATION_SELECTOR
            node_index = result.get("node_index")
            if node_index is None or node_index < 0 or node_index >= len(semantic_dom):
                _why = result.get("reason") or ""
                logger.error(
                    "元素解析器返回无效的 node_index: %s (semantic_dom length: %d)%s",
                    node_index,
                    len(semantic_dom),
                    f" | {_why}" if _why else "",
                )
                logger.info(
                    "selector 策略链 | phase=resolver_failed | fallback=heuristic_rules | type=%s | intent=%s",
                    action.get("type"),
                    str(intent or "")[:160],
                )
                return None
            
            selected_node = semantic_dom[node_index]
            logger.info(
                "元素解析器选择节点 | index=%d | tag=%s | reason=%s | confidence=%.2f",
                node_index,
                selected_node.get("tag"),
                result.get("reason", "未知"),
                result.get("confidence", 0.0)
            )

            # skill 路径（LLM 格式 2B 或自动检测）可能已构建了 recommended_selector，优先验证使用
            recommended_selector = result.get("recommended_selector")
            if recommended_selector and isinstance(recommended_selector, str):
                rec_sel = recommended_selector.strip()
                if _excl_sel:
                    from src.ui.modules.step_post_verify import is_selector_excluded

                    if is_selector_excluded(rec_sel, _excl_sel):
                        logger.info(
                            "LLM 推荐 selector 在重试排除列表中，跳过推荐路径 | %s",
                            rec_sel[:160],
                        )
                        recommended_selector = None
            if recommended_selector and isinstance(recommended_selector, str):
                rec_sel = recommended_selector.strip()
                logger.info(
                    "selector 策略链 | phase=recommended_selector | component_library=%s | selector=%s",
                    result.get("component_library", "unknown"),
                    rec_sel,
                )
                try:
                    normalized = self._normalize_xpath_selector(rec_sel) if rec_sel.startswith("(") or rec_sel.startswith("/") else rec_sel
                    count = self.page.locator(normalized).count()
                    if count >= 1:
                        logger.info(
                            "selector 策略链 | phase=recommended_selector_hit | count=%d | selector=%s",
                            count,
                            normalized,
                        )
                        # 标记 selector 来源为 skill，供 _maybe_write_cache 写入记忆库时使用
                        action["_selector_from_skill"] = True
                        action["_component_library"] = result.get("component_library", "unknown")
                        self._maybe_write_cache(action, normalized, selected_node)
                        return normalized
                    logger.debug("LLM 推荐 selector 未命中（count=0），回退到常规构建: %s", normalized)
                except Exception as e:
                    logger.debug("LLM 推荐 selector 验证失败，回退到常规构建: %s | error=%s", rec_sel, e)
            

            # ── click 硬编码兜底（skill 未生成 recommended_selector 时）──
            if action.get("type") == "click":
                logger.info(
                    "selector 策略链 | phase=fallback_rules_click | reason=no_recommended_or_not_hit | intent=%s",
                    str(intent or "")[:160],
                )
                if self._is_dropdown_option_click_intent(intent):
                    sel = self._build_selector_for_dropdown_option_from_intent(intent, semantic_dom)
                    if sel:
                        logger.info("点击下拉选项（兜底）：使用从 intent 构建的选项 selector: %s", sel)
                        self._maybe_write_cache(action, sel, selected_node)
                        return sel
                if self._is_tree_node_click_intent(intent):
                    sel = self._build_selector_for_tree_node_click_from_intent(intent, selected_node, semantic_dom)
                    if sel:
                        logger.info("点击树节点（兜底）：使用 tree node 逻辑构建的 selector: %s", sel)
                        self._maybe_write_cache(action, sel, selected_node)
                        return sel
                if self._is_select_dropdown_intent(intent):
                    sel = self._build_click_selector_for_dropdown_trigger(intent)
                    if sel:
                        logger.info("点击下拉框（兜底）：使用按字段名构建的触发器 selector: %s", sel)
                        self._maybe_write_cache(action, sel, selected_node)
                        return sel
            # 常规路径：使用 _build_selector_from_node 构建 selector
            expected_text = None
            if action.get("type") == "assert_text":
                expected_text = action.get("value")
            elif action.get("type") == "assert_table":
                extra = action.get("extra") or {}
                cols = extra.get("columns")
                expected_text = cols[0] if cols else None
            selector = self._build_selector_from_node(selected_node, intent, expected_text, action.get("type"))
            if selector:
                logger.info(
                    "selector 策略链 | phase=build_from_node_success | node_index=%s | selector=%s",
                    node_index,
                    selector,
                )
                self._maybe_write_cache(action, selector, selected_node)
                return selector
            else:
                # 所有方式都失败，但如果 LLM 已经识别了元素（有 xpath_candidate），且 intent 提到弹窗，
                # 尝试等待弹窗渲染完成，然后直接使用 xpath_candidate
                candidate = selected_node.get("xpath_candidate") or selected_node.get("xpath")
                dialog_keywords = ["弹窗", "对话框", "dialog", "modal", "popup", "确认框", "提示框", "操作弹窗"]
                dialog_button_keywords = ("确定", "取消", "确认", "关闭", "知道了", "ok", "cancel", "confirm", "close")
                is_dialog_intent = (
                    (intent and any(kw in intent for kw in dialog_keywords))
                    or (intent and any(k in intent.lower() for k in dialog_button_keywords))
                )
                
                if candidate and is_dialog_intent:
                    logger.warning(
                        f"构建 selector 失败，但 LLM 已识别元素且 intent 提到弹窗，"
                        f"等待弹窗渲染后使用 xpath_candidate: {candidate}"
                    )
                    # 等待弹窗渲染完成
                    normalized_candidate = self._normalize_xpath_selector(candidate)
                    if self._wait_for_dialog_ready(candidate, timeout=3000):
                        # 等待后再次检查元素是否存在
                        try:
                            count = self.page.locator(normalized_candidate).count()
                            if count > 0:
                                logger.info(
                                    f"等待弹窗渲染后，成功定位到元素（匹配 {count} 个元素）: {normalized_candidate}"
                                )
                                self._maybe_write_cache(action, normalized_candidate, selected_node)
                                return normalized_candidate
                            else:
                                logger.warning(
                                    "等待弹窗渲染后元素仍不存在，放弃 xpath_candidate 回退: %s",
                                    normalized_candidate,
                                )
                        except Exception as e:
                            logger.debug(f"检查等待后的元素失败: {e}")
                            logger.warning(
                                "检查等待后的元素失败，放弃 xpath_candidate 回退: %s",
                                normalized_candidate,
                            )
                    else:
                        logger.warning(
                            "等待弹窗渲染超时，放弃 xpath_candidate 回退: %s",
                            normalized_candidate,
                        )
                
                # 所有方式都失败，明确失败
                logger.error(
                    "无法为元素生成唯一 selector | intent=%s | node_index=%d | tag=%s | "
                    "所有构建方式都失败，明确失败以避免 strict mode violation",
                    intent, node_index, selected_node.get("tag")
                )
                return None
                
        except RuntimeError as e:
            # 重新抛出 RuntimeError（明确失败的情况）
            logger.error("解析 selector 失败（明确失败）: %s", e)
            raise
        except Exception as e:
            logger.error("解析 selector 失败: %s", e, exc_info=True)
            return None

    def _maybe_write_cache(
        self,
        action: Dict[str, Any],
        selector: str,
        node: Optional[Dict[str, Any]] = None,
    ) -> None:
        """成功解析 selector 后写入缓存 + 记忆库 + 结构学习（安全调用，异常不影响主流程）"""
        intent = action.get("intent") or ""
        action_type = action.get("type") or ""
        if not (intent and action_type and selector):
            return

        # 组件库自动检测：如果 action 中为 unknown 且有 DOM，从 DOM 自动检测
        component_library = action.get("_component_library") or "unknown"
        if component_library in ("unknown", "") and hasattr(self, "_latest_semantic_dom") and self._latest_semantic_dom:
            try:
                detected = self._detect_component_library(self._latest_semantic_dom)
                if detected and detected != "generic":
                    component_library = detected
                    action["_component_library"] = component_library
            except Exception:
                pass

        # 写入短期缓存
        if self.selector_cache:
            try:
                self.selector_cache.put(
                    self.page.url, action_type, intent, selector, node=node
                )
            except Exception as e:
                logger.debug("selector_cache 写入异常: %s", e)

        # 写入长期记忆库
        if self.selector_memory:
            try:
                if action.get("_selector_from_rule_engine"):
                    selector_type = "rule"
                elif action.get("_selector_from_skill"):
                    selector_type = "skill"
                elif selector.startswith("/") or selector.startswith("("):
                    selector_type = "xpath"
                else:
                    selector_type = "css"
                self.selector_memory.put(
                    self.page.url, action_type, intent, selector,
                    node=node, selector_type=selector_type,
                    component_library=component_library,
                )
            except Exception as e:
                logger.debug("selector_memory 写入异常: %s", e)

        # 学习页面结构
        if self.structure_learner and self.page:
            try:
                from src.ui.runtime.url_normalizer import normalize_page_url

                if action.get("_selector_from_rule_engine"):
                    sel_type = "rule"
                elif action.get("_selector_from_skill"):
                    sel_type = "skill"
                elif selector.startswith("/") or selector.startswith("("):
                    sel_type = "xpath"
                else:
                    sel_type = "css"
                self.structure_learner.learn(
                    route=normalize_page_url(self.page.url),
                    component_library=component_library,
                    semantic_dom=getattr(self, "_latest_semantic_dom", None) or [],
                    action_type=action_type,
                    intent=intent,
                    selector=selector,
                    selector_type=sel_type,
                )
            except Exception as e:
                logger.debug("structure_learner 学习异常: %s", e)

    def _detect_component_library(self, semantic_dom: List[Dict[str, Any]]) -> str:
        """从 semantic DOM 中自动检测组件库（复用 element_resolver 的检测逻辑）"""
        # 优先使用 element_resolver 的检测方法
        if self.element_resolver and hasattr(self.element_resolver, "_detect_component_library_from_dom"):
            try:
                detected = self.element_resolver._detect_component_library_from_dom(semantic_dom)
                if detected:
                    return detected
            except Exception:
                pass
        # 回退：使用 page_structure_learner 的轻量检测
        try:
            from src.ui.runtime.page_structure_learner import PageStructureLearner
            return PageStructureLearner._detect_component_library(semantic_dom)
        except Exception:
            return "generic"

    def _handle_goto(self, value: Any, extra: Dict[str, Any], selector: str) -> Tuple[bool, str]:
        """处理 goto 动作"""
        url = value or extra.get("url") or selector or self.base_url
        if not url:
            return False, "缺少 URL，无法跳转"
        self.page.goto(url, wait_until="networkidle", timeout=3000)
        return True, f"访问 {url}"

    def _parse_wait_duration_ms(self, value: Any, extra: Dict[str, Any], intent: str) -> Optional[int]:
        """解析显式等待时长，统一返回毫秒。"""
        if extra.get("mode") and str(extra.get("mode")).lower() != "duration":
            return None

        unit = str(extra.get("unit") or "").lower()
        if isinstance(value, (int, float)):
            amount = float(value)
            return int(amount * 1000) if unit in ("", "second", "seconds", "sec", "s") else int(amount)

        text = ""
        if value is not None:
            text = str(value)
        elif intent:
            text = intent

        if not text:
            return None

        ms_match = re.search(r"(\d+(?:\.\d+)?)\s*(毫秒|ms|msec)", text, re.IGNORECASE)
        if ms_match:
            return int(float(ms_match.group(1)))

        sec_match = re.search(r"(\d+(?:\.\d+)?)\s*(秒钟|秒|s|sec|second)", text, re.IGNORECASE)
        if sec_match:
            return int(float(sec_match.group(1)) * 1000)

        minute_match = re.search(r"(\d+(?:\.\d+)?)\s*(分钟|分|min|minute)", text, re.IGNORECASE)
        if minute_match:
            return int(float(minute_match.group(1)) * 60 * 1000)

        return None

    def _handle_wait(self, value: Any, extra: Dict[str, Any], intent: str = "") -> Tuple[bool, str]:
        """
        处理显式等待动作。

        支持两种模式：
        1. duration: 等待固定时长，如「等待3秒」
        2. text: 等待某文本出现/消失，如「等待出现提交成功」
        """
        mode = str(extra.get("mode") or "").lower()
        timeout_ms = int(extra.get("timeout_ms") or 10000)
        condition = str(extra.get("condition") or "").lower()
        default_wait_ms = 2000

        try:
            duration_ms = self._parse_wait_duration_ms(value, extra, intent)
            if duration_ms is not None and mode in ("", "duration"):
                self.page.wait_for_timeout(duration_ms)
                return True, f"等待 {duration_ms}ms"

            # 默认文本为空字符串；若无文本条件则默认等待 2 秒并视为成功。
            wait_text = str(value or extra.get("text", "") or "").strip()
            if not wait_text:
                quoted = re.findall(r'[""](.+?)[""]', intent or "")
                if quoted:
                    wait_text = quoted[0].strip()

            if not wait_text:
                self.page.wait_for_timeout(default_wait_ms)
                return True, f"wait 缺少文本/时长，已按默认等待 {default_wait_ms}ms"

            if not condition:
                negative_keywords = ["消失", "不存在", "不显示", "去掉", "隐藏"]
                condition = "disappear" if any(kw in (intent or "") for kw in negative_keywords) else "appear"

            if condition == "disappear":
                expr = (
                    "(() => !(document.body && document.body.innerText && "
                    f"document.body.innerText.includes({wait_text!r})))"
                )
                self.page.wait_for_function(expr, timeout=timeout_ms)
                return True, f"等待文本消失: {wait_text}"

            expr = (
                "(() => !!(document.body && document.body.innerText && "
                f"document.body.innerText.includes({wait_text!r})))"
            )
            self.page.wait_for_function(expr, timeout=timeout_ms)
            return True, f"等待文本出现: {wait_text}"
        except Exception as e:
            logger.warning("wait 动作执行异常，按软等待成功处理: %s | intent=%s", e, intent)
            try:
                self.page.wait_for_timeout(default_wait_ms)
            except Exception:
                pass
            return True, f"wait 软处理：异常后默认等待 {default_wait_ms}ms"

    def _switch_to_new_page_if_opened(self, pages_before: Set[Page]) -> None:
        """
        若点击后打开了新标签页/新窗口，将 self.page 切换到新页面。
        注意：主流程已改用 context.expect_page()，避免轮询阻塞导致新页面无法加载；
        本方法仅作备用（如其他调用方需要轮询 context.pages 时使用）。
        """
        if not pages_before:
            return
        new_pages = set(self.page.context.pages) - pages_before
        if new_pages:
            self.page = new_pages.pop()
            logger.info("检测到新页面/新标签，已切换到新页面")
            try:
                self.page.wait_for_load_state("networkidle", timeout=5000)
            except Exception:
                try:
                    self.page.wait_for_load_state("load", timeout=5000)
                except Exception:
                    pass

    def _wait_for_navigation_if_url_changed(self, url_before: str) -> None:
        """
        若点击后为同页内跳转（URL 变化，如从 #/reviewList 到 #/autocompare?...），
        等待新页面加载完成，使后续断言针对新内容执行。
        """
        for _ in range(25):
            try:
                current = self.page.url
                if current != url_before:
                    logger.info(
                        "点击后检测到同页内跳转 url_before=%s -> current=%s，等待新页面加载",
                        url_before[:80] + "..." if len(url_before) > 80 else url_before,
                        current[:80] + "..." if len(current) > 80 else current,
                    )
                    self.page.wait_for_load_state("networkidle", timeout=8000)
                    return
            except Exception as e:
                logger.debug("等待同页跳转加载: %s", e)
            time.sleep(0.4)

    @staticmethod
    def _remove_browser_context_page_listener(ctx: Any, handler: Callable[[Page], None]) -> None:
        """解除 ``context.on('page', handler)``（兼容 remove_listener / off 命名）。"""
        for method_name in ("remove_listener", "off"):
            fn = getattr(ctx, method_name, None)
            if not callable(fn):
                continue
            try:
                fn("page", handler)
                return
            except Exception as e:
                logger.debug("移除 context.page 监听 (%s): %s", method_name, e)
        logger.warning(
            "未能移除 context.page 监听（无 remove_listener/off 或调用失败），"
            "请升级 Playwright；否则多次点击可能累积监听"
        )

    def _wait_new_page_network_quiet(self, page: Page) -> None:
        """新页切换后等待网络趋于静止，失败则回退 load。"""
        try:
            page.wait_for_load_state("networkidle", timeout=10000)
        except Exception:
            try:
                page.wait_for_load_state("load", timeout=5000)
            except Exception:
                pass

    @staticmethod
    def _dedupe_pages_by_id(pages: List[Page]) -> List[Page]:
        out: List[Page] = []
        seen: Set[int] = set()
        for p in pages:
            pid = id(p)
            if pid in seen:
                continue
            seen.add(pid)
            out.append(p)
        return out

    def _append_pages_opened_since_snapshot(
        self,
        ctx: Any,
        pages_before: frozenset,
        accumulator: List[Page],
    ) -> None:
        """用 context.pages 与点击前快照做差，兜底「事件晚于监听注销」或未触发回调的情况。"""
        try:
            have = {id(p) for p in accumulator}
            for p in ctx.pages:
                if p in pages_before or p.is_closed():
                    continue
                if id(p) in have:
                    continue
                accumulator.append(p)
                have.add(id(p))
        except Exception as e:
            logger.debug("context.pages 差集兜底扫描失败: %s", e)

    def _click_with_context_page_event_listener(
        self, selector: str, intent: str
    ) -> Tuple[bool, str]:
        """
        非 jump 用例：监听 BrowserContext 的 ``page`` 事件（新标签/同 context 弹窗页），
        在点击后若收到新 ``Page`` 则切换 ``self.page`` 并等待加载。

        新标签若晚于 click 返回很久才创建，仅靠 200ms 会漏事件；因此在注销监听前
        轮询等待最多约 8s，并辅以 ``context.pages`` 差集兜底。
        """
        ctx = self.page.context
        pages_before: frozenset = frozenset(ctx.pages)
        new_pages_seen: List[Page] = []
        url_before = self.page.url

        def _on_page(page: Page) -> None:
            try:
                if page in pages_before:
                    return
                if page.is_closed():
                    return
                new_pages_seen.append(page)
            except Exception as e:
                logger.debug("context page 事件回调异常: %s", e)

        ctx.on("page", _on_page)
        success, message = False, ""
        # 多数点击不会开新标签：短等即可；易开新标签的语义拉长等待，避免晚到 tab 漏检
        slow_new_tab_intent = bool(
            intent
            and any(
                k in intent
                for k in (
                    "工作流",
                    "新页面",
                    "新标签",
                    "新开",
                    "新打开",
                    "新窗口",
                    "另一页",
                    "跳转",
                    "新标签页",
                )
            )
        )
        poll_deadline_s = 8.0 if slow_new_tab_intent else 1.2
        poll_slice_ms = 100
        try:
            success, message = self._handle_click(selector, intent)
            if success:
                deadline = time.monotonic() + poll_deadline_s
                while time.monotonic() < deadline:
                    self._append_pages_opened_since_snapshot(ctx, pages_before, new_pages_seen)
                    if new_pages_seen:
                        break
                    self.page.wait_for_timeout(poll_slice_ms)
                if new_pages_seen:
                    self.page.wait_for_timeout(200)
        finally:
            self._remove_browser_context_page_listener(ctx, _on_page)

        if success and not new_pages_seen:
            self._append_pages_opened_since_snapshot(ctx, pages_before, new_pages_seen)

        if not success or not new_pages_seen:
            # 即使没开新标签页，click 也可能触发 SPA 同页面路由跳转
            # （如「点击目标菜单项」从 /list → /detail），需等 URL 变化后加载完成
            if success:
                self._wait_for_navigation_if_url_changed(url_before)
            return success, message

        unique_pages = self._dedupe_pages_by_id(new_pages_seen)
        target = unique_pages[-1]
        if len(unique_pages) > 1:
            logger.info(
                "检测到 %d 个新页面（事件+差集），切换到最后一个",
                len(unique_pages),
            )
        self.page = target
        logger.info(
            "已切换到新页面 | url=%s",
            (self.page.url or "")[:120],
        )
        self._wait_new_page_network_quiet(self.page)
        return success, message
    
    def _handle_hover(self, selector: str, intent: str = "") -> Tuple[bool, str]:
        """处理 hover 动作。"""
        normalized_selector = self._normalize_xpath_selector(selector)
        locator = self.page.locator(normalized_selector)
        count = locator.count()
        if count == 0:
            raise RuntimeError(f"未找到元素: selector={selector}, count=0")
        if count > 1:
            locator, _chosen_hover = self._disambiguate_multi_match_locator(
                locator, count, selector, intent, "hover", None
            )

        locator.wait_for(state="attached", timeout=3000)
        try:
            locator.wait_for(state="visible", timeout=2000)
        except Exception:
            logger.info("hover 目标不可见，尝试先激活瞬时元素或滚动到可见")
            self._activate_transient_element(locator, selector)
            try:
                locator.scroll_into_view_if_needed(timeout=1000)
            except Exception:
                pass
            locator.wait_for(state="visible", timeout=2000)

        locator.hover(timeout=3000)
        return True, f"悬停 {selector}"

    def _handle_click(self, selector: str, intent: str = "") -> Tuple[bool, str]:
        """处理 click 动作"""
        is_dropdown_option_click = (
            "el-select-dropdown__item" in selector
            or "role=option" in selector
            or "role=\"option\"" in selector
            or "el-cascader-node" in selector
            or "role=menuitem" in selector
            or "role=\"menuitem\"" in selector
        )

        normalized_selector = self._normalize_xpath_selector(selector)
        locator = self.page.locator(normalized_selector)
        count = locator.count()
        if count == 0:
            raise RuntimeError(f"未找到元素: selector={selector}, count=0")
        if count > 1:
            locator, _chosen_click = self._disambiguate_multi_match_locator(
                locator, count, selector, intent, "click", None
            )
        
        locator.wait_for(state="attached", timeout=3000)

        # Element Plus / Element UI：el-switch 的真实 input 对 Playwright 为 hidden，点在 .el-switch__core 上
        if self._is_switch_intent(intent) and count >= 1:
            try:
                clicked_switch = locator.first.evaluate(
                    """
                    el => {
                      if (!el || !el.classList || !el.classList.contains('el-switch__input')) return false;
                      const root = el.closest('.el-switch');
                      if (!root) return false;
                      const core = root.querySelector('.el-switch__core, .el-switch__action');
                      if (!core) return false;
                      core.scrollIntoView({ block: 'center', inline: 'center' });
                      core.click();
                      return true;
                    }
                    """
                )
                if clicked_switch:
                    return True, f"点击 {selector}（el-switch 可见区域）"
            except Exception as e:
                logger.debug("el-switch 通过 DOM 点击可见滑块失败，继续常规点击流程: %s", e)

        # 处理瞬时元素（如下拉菜单、弹出层等）
        # 「点击 XXX 下拉选项」场景：必须点击 el-option（li/role=option），不通过点击 combobox 激活，由上一步（如 fill）已展开下拉
        is_dropdown_option_click_by_intent = (
            intent and "下拉选项" in intent
            and ("el-select-dropdown__item" in selector or "role=option" in selector or "role=\"option\"" in selector)
        )
        # 保留基于选择器模式的判断（cascader、menuitem 等）
        is_dropdown_option_click = is_dropdown_option_click_by_intent or (
            "el-cascader-node" in selector
            or "role=menuitem" in selector
            or "role=\"menuitem\"" in selector
        )
        dropdown_keywords = ["下拉框", "下拉菜单", "dropdown", "下拉", "菜单项"]
        is_dropdown_intent = any(kw in intent for kw in dropdown_keywords)
        
        should_activate = False
        if not is_dropdown_option_click:
            try:
                locator.wait_for(state="visible", timeout=1000)
            except Exception:
                logger.info("元素不可见，可能是瞬时元素，尝试激活父容器或触发器")
                should_activate = True
        else:
            logger.debug("点击下拉选项场景：不激活瞬时元素，直接等待并点击选项（el-option/li）")
            # 但如果选项处于 hidden（下拉尚未展开），需要先展开下拉框再点击
            try:
                locator.wait_for(state="visible", timeout=300)
            except Exception:
                try:
                    trigger_sel = self._build_click_selector_for_dropdown_trigger(intent)
                    if trigger_sel:
                        logger.info("下拉选项不可见，先点击下拉触发器展开: %s", trigger_sel)
                        self.page.locator(self._normalize_xpath_selector(trigger_sel)).first.click(timeout=2000)
                        self.page.wait_for_timeout(200)
                except Exception as e:
                    logger.debug("下拉选项展开触发失败（继续尝试点击选项）: %s", e)
        
        if should_activate:
            activated = self._activate_transient_element(locator, selector)
            if activated:
                # 标记已激活瞬时元素，后续等待时间会更长
                self._transient_activated = True
        
        # 再次等待元素可见（如果之前激活了瞬时元素，需要更长的等待时间）
        try:
            # 如果之前激活了瞬时元素，等待时间应该更长
            wait_timeout = 3000 if hasattr(self, '_transient_activated') else 2000
            locator.wait_for(state="visible", timeout=wait_timeout)
            # 清除标记
            if hasattr(self, '_transient_activated'):
                delattr(self, '_transient_activated')
        except Exception as e:
            logger.warning(f"元素仍然不可见: {e}，尝试强制点击（可能不符合真实用户行为）")
            # 清除标记
            if hasattr(self, '_transient_activated'):
                delattr(self, '_transient_activated')
            # 若当前选中的是 span（如 el-button 内的 span），先尝试点击父级 button，常可解决 is-text 按钮不可见
            try:
                clicked = locator.evaluate("el => { const b = el.closest('button'); if (b) { b.click(); return true; } return false; }")
                if clicked:
                    return True, f"点击 {selector}（通过父级 button）"
            except Exception:
                pass

            # 作为最后手段，尝试 force 点击（但不推荐）
            try:
                locator.click(force=True, timeout=1000)
                return True, f"点击 {selector} (force)"
            except Exception as click_error:
                raise RuntimeError(f"无法点击元素 {selector}，元素可能不可见或不可交互: {click_error}")
        
        # 在点击前，检查是否有输入框处于焦点状态，如果有，确保其值未被清空
        # 这对于搜索按钮等场景很重要：确保输入框的值在点击前仍然存在
        try:
            active_element = self.page.evaluate("() => document.activeElement")
            if active_element:
                active_tag = self.page.evaluate("element => element.tagName?.toLowerCase()", active_element)
                if active_tag in ("input", "textarea"):
                    # 检查活动输入框是否有值
                    active_value = self.page.evaluate("element => element.value || ''", active_element)
                    expected_value = self.page.evaluate("element => element.getAttribute('data-expected-value') || ''", active_element)
                    
                    if expected_value and active_value != expected_value:
                        logger.warning(
                            f"活动输入框的值在点击前被清空: 期望 '{expected_value[:50]}...', 实际 '{active_value[:50]}...'。"
                            f"重新输入"
                        )
                        # 重新输入期望值
                        try:
                            # 使用 fill 重新输入
                            active_selector = self.page.evaluate("""
                                element => {
                                    if (element.id) return '#' + element.id;
                                    if (element.name) return `[name="${element.name}"]`;
                                    return null;
                                }
                            """, active_element)
                            
                            if active_selector:
                                active_locator = self.page.locator(active_selector)
                                active_locator.fill(expected_value)
                                self.page.wait_for_timeout(200)
                                # 验证
                                final_value = active_locator.evaluate("element => element.value || ''")
                                if final_value == expected_value:
                                    logger.info(f"成功恢复输入框的值: {expected_value[:50]}...")
                                else:
                                    logger.warning(f"恢复输入框的值失败: 期望 '{expected_value[:50]}...', 实际 '{final_value[:50]}...'")
                            else:
                                # 如果无法构建 selector，直接通过 evaluate 设置值
                                self.page.evaluate(
                                    "element => { element.value = arguments[0]; element.dispatchEvent(new Event('input', { bubbles: true })); element.dispatchEvent(new Event('change', { bubbles: true })); }",
                                    expected_value,
                                )
                                self.page.wait_for_timeout(200)
                                logger.info(f"通过 evaluate 恢复输入框的值: {expected_value[:50]}...")
                        except Exception as e:
                            logger.warning(f"恢复输入框的值失败: {e}")
                    elif active_value:
                        logger.debug(f"点击前检测到活动输入框，值为: {active_value[:50]}...")
        except Exception as e:
            logger.debug(f"检查活动输入框失败: {e}")
        
        # 最终点击阶段：针对指针被其他元素拦截（intercepts pointer events）增加兜底逻辑
        try:
            locator.click(timeout=3000)
            return True, f"点击 {selector}"

        except Exception as click_error:
            # 如果点击被其他元素（如 label/span）拦截，尝试点击更大的下拉/combobox 容器
            if "intercepts pointer events" in str(click_error):
                # 1) 优先尝试"最后一个匹配元素"，规避 XPath [1] 命中被遮罩层覆盖的旧节点
                try:
                    locator.last.click(timeout=1500)
                    return True, f"点击 {selector}（通过 last 匹配元素）"
                except Exception:
                    pass

                # 2) 若 selector 是 XPath 且包含 [1]，改写为 [last()] 再试
                try:
                    alt_selector = normalized_selector
                    if alt_selector.startswith("xpath="):
                        raw_xpath = alt_selector[len("xpath="):]
                        rewritten = raw_xpath
                        # 优先改写形如 (...) [1] 或 ...[1] 的末尾索引
                        rewritten = re.sub(r"\)\[1\]\s*$", r")[last()]", rewritten)
                        rewritten = re.sub(r"\[1\]\s*$", r"[last()]", rewritten)
                        if rewritten != raw_xpath:
                            last_sel = f"xpath={rewritten}"
                            self.page.locator(last_sel).first.click(timeout=1500)
                            return True, f"点击 {selector}（通过 XPath last() 重试）"
                except Exception:
                    pass

                try:
                    clicked = locator.evaluate(
                        """
                        el => {
                            const ancestors = [
                                el.closest('.el-select__wrapper'),
                                el.closest('.el-cascader'),
                                el.closest('.el-input__wrapper'),
                                el.closest('[role="combobox"]'),
                                el.closest('.el-select'),
                            ].filter(Boolean);
                            for (const a of ancestors) {
                                if (a && !a.hasAttribute('disabled')) {
                                    a.click();
                                    return true;
                                }
                            }
                            return false;
                        }
                        """
                    )
                    if clicked:
                        return True, f"点击 {selector}（通过下拉容器 ancestor）"
                except Exception:
                    pass
                # 3) 作为最后兜底：对"可见但被遮罩拦截"的元素尝试 force 点击
                try:
                    locator.click(force=True, timeout=1000)
                    return True, f"点击 {selector}（拦截后 force）"
                except Exception:
                    pass
            # 兜底失败则抛出原始错误
            raise RuntimeError(f"无法点击元素 {selector}，元素可能不可见或不可交互: {click_error}")
    
    def _activate_transient_element(self, locator: Locator, selector: str) -> bool:
        """
        激活瞬时元素（如下拉菜单、弹出层等）
        
        策略：
        1. 检测元素是否在弹出层中（dropdown、popover、menu 等）
        2. 找到触发器（trigger）元素
        3. 对触发器执行 hover 或 click 操作
        4. 等待弹出层显示
        
        Args:
            locator: 目标元素的 locator
            selector: 目标元素的 selector
        
        Returns:
            如果成功激活了瞬时元素返回 True，否则返回 False
        """
        try:
            # 1. 检测元素是否在弹出层中
            element_info = locator.evaluate("""
                element => {
                    let current = element;
                    let depth = 0;
                    const maxDepth = 15;
                    
                    while (current && depth < maxDepth) {
                        const classList = current.classList || [];
                        const className = (current.className && current.className.toString()) || '';
                        const role = current.getAttribute('role') || '';
                        const id = current.id || '';
                        const tag = current.tagName?.toLowerCase() || '';
                        
                        // 跳过「下拉选项」本身（li/option），避免用选项 id 当触发器，应继续向上找 listbox/下拉容器
                        const isOptionItem = (tag === 'li' && (role === 'option' || className.includes('el-select-dropdown__item')))
                            || (role === 'option' && tag !== 'menu');
                        if (isOptionItem) {
                            current = current.parentElement;
                            depth++;
                            continue;
                        }
                        
                        // 检查是否是弹出层容器
                        const isPopup = 
                            role === 'menu' || 
                            role === 'listbox' ||
                            role === 'dialog' ||
                            (className.includes('dropdown') && !className.includes('__item')) ||
                            className.includes('popover') ||
                            className.includes('popup') ||
                            className.includes('menu') ||
                            className.includes('popper') ||
                            className.includes('el-dropdown-menu') ||
                            className.includes('el-select-dropdown') ||
                            (id.includes('dropdown') && !id.includes('__item')) ||
                            id.includes('popover');
                        
                        if (isPopup) {
                            // 查找触发器（通常通过 aria-labelledby 或 data-* 属性关联）
                            const ariaLabelledBy = current.getAttribute('aria-labelledby');
                            const triggerId = ariaLabelledBy || 
                                            current.getAttribute('data-trigger-id') ||
                                            (id ? id.replace('-menu', '').replace('-dropdown', '').replace('-40', '').replace('-37', '') : null);
                            
                            return {
                                isInPopup: true,
                                popupElement: {
                                    id: id,
                                    className: className,
                                    role: role,
                                    tag: tag,
                                    ariaLabelledBy: ariaLabelledBy
                                },
                                triggerId: triggerId,
                                popupClass: className,
                                popupRole: role
                            };
                        }
                        
                        current = current.parentElement;
                        depth++;
                    }
                    
                    return { isInPopup: false };
                }
            """)
            
            if not element_info or not element_info.get("isInPopup"):
                logger.debug("元素不在弹出层中，跳过激活逻辑")
                return False
            
            # 2. 尝试找到并激活触发器
            trigger_id = element_info.get("triggerId")
            if trigger_id:
                try:
                    # 尝试通过 ID 找到触发器
                    trigger_selector = f"#{trigger_id}"
                    trigger_locator = self.page.locator(trigger_selector)
                    if trigger_locator.count() > 0:
                        logger.info(f"找到触发器: {trigger_selector}，执行 hover 操作")
                        trigger_locator.hover(timeout=1000)
                        # 等待弹出层显示（增加等待时间，确保下拉菜单完全展开）
                        self.page.wait_for_timeout(500)
                        # 等待目标元素可见
                        try:
                            locator.wait_for(state="visible", timeout=2000)
                            logger.info("激活瞬时元素后，目标元素已可见")
                            return True
                        except Exception as e:
                            logger.debug(f"激活瞬时元素后，目标元素仍不可见: {e}")
                            return False  # 激活后仍不可见，返回 False 以便调用方尝试其他策略
                except Exception:
                    pass
            
            # 3. 通过 aria-labelledby 查找触发器（最可靠的方式）
            try:
                popup_element = element_info.get("popupElement", {})
                if isinstance(popup_element, dict):
                    aria_labelledby = popup_element.get("ariaLabelledBy") or popup_element.get("aria-labelledby")
                else:
                    aria_labelledby = None
                
                if aria_labelledby:
                    trigger_selector = f"#{aria_labelledby}"
                    trigger_locator = self.page.locator(trigger_selector)
                    if trigger_locator.count() > 0:
                        logger.info(f"通过 aria-labelledby 找到触发器: {trigger_selector}，执行 hover 操作")
                        trigger_locator.hover(timeout=1000)
                        self.page.wait_for_timeout(500)
                        # 等待目标元素可见
                        try:
                            locator.wait_for(state="visible", timeout=2000)
                            logger.info("激活瞬时元素后，目标元素已可见")
                            return True
                        except Exception as e:
                            logger.debug(f"激活瞬时元素后，目标元素仍不可见: {e}")
                            return False  # 激活后仍不可见，返回 False 以便调用方尝试其他策略
            except Exception as e:
                logger.debug(f"通过 aria-labelledby 查找触发器失败: {e}")
            
            # 3.5 下拉选项场景（非「点击XXX下拉选项」时）：listbox/el-select-dropdown 用 combobox/wrapper 展开
            popup_role = (element_info.get("popupRole") or "") if element_info else ""
            popup_class = (element_info.get("popupClass") or "") if element_info else ""
            if popup_role == "listbox" or "el-select-dropdown" in (popup_class or ""):
                for trigger_sel in [
                    "[role='combobox']",
                    ".el-select__wrapper",
                    "div.el-select .el-select__wrapper",
                ]:
                    try:
                        trigger_locator = self.page.locator(trigger_sel)
                        if trigger_locator.count() > 0:
                            first_visible = trigger_locator.first
                            if first_visible.is_visible():
                                logger.info(f"下拉选项场景：通过 {trigger_sel} 点击展开下拉，执行 click 操作")
                                first_visible.click(timeout=2000)
                                self.page.wait_for_timeout(500)
                                try:
                                    locator.wait_for(state="visible", timeout=2000)
                                    logger.info("激活瞬时元素后，目标元素已可见")
                                    return True
                                except Exception as e:
                                    logger.debug(f"激活瞬时元素后，目标元素仍不可见: {e}")
                                return True
                    except Exception as e:
                        logger.debug(f"通过 %s 激活下拉失败: %s", trigger_sel, e)
            
            # 4. 如果找不到触发器，尝试通过常见模式查找
            # 查找页面中可能的下拉菜单触发器（"更多"按钮等）
            try:
                # 尝试通过文本"更多"或其他常见触发器文本查找
                trigger_candidates = [
                    "//span[contains(text(), '更多')]",
                    "//button[contains(text(), '更多')]",
                    "//*[contains(@class, 'dropdown-link')]",
                    "//*[contains(@class, 'el-dropdown-link')]",
                    "//*[@role='button' and contains(text(), '更多')]",
                ]
                
                for candidate in trigger_candidates:
                    try:
                        candidate_locator = self.page.locator(candidate)
                        count = candidate_locator.count()
                        if count > 0:
                            # 选择最接近目标元素的触发器（通常是第一个）
                            logger.info(f"找到候选触发器: {candidate} (共 {count} 个)，执行 hover 操作")
                            candidate_locator.first.hover(timeout=1000)
                            # 等待弹出层显示（增加等待时间）
                            self.page.wait_for_timeout(500)
                            # 等待目标元素可见
                            try:
                                locator.wait_for(state="visible", timeout=2000)
                                logger.info("激活瞬时元素后，目标元素已可见")
                                return True
                            except Exception as e:
                                logger.debug(f"激活瞬时元素后，目标元素仍不可见: {e}")
                                return False  # 激活后仍不可见，返回 False 以便调用方尝试其他策略
                    except Exception:
                        continue
            except Exception as e:
                logger.debug(f"通过常见模式查找触发器失败: {e}")
            
            # 5. 如果还是找不到，尝试通过元素位置推断
            # 查找目标元素附近的按钮或可点击元素
            try:
                nearby_trigger = locator.evaluate("""
                    element => {
                        // 向上查找最近的按钮或可点击元素
                        let current = element.parentElement;
                        let depth = 0;
                        const maxDepth = 10;
                        
                        while (current && depth < maxDepth) {
                            const tag = current.tagName?.toLowerCase();
                            const role = current.getAttribute('role') || '';
                            const className = current.className || '';
                            const text = current.textContent || '';
                            
                            // 查找按钮或可点击元素，且文本包含"更多"等关键词
                            if ((tag === 'button' || 
                                 tag === 'a' || 
                                 role === 'button' ||
                                 className.includes('btn') ||
                                 className.includes('trigger') ||
                                 className.includes('dropdown-link')) &&
                                (text.includes('更多') || 
                                 text.includes('操作') ||
                                 className.includes('dropdown'))) {
                                return {
                                    id: current.id,
                                    className: className,
                                    text: text.trim().substring(0, 20)
                                };
                            }
                            
                            current = current.parentElement;
                            depth++;
                        }
                        
                        return null;
                    }
                """)
                
                if nearby_trigger:
                    trigger_id = nearby_trigger.get("id")
                    if trigger_id:
                        trigger_selector = f"#{trigger_id}"
                        try:
                            trigger_locator = self.page.locator(trigger_selector)
                            if trigger_locator.count() > 0:
                                logger.info(f"通过位置推断找到触发器: {trigger_selector}，执行 hover 操作")
                                trigger_locator.hover(timeout=1000)
                                self.page.wait_for_timeout(500)
                                # 等待目标元素可见
                                try:
                                    locator.wait_for(state="visible", timeout=2000)
                                    logger.info("激活瞬时元素后，目标元素已可见")
                                    return True
                                except Exception as e:
                                    logger.debug(f"激活瞬时元素后，目标元素仍不可见: {e}")
                                    return False  # 激活后仍不可见，返回 False 以便调用方尝试其他策略
                        except Exception:
                            pass
            except Exception as e:
                logger.debug(f"通过位置推断查找触发器失败: {e}")
            
            logger.warning("无法找到触发器，元素可能无法通过 hover 激活")
            return False
            
        except Exception as e:
            logger.warning(f"激活瞬时元素失败: {e}")
            return False

    _CANDIDATE_SUMMARY_JS = """
    (el) => {
        const tag = el.tagName?.toLowerCase() || '';
        const ph = el.getAttribute('placeholder') || '';
        const nm = el.getAttribute('name') || '';
        const id = el.id || '';
        const role = el.getAttribute('role') || '';
        const aria = el.getAttribute('aria-label') || '';
        const tit = el.getAttribute('title') || '';
        let textPreview = '';
        try {
            textPreview = (el.innerText || el.textContent || '').trim().replace(/\\s+/g, ' ').slice(0, 120);
        } catch (e) {}
        const inputVal = (el.value !== undefined && el.value !== null ? String(el.value) : '').slice(0, 80);
        let labelText = '';
        const fi = el.closest('.el-form-item');
        if (fi) {
            const l = fi.querySelector('.el-form-item__label');
            if (l) labelText = (l.innerText || '').trim().slice(0, 120);
        }
        let inDialog = false;
        let dialogTitle = '';
        const dlg = el.closest('[role="dialog"], .el-dialog, .el-overlay-dialog, .el-drawer');
        if (dlg) {
            inDialog = true;
            const h = dlg.querySelector('.el-dialog__title, .el-drawer__header');
            if (h) dialogTitle = (h.innerText || '').trim().slice(0, 80);
        }
        const rect = el.getBoundingClientRect();
        const st = window.getComputedStyle(el);
        const visible = rect.width > 0 && rect.height > 0 && st.visibility !== 'hidden' && st.display !== 'none';
        return {
            tag, placeholder: ph, name: nm, id, role, aria_label: aria, title: tit,
            text_preview: textPreview, value_preview: inputVal, form_item_label: labelText,
            in_dialog: inDialog, dialog_hint: dialogTitle, visible,
            bbox: { x: Math.round(rect.x), y: Math.round(rect.y), w: Math.round(rect.width), h: Math.round(rect.height) }
        };
    }
    """

    def _collect_interaction_candidate_summaries(
        self, base_locator: Locator, count: int, max_n: int = 25
    ) -> List[Dict[str, Any]]:
        """从同一 selector 的多个匹配节点中抽取可给 LLM 的上下文摘要。"""
        n = min(count, max_n)
        out: List[Dict[str, Any]] = []
        for i in range(n):
            try:
                info = base_locator.nth(i).evaluate(self._CANDIDATE_SUMMARY_JS)
                if isinstance(info, dict):
                    info = dict(info)
                    info["index"] = i
                    out.append(info)
            except Exception as e:
                logger.debug("收集候选元素 %d 摘要失败: %s", i, e)
        return out

    def _llm_choose_candidate_index(
        self,
        *,
        action_type: str,
        intent: str,
        value_preview: str,
        selector: str,
        candidates: List[Dict[str, Any]],
    ) -> Optional[int]:
        """将候选列表交给 LLM，返回其选择的 index；失败返回 None。"""
        er = getattr(self, "element_resolver", None)
        client = getattr(er, "llm_client", None) if er is not None else None
        llm = getattr(client, "llm", None) if client is not None else None
        if not llm or not candidates:
            return None
        valid_indices = {c["index"] for c in candidates if isinstance(c.get("index"), int)}
        if not valid_indices:
            return None
        system = (
            "你是 Web UI 自动化测试中的元素消歧助手。根据「操作类型」「操作步骤描述」和候选元素列表"
            "（含标签、placeholder、表单项标签、可见文案、是否在弹窗中等），选出最符合描述的一个元素。\n"
            "只输出一个 JSON 对象，不要其他文字：{\"chosen_index\": 整数}。"
            "chosen_index 必须为候选列表中某个对象的 index 字段，不得编造。"
        )
        user_obj: Dict[str, Any] = {
            "action_type": action_type,
            "intent": intent or "",
            "selector": selector,
            "candidates": candidates,
        }
        if action_type == "fill":
            user_obj["value_to_input"] = value_preview
        user = json.dumps(user_obj, ensure_ascii=False)
        try:
            raw = llm.chat(prompt=user, system_prompt=system)
            parsed = client._extract_json(raw)
            idx = parsed.get("chosen_index")
            if isinstance(idx, str) and idx.isdigit():
                idx = int(idx)
            if isinstance(idx, int) and idx in valid_indices:
                return idx
            logger.warning("LLM 消歧返回无效 chosen_index=%r，合法集合=%s", idx, sorted(valid_indices))
        except Exception as e:
            logger.warning("LLM 候选消歧调用或解析失败: %s", e)
        return None

    def _disambiguate_multi_match_locator(
        self,
        locator: Locator,
        count: int,
        selector: str,
        intent: str,
        action_type: str,
        value: Any = None,
    ) -> Tuple[Locator, int]:
        """
        selector 命中多个节点时，收集摘要并请求 LLM 选择下标；无 LLM 或失败时回退为第一个。
        返回 (定位到单个节点的 locator, 选用的从 0 开始的下标)。
        """
        if count <= 1:
            return locator, 0
        if count > 25:
            logger.info(
                "selector 匹配 %d 个元素，仅将前 25 个提交 LLM 消歧: %s",
                count,
                selector,
            )
        candidates = self._collect_interaction_candidate_summaries(locator, count, max_n=25)
        if not candidates:
            logger.warning("多匹配但无法收集候选摘要，使用第一个 | count=%d | %s", count, selector)
            return locator.first, 0
        value_preview = ""
        if value is not None:
            value_preview = str(value)[:200]
        idx = self._llm_choose_candidate_index(
            action_type=action_type,
            intent=intent,
            value_preview=value_preview,
            selector=selector,
            candidates=candidates,
        )
        if idx is None:
            logger.warning(
                "多匹配 LLM 消歧未得到有效结果，使用第一个 | count=%d | %s",
                count,
                selector,
            )
            return locator.first, 0
        logger.info(
            "selector 匹配 %d 个元素，经 LLM 消歧选用下标 %d: %s",
            count,
            idx,
            selector,
        )
        return locator.nth(idx), idx
    
    def _recover_lost_fill_values(self) -> None:
        """
        全局恢复：基于内存中的 fill 历史记录，检查页面上对应输入框的值是否丢失，
        如果丢失则自动重填。

        与 data-expected-value 属性方案不同，此方法不依赖 DOM 属性，
        而是使用 dispatcher 内存中的 _fill_history 列表来追踪已执行的 fill 操作，
        因此即使 Vue 重渲染替换了整个 DOM 节点也能正常工作。
        """
        if not hasattr(self, "_fill_history") or not self._fill_history:
            return

        try:
            # 构建每个输入框的最新期望值映射
            expected_map: Dict[str, str] = {}
            for item in self._fill_history:
                key = self._fill_key(item)
                if key:
                    expected_map[key] = item["value"]

            if not expected_map:
                return

            # 扫描页面上所有 input/textarea（不限必填），匹配 fill_history 中的字段
            fill_keys_json = json.dumps(list(expected_map.keys()), ensure_ascii=False)
            current_fields = self.page.evaluate(f"""(fillKeys) => {{
                const keySet = new Set(fillKeys);
                const results = [];
                document.querySelectorAll(
                    'input:not([type="hidden"]):not([type="checkbox"]):not([type="radio"]),'
                    + 'textarea'
                ).forEach(el => {{
                    const ph = (el.getAttribute('placeholder') || '').trim();
                    const name = (el.getAttribute('name') || '').trim();
                    const id = (el.id || '').trim();
                    const al = (el.getAttribute('aria-label') || '').trim();
                    // 构建 key
                    const parts = [];
                    if (ph) parts.push('ph:' + ph);
                    if (name) parts.push('n:' + name);
                    if (id) parts.push('id:' + id);
                    if (al) parts.push('al:' + al);
                    const key = parts.join('|') || null;
                    // 只返回 fill_history 中存在且当前值为空的字段
                    if (key && keySet.has(key)) {{
                        results.push({{
                            key: key,
                            placeholder: ph,
                            name: name,
                            id: id,
                            value: (el.value || '').trim(),
                            tag: el.tagName.toLowerCase()
                        }});
                    }}
                }});
                return results;
            }}""", list(expected_map.keys()))

            for field in current_fields:
                key = field.get("key", "")
                if key not in expected_map:
                    continue
                expected = expected_map[key]
                current = field.get("value", "")
                if current == expected:
                    continue  # 值还在，无需恢复
                if current and not expected.startswith(current):
                    continue  # 有不同的值，不覆盖

                # 值丢失，执行重填
                sel = self._build_recovery_selector(field)
                if not sel:
                    continue

                locator = self.page.locator(sel).first
                try:
                    locator.wait_for(state="attached", timeout=2000)
                    locator.fill(expected)
                    locator.evaluate("""el => {
                        el.dispatchEvent(new Event('input', { bubbles: true }));
                        el.dispatchEvent(new Event('change', { bubbles: true }));
                    }""")
                    self.page.wait_for_timeout(150)
                    logger.info(
                        "recover_fill: 恢复输入框值 | key=%s | sel=%s | expected=%s | previous=%s",
                        key, sel, expected[:30], current[:30],
                    )
                except Exception as e:
                    logger.warning("recover_fill: 恢复失败 | key=%s | sel=%s | err=%s", key, sel, e)

        except Exception as e:
            logger.debug("recover_fill: 全局扫描失败 | err=%s", e)

    # -- fill history tracking helpers --

    def _fill_key(self, item: dict) -> str:
        """根据 fill 记录生成唯一 key（优先 placeholder，次 name，次 id）。"""
        ph = (item.get("placeholder") or "").strip()
        name = (item.get("name") or "").strip()
        fid = (item.get("id") or "").strip()
        if ph:
            return f"ph:{ph}"
        if name:
            return f"n:{name}"
        if fid:
            return f"id:{fid}"
        return ""

    def _fill_field_key(self, field: dict) -> str:
        """根据页面字段属性生成与 _fill_key 兼容的 key。"""
        ph = (field.get("placeholder") or "").strip()
        name = (field.get("name") or "").strip()
        fid = (field.get("id") or "").strip()
        if ph:
            return f"ph:{ph}"
        if name:
            return f"n:{name}"
        if fid:
            return f"id:{fid}"
        return ""

    def _build_recovery_selector(self, field: dict) -> Optional[str]:
        """根据页面字段属性构建 CSS 选择器。"""
        ph = field.get("placeholder", "").strip()
        name = field.get("name", "").strip()
        fid = field.get("id", "").strip()
        tag = field.get("tag", "input")
        if fid:
            return f"#{fid}"
        if name:
            return f'{tag}[name="{name}"]'
        if ph:
            return f'{tag}[placeholder="{ph}"]'
        return None

    def _handle_fill(self, selector: str, value: Any, intent: str = "") -> Tuple[bool, str]:
        """处理 fill 动作"""
        logger.info("开始执行 fill 动作 | selector=%s | value=%s", selector, str(value)[:50] if value else "")
        normalized_selector = self._normalize_xpath_selector(selector)
        locator = self.page.locator(normalized_selector)
        count = locator.count()
        if count == 0:
            raise RuntimeError(f"未找到元素: selector={selector}, count=0")
        if count > 1:
            locator, chosen = self._disambiguate_multi_match_locator(
                locator, count, selector, intent, "fill", value
            )
        else:
            chosen = 0
        
        logger.debug(
            "fill 动作元素定位成功 | selector=%s | match_count=%d | chosen_index=%d",
            normalized_selector,
            count,
            chosen,
        )
        locator.wait_for(state="attached", timeout=3000)
        
        # 验证元素类型：fill 操作只能用于可输入元素
        try:
            tag_name = locator.evaluate("element => element.tagName.toLowerCase()")
            input_type = locator.evaluate("element => element.type?.toLowerCase() || ''")
            role = locator.evaluate("element => element.getAttribute('role')?.toLowerCase() || ''")
            contenteditable = locator.evaluate("element => element.contentEditable === 'true'")
            
            # 检查是否为可输入元素
            is_input_element = (
                tag_name in ("input", "textarea") or
                role == "textbox" or
                contenteditable
            )
            
            # 如果是 input，排除不可输入的 type
            if tag_name == "input" and input_type in ("button", "submit", "reset", "checkbox", "radio", "file", "image"):
                raise RuntimeError(
                    f"元素类型不匹配：fill 操作不能用于 input[type='{input_type}']。"
                    f"selector={selector}, tag={tag_name}, type={input_type}"
                )
            
            if not is_input_element:
                raise RuntimeError(
                    f"元素类型不匹配：fill 操作只能用于 input、textarea、[contenteditable] 或 [role='textbox']。"
                    f"selector={selector}, tag={tag_name}, role={role}, contenteditable={contenteditable}"
                )
        except Exception as e:
            if isinstance(e, RuntimeError):
                raise
            # 如果验证失败但不影响执行，记录警告
            logger.warning("元素类型验证失败，继续尝试 fill: %s", e)
        
        value_str = str(value) if value is not None else ""
        
        # 改进的输入策略：确保输入框正确接收值
        # 1. 先点击输入框聚焦
        try:
            locator.click(timeout=1000)
        except Exception:
            # 如果点击失败，尝试 focus
            try:
                locator.focus(timeout=1000)
            except Exception:
                logger.warning("无法聚焦输入框，继续尝试输入")
        
        # 2. 清空现有内容（如果存在）
        try:
            locator.clear(timeout=1000)
        except Exception:
            # 如果 clear 失败，尝试 select all + delete
            try:
                locator.evaluate("element => { element.select(); element.value = ''; }")
            except Exception:
                logger.warning("无法清空输入框，继续尝试输入")
        
        # 3. 使用 fill 方法输入（fill 会触发 input 和 change 事件）
        logger.debug("开始执行 fill 输入 | value=%s", value_str[:50])
        locator.fill(value_str)
        logger.debug("fill 输入完成")

        # 3.5 触发框架级事件，确保 Vue/React 的 v-model / state 同步更新
        # Playwright fill 只触发原生 input+change，但 Vue 2 的 v-model 编译后
        # 只响应 InputEvent（非普通 Event），dispatchEvent(new Event) 会被跳过。
        # 当组件重渲染时，Vue 用 data model 覆盖 DOM，导致 fill 的值丢失。
        try:
            locator.evaluate("""el => {
                // 1) InputEvent（Vue 2 v-model 编译后的处理器只认这个）
                el.dispatchEvent(new InputEvent('input', { bubbles: true, inputType: 'insertText', data: el.value }));
                // 2) compositionend（中文输入法场景，el-input 内部监听此事件才更新 model）
                el.dispatchEvent(new CompositionEvent('compositionend', { bubbles: true, data: el.value }));
                // 3) change
                el.dispatchEvent(new Event('change', { bubbles: true }));
                // 4) blur（el-input 在 blur 时同步 nativeInputValue）
                el.dispatchEvent(new FocusEvent('blur', { bubbles: true }));

                // 5) 直接通过 Vue 组件实例写入 v-model
                try {
                    // 找到 el-input 组件实例（而非 form-item）
                    var target = el.closest('.el-input') || el.closest('[class*="el-input"]');
                    if (!target) target = el.parentElement;
                    var vm = target && (target.__vue__ || target.__vueParentComponent);
                    if (vm) {
                        // 向上找到持有 v-model 绑定值的父组件并 $emit
                        var comp = vm;
                        while (comp) {
                            if (comp.$emit && comp.$options && comp.$options.model && comp.$options.model.event === 'input') {
                                comp.$emit('input', el.value);
                                break;
                            }
                            // 兜底：直接对最近的 el-input 组件 emit
                            if (comp.$options && comp.$options.name === 'ElInput') {
                                comp.$emit('input', el.value);
                                break;
                            }
                            comp = comp.$parent;
                        }
                        // 最终兜底：直接 $emit 到第一个有 _props 的父组件
                        if (!comp) {
                            var p = vm.$parent;
                            while (p) {
                                if (p._props || p.$emit) { p.$emit('input', el.value); break; }
                                p = p.$parent;
                            }
                        }
                    }
                } catch (_) {}
            }""")
        except Exception as e:
            logger.debug("fill 框架级事件触发失败（不影响主流程）: %s", e)

        # 4. 等待一小段时间让框架处理输入事件
        self.page.wait_for_timeout(200)
        
        # 5. 验证输入是否成功，并确保值稳定
        try:
            current_value = locator.evaluate("element => element.value || ''")
            if current_value != value_str:
                logger.warning(
                    f"输入值验证失败: 期望 '{value_str[:50]}...', 实际 '{current_value[:50]}...'。"
                    f"尝试使用 type 方法重新输入"
                )
                # 如果 fill 失败，尝试使用 type（模拟真实键盘输入，会触发更多事件）
                locator.clear()
                locator.type(value_str, delay=10)  # 添加小延迟模拟真实输入
                # 再次验证
                self.page.wait_for_timeout(200)
                current_value = locator.evaluate("element => element.value || ''")
                if current_value != value_str:
                    logger.error(
                        f"输入失败: 最终值仍不匹配。期望 '{value_str[:50]}...', 实际 '{current_value[:50]}...'"
                    )
        except Exception as e:
            logger.warning(f"验证输入值失败: {e}")
        
        # 6. 确保输入框保持焦点，防止某些框架在失去焦点时清空值
        # 等待输入事件完全处理完成
        self.page.wait_for_timeout(100)
        
        # 7. 最终验证：确保值仍然存在（防止某些框架在延迟后清空）
        try:
            final_value = locator.evaluate("element => element.value || ''")
            if final_value != value_str:
                logger.warning(
                    f"输入值在延迟后被清空: 期望 '{value_str[:50]}...', 实际 '{final_value[:50]}...'。"
                    f"重新输入"
                )
                # 重新输入
                locator.fill(value_str)
                self.page.wait_for_timeout(200)
                # 再次验证
                final_value = locator.evaluate("element => element.value || ''")
                if final_value != value_str:
                    logger.error(
                        f"重新输入后值仍不匹配: 期望 '{value_str[:50]}...', 实际 '{final_value[:50]}...'"
                    )
        except Exception as e:
            logger.warning(f"最终验证输入值失败: {e}")
        
        # 注意：不在这里触发 blur，因为某些框架在失去焦点时会清空无效输入
        # blur 会在点击其他元素（如搜索按钮）时自然触发
        # 但我们需要确保在点击前值仍然存在
        
        # 8. 在输入框上存储期望值（作为备份），以便在点击前验证
        try:
            locator.evaluate(
                "element => element.setAttribute('data-expected-value', arguments[0])",
                value_str[:100],
            )
        except Exception:
            pass

        # 9. 记录到内存级 fill 历史（即使 DOM 节点被框架替换也能恢复）
        try:
            field_attrs = locator.evaluate("""el => ({
                placeholder: (el.getAttribute('placeholder') || '').trim(),
                name: (el.getAttribute('name') || '').trim(),
                id: (el.id || '').trim(),
            })""")
            self._fill_history.append({
                "value": value_str,
                "placeholder": field_attrs.get("placeholder", ""),
                "name": field_attrs.get("name", ""),
                "id": field_attrs.get("id", ""),
            })
        except Exception:
            pass
        
        result_message = f"输入 {value_str[:50]}... -> {selector}"
        logger.info("fill 动作执行完成 | %s", result_message)
        return True, result_message
    
    def _handle_assert_text(self, selector: str, value: Any, intent: str = "") -> Tuple[bool, str]:
        """处理 assert_text 动作。intent 用于识别「无X/不包含」类否定断言。"""
        # 否定断言优先：验证页面「无/不存在」某文本（如：无"上传失败"提示、验证页面不存在请求失败提示）
        if value and intent and any(kw in intent for kw in ["无", "不包含", "没有", "不显示", "不存在"]):
            return self._handle_assert_text_negative(value)

        # Toast 场景：如果 selector 是特殊标识，直接进行页面文本搜索
        if selector == "TOAST_SEARCH":
            return self._handle_toast_assert(value)

        selector = self._normalize_xpath_selector(selector)
        locator = self.page.locator(selector)
        count = locator.count()
        if count == 0:
            raise RuntimeError(f"未找到元素: selector={selector}, count=0")
        if count > 1:
            logger.info("selector 匹配 %d 个元素，使用第一个: %s", count, selector)
            locator = locator.first
        
        # 对于文本断言，只需要等待元素附加到 DOM，不需要等待可见
        # 因为某些元素可能被 CSS 隐藏但仍包含文本内容（如表格单元格、折叠内容等）
        locator.wait_for(state="attached", timeout=3000)
        
        # 等待页面稳定（可能刚执行了搜索等操作，需要等待结果加载）
        self._wait_dom_stable(timeout=2000)
        
        # 优先使用 textContent 获取完整文本（包括被 CSS 截断的部分）
        # 如果 textContent 不可用，回退到 inner_text()
        try:
            text = locator.evaluate("element => element.textContent || element.innerText || ''")
        except Exception:
            text = locator.inner_text()
        
        if not value:
            return False, f"断言失败: 期望文本为空"
        
        value_str = str(value).strip()
        text_str = text.strip() if text else ""
        
        def _norm_ws(s: str) -> str:
            return " ".join((s or "").split())
        
        # 完全匹配
        if value_str in text_str:
            return True, f"断言通过: {value_str}"
        # 空格归一化后匹配（如 共1条 vs 共 1 条）
        if _norm_ws(value_str) == _norm_ws(text_str) or _norm_ws(value_str) in _norm_ws(text_str):
            return True, f"断言通过（空格归一化）: {value_str}"
        
        # 部分匹配：如果期望文本的前缀在元素文本中，也认为匹配
        # 这可以处理文本被截断的情况（如 CSS text-overflow: ellipsis）
        if len(value_str) > 10:  # 只对较长的文本进行部分匹配
            # 尝试匹配前 80% 的文本
            prefix_length = int(len(value_str) * 0.8)
            value_prefix = value_str[:prefix_length]
            if value_prefix in text_str:
                logger.info(f"部分匹配成功: 期望文本的前缀 '{value_prefix}' 在元素文本中找到")
                return True, f"断言通过（部分匹配）: {value_str[:50]}..."
        
        # 如果当前元素不匹配，尝试在页面中搜索包含期望文本的元素
        # 这可以处理元素解析器选择了错误元素的情况
        logger.warning(
            f"当前元素文本不匹配: 期望 '{value_str[:50]}...', 实际 '{text_str[:50]}...'。"
            f"尝试在页面中搜索包含期望文本的元素"
        )
        
        try:
            # 使用 XPath 在页面中搜索包含期望文本的元素
            # XPath 字符串转义：混合引号使用 concat()
            truncated = value_str[:50]
            if "'" not in truncated:
                value_escaped = truncated
                search_selector = f"//*[contains(text(), '{value_escaped}')]"
            elif '"' not in truncated:
                value_escaped = truncated
                search_selector = f'//*[contains(text(), "{value_escaped}")]'
            else:
                # 同时含单双引号，用 concat 拼接
                parts = truncated.split("'")
                concat_parts = ",\"'\",".join(f"'{p}'" for p in parts)
                search_selector = f"//*[contains(text(), concat({concat_parts}))]"
            
            matching_elements = self.page.locator(search_selector).all()
            if matching_elements:
                # 验证找到的元素是否包含期望文本
                for elem_locator in matching_elements[:5]:  # 只检查前5个
                    try:
                        elem_text = elem_locator.evaluate("element => element.textContent || element.innerText || ''")
                        if value_str in elem_text or (len(value_str) > 10 and value_str[:int(len(value_str) * 0.8)] in elem_text):
                            logger.info(f"在页面中找到包含期望文本的元素，断言通过")
                            return True, f"断言通过（在页面中找到匹配元素）: {value_str[:50]}..."
                        if _norm_ws(value_str) in _norm_ws(elem_text):
                            logger.info(f"在页面中找到匹配元素（空格归一化），断言通过")
                            return True, f"断言通过（在页面中找到匹配元素）: {value_str[:50]}..."
                    except Exception:
                        continue
        except Exception as e:
            logger.debug(f"页面搜索失败: {e}")
        
        return False, f"断言失败: 未在 {selector} 找到文本 {value_str}。实际文本: {text_str[:100]}..."
    
    def _handle_assert_text_negative(self, value: Any) -> Tuple[bool, str]:
        """处理否定断言：验证页面中不包含指定文本（如：无\"上传失败\"提示）。"""
        if not value:
            return False, "否定断言失败: 期望不出现的文本为空"
        value_str = str(value).strip()
        self._wait_dom_stable(timeout=3000)
        try:
            page_text = self.page.inner_text("body")
            if value_str not in page_text:
                return True, f"断言通过: 页面无「{value_str}」"
            return False, f"断言失败: 页面不应出现「{value_str}」，但已找到"
        except Exception as e:
            logger.warning("否定断言执行失败: %s", e)
            return False, f"否定断言失败: {e}"
    
    def _handle_toast_assert(self, value: Any) -> Tuple[bool, str]:
        """
        处理 Toast 提示验证（不依赖具体元素定位，直接搜索页面文本）
        
        Args:
            value: 期望的文本内容
        
        Returns:
            (success, message) 元组
        """
        if not value:
            return False, "Toast 断言失败: 期望文本为空"
        
        value_str = str(value).strip()
        
        # 等待一小段时间，确保 toast 已经显示
        self.page.wait_for_timeout(500)
        
        # 等待页面稳定
        self._wait_dom_stable(timeout=1000)
        
        try:
            # 获取页面所有可见文本
            page_text = self.page.inner_text("body")
            
            # 检查期望文本是否完全匹配（精确匹配）
            if value_str in page_text:
                # 进一步验证：查找包含该文本的元素，确保文本完全匹配
                # 使用 XPath 搜索包含精确文本的元素
                value_escaped = self._escape_xpath_string(value_str)
                search_selector = f'//*[normalize-space(text())={value_escaped}]'
                
                matching_elements = self.page.locator(search_selector).all()
                if matching_elements:
                    # 验证找到的元素文本是否完全匹配
                    for elem_locator in matching_elements[:10]:  # 检查前10个匹配元素
                        try:
                            elem_text = elem_locator.evaluate("element => element.textContent || element.innerText || ''").strip()
                            if elem_text == value_str:
                                logger.info(f"Toast 断言通过: 在页面中找到完全匹配的文本 '{value_str}'")
                                return True, f"Toast 断言通过: {value_str}"
                        except Exception:
                            continue
                
                # 如果找不到完全匹配的元素，但页面文本包含期望文本，也认为通过
                # 这可以处理 toast 文本可能被包装在其他元素中的情况
                logger.info(f"Toast 断言通过: 页面文本包含 '{value_str}'")
                return True, f"Toast 断言通过: {value_str}"
            
            return False, f"Toast 断言失败: 页面中未找到文本 '{value_str}'"
        except Exception as e:
            logger.warning(f"Toast 断言执行失败: {e}")
            return False, f"Toast 断言失败: {e}"
    
    def _assert_count_matches(
        self, actual: int, expected_int: int, operator: str, label: str
    ) -> Tuple[bool, str]:
        ok = _compare_assert_count(actual, expected_int, operator)
        return _count_assert_result(ok, actual, expected_int, operator, label)

    def _handle_assert_count(self, selector: str, value: Any, extra: Dict[str, Any], intent: str = "") -> Tuple[bool, str]:
        """处理 assert_count 动作"""
        extra = extra or {}
        # 检查是否是分页总数验证场景
        is_pagination_count = any(kw in intent for kw in ["分页", "总数", "总条数", "总记录"])
        use_relative_pagination = value == -1 and is_pagination_count
        
        # 如果 value 是 -1 且涉及分页，表示需要从初始值计算（减少1）
        if use_relative_pagination:
            # 先获取当前总数
            current_count = self._get_current_count(selector, intent)
            if current_count is None:
                return False, "无法获取当前分页总数"
            
            # 如果还没有记录初始值，记录当前值作为初始值
            # 注意：首次记录时，期望值应该是当前值（因为还没有执行删除操作）
            if "initial_count" not in self.case_state:
                self.case_state["initial_count"] = current_count
                logger.info(f"记录初始分页总数: {current_count}，当前期望值: {current_count} (还未执行删除操作)")
                expected_int = current_count
            else:
                # 从初始值计算期望值（减少1）
                initial_count = self.case_state.get("initial_count")
                if not isinstance(initial_count, (int, float)):
                    return False, "分页总数状态异常，无法计算期望值"
                expected_int = initial_count - 1
                logger.info(f"使用相对值验证: 初始总数={initial_count}, 期望总数={expected_int} (减少1)")
        else:
            # 正常处理：使用提供的期望值
            expected = extra.get("count") or value
            try:
                expected_int = int(expected)
            except Exception:
                return False, f"断言失败: 期望数量非法 {expected}"
            
            # 如果是分页总数验证且还没有记录初始值，记录当前值
            if is_pagination_count and "initial_count" not in self.case_state:
                current_count = self._get_current_count(selector, intent)
                if current_count is not None:
                    self.case_state["initial_count"] = current_count
                    logger.info(f"记录初始分页总数: {current_count}")

        # [2026-06-16 新增] 分页 value:-1 相对等于特例；其余走 extra.operator（默认 eq）
        operator = "eq" if use_relative_pagination else _parse_count_operator(extra)
        
        # 等待页面稳定
        self._wait_dom_stable(timeout=2000)
        
        selector = self._normalize_xpath_selector(selector)
        locator = self.page.locator(selector)
        locator.wait_for(state="attached", timeout=3000)
        
        # 检测元素类型，智能处理不同类型的数量断言
        try:
            element_info = locator.first.evaluate("""
                element => {
                    const tag = element.tagName?.toLowerCase() || '';
                    const className = element.className || '';
                    const role = element.getAttribute('role') || '';
                    const text = element.textContent || '';
                    
                    return {
                        tag: tag,
                        className: className,
                        role: role,
                        text: text.trim().substring(0, 100)
                    };
                }
            """)
            
            tag = element_info.get("tag", "")
            className = element_info.get("className", "")
            role = element_info.get("role", "")
            
            # 如果是分页控件（ul.el-pager 等），应该提取总页数而不是统计 ul 的数量
            if tag == "ul" and ("pager" in className.lower() or "pagination" in className.lower()):
                try:
                    # 尝试从分页控件中提取总页数
                    # 通常总页数显示在最后一个页码按钮中，或者通过 aria-label 等属性
                    total_pages = locator.evaluate("""
                        element => {
                            // 查找所有页码按钮
                            const pageButtons = element.querySelectorAll('li.number, li[aria-label*="页"], button[aria-label*="页"]');
                            if (pageButtons.length > 0) {
                                // 获取最后一个页码按钮的文本
                                const lastButton = pageButtons[pageButtons.length - 1];
                                const text = lastButton.textContent?.trim() || '';
                                const pageNum = parseInt(text);
                                if (!isNaN(pageNum) && pageNum > 0) {
                                    return pageNum;
                                }
                            }
                            
                            // 尝试从文本中提取（如 "1 2 3 4 5 173"）
                            const allText = element.textContent || '';
                            const numbers = allText.match(/\\d+/g);
                            if (numbers && numbers.length > 0) {
                                const maxNum = Math.max(...numbers.map(n => parseInt(n)));
                                if (maxNum > 0) {
                                    return maxNum;
                                }
                            }
                            
                            return null;
                        }
                    """)
                    
                    if total_pages is not None:
                        # [2026-06-16 前] if total_pages == expected_int: return True, ...
                        # [2026-06-16 前] return False, f"分页总数断言失败: 期望 {expected_int}, 实际 {total_pages}"
                        return self._assert_count_matches(
                            int(total_pages), expected_int, operator, "分页总数"
                        )
                except Exception as e:
                    logger.debug(f"从分页控件提取总页数失败: {e}，回退到统计元素数量")
            
            # 如果是表格行容器（tbody），统计行数
            if tag == "tbody":
                try:
                    row_count = locator.evaluate("element => element.querySelectorAll('tr').length")
                    # [2026-06-16 前] if row_count == expected_int: return True, ...
                    # [2026-06-16 前] return False, f"表格行数断言失败: 期望 {expected_int}, 实际 {row_count}"
                    return self._assert_count_matches(
                        int(row_count), expected_int, operator, "表格行数"
                    )
                except Exception:
                    pass
            
            # 如果是列表容器（ul、ol），统计子项数量
            if tag in ("ul", "ol"):
                try:
                    # 统计直接子元素 li 的数量
                    item_count = locator.evaluate("element => element.querySelectorAll(':scope > li').length")
                    # [2026-06-16 前] if item_count == expected_int: return True, ...
                    # [2026-06-16 前] return False, f"列表项数断言失败: 期望 {expected_int}, 实际 {item_count}"
                    return self._assert_count_matches(
                        int(item_count), expected_int, operator, "列表项数"
                    )
                except Exception:
                    pass
            
        except Exception as e:
            logger.debug(f"智能数量检测失败: {e}，回退到标准统计方式")
        
        # 标准方式：统计 selector 匹配的元素数量
        # 判断是否是 xpath（以 // 或 xpath= 开头）
        is_xpath = selector.startswith("//") or selector.startswith("/html") or selector.startswith("xpath=")
        if is_xpath:
            # 使用 locator 处理 xpath
            elements = locator.all()
            actual = len(elements)
        else:
            # 使用 CSS 选择器
            elements = self.page.locator(selector).all()
            actual = len(elements)
        
        # [2026-06-16 前] if actual == expected_int: return True, f"数量断言通过: {actual}"
        # [2026-06-16 前] return False, f"数量断言失败: 期望 {expected_int}, 实际 {actual}"
        return self._assert_count_matches(actual, expected_int, operator, "数量")
    
    def _get_current_count(self, selector: str, intent: str) -> Optional[int]:
        """
        获取当前分页总数
        
        Args:
            selector: 选择器
            intent: 动作意图
        
        Returns:
            当前总数，如果无法获取返回 None
        """
        try:
            self._wait_dom_stable(timeout=2000)
            normalized_selector = self._normalize_xpath_selector(selector)
            locator = self.page.locator(normalized_selector)
            locator.wait_for(state="attached", timeout=3000)
            
            # 检测元素类型，智能处理分页控件
            element_info = locator.first.evaluate("""
                element => {
                    const tag = element.tagName?.toLowerCase() || '';
                    const className = element.className || '';
                    return { tag: tag, className: className };
                }
            """)
            
            tag = element_info.get("tag", "")
            className = element_info.get("className", "")
            
            # 如果是分页控件，提取总页数
            if tag == "ul" and ("pager" in className.lower() or "pagination" in className.lower()):
                try:
                    total_pages = locator.evaluate("""
                        element => {
                            const pageButtons = element.querySelectorAll('li.number, li[aria-label*="页"], button[aria-label*="页"]');
                            if (pageButtons.length > 0) {
                                const lastButton = pageButtons[pageButtons.length - 1];
                                const text = lastButton.textContent?.trim() || '';
                                const pageNum = parseInt(text);
                                if (!isNaN(pageNum) && pageNum > 0) {
                                    return pageNum;
                                }
                            }
                            const allText = element.textContent || '';
                            const numbers = allText.match(/\\d+/g);
                            if (numbers && numbers.length > 0) {
                                const maxNum = Math.max(...numbers.map(n => parseInt(n)));
                                if (maxNum > 0) {
                                    return maxNum;
                                }
                            }
                            return null;
                        }
                    """)
                    if total_pages is not None:
                        return total_pages
                except Exception:
                    pass
            
            # 其他情况，返回元素数量
            return locator.count()
        except Exception as e:
            logger.debug(f"获取当前总数失败: {e}")
            return None
    
    def _handle_assert_table(self, selector: str, value: Any, extra: Dict[str, Any]) -> Tuple[bool, str]:
        """处理 assert_table 动作"""
        normalized_selector = self._normalize_xpath_selector(selector)
        table: Locator = self.page.locator(normalized_selector)
        count = table.count()
        if count == 0:
            raise RuntimeError(f"未找到表格元素: selector={selector}, count=0")
        if count > 1:
            logger.info("selector 匹配 %d 个表格元素，使用第一个: %s", count, selector)
            table = table.first
        
        # 对于表格断言，只需要等待元素附加到 DOM，不需要等待可见
        # 因为某些表格可能被 CSS 隐藏但仍包含文本内容
        table.wait_for(state="attached", timeout=3000)
        table_text = "\n".join(table.all_inner_texts())
        expected_columns = extra.get("columns") or []
        ordering = extra.get("ordering")
        filter_value = extra.get("filter") or extra.get("value_filter")
        
        if value and str(value) not in table_text:
            return False, f"表格断言失败: 未找到值 {value}"
        
        for col in expected_columns:
            if col not in table_text:
                return False, f"表格断言失败: 缺少列 {col}"
        
        if filter_value and filter_value not in table_text:
            return False, f"表格断言失败: 未找到过滤值 {filter_value}"
        
        if ordering:
            rows = table.locator("tbody tr").all_inner_texts()
            if rows:
                first_col_vals = [row.split("\t")[0] for row in rows]
                # 尝试数字排序：如果所有值都是数字则按数字排序，否则按字典序
                try:
                    numeric_vals = [float(v) for v in first_col_vals]
                    ordered = sorted(numeric_vals, reverse=str(ordering).lower() in {"desc", "descending"})
                    ordered_str = [str(v) if v == int(v) else str(v) for v in ordered]
                except (ValueError, TypeError):
                    ordered_str = sorted(first_col_vals, reverse=str(ordering).lower() in {"desc", "descending"})
                if first_col_vals != ordered_str:
                    return False, f"排序断言失败: 实际 {first_col_vals} 与期望 {ordered_str}"
        
        return True, "表格断言通过"
    
    def _handle_assert(self, selector: str, value: Any) -> Tuple[bool, str]:
        """处理 assets 动作"""
        page_html = self.page.content().lower()
        if value and str(value).lower() in page_html:
            return True, f"断言通过: 页面包含 {value}"
        return False, f"断言失败: 页面未包含 {value}"
    
    def _handle_upload(self, selector: str, value: Any, extra: Dict[str, Any]) -> Tuple[bool, str]:
        """
        处理 upload 动作
        
        Args:
            selector: 文件输入框的选择器（由 ElementResolver 生成）
            value: 已废弃，保留以兼容旧格式
            extra: 额外参数，应包含 inputs.file.ref 字段
        
        Returns:
            (success, message) 元组
        
        动作格式（LLM 输出，不包含 selector 或文件路径）：
        {
            "type": "upload",
            "intent": "上传测试附件",
            "inputs": {
                "file": {
                    "ref": "upload_file"
                }
            }
        }
        
        重要说明：
        - selector 由执行阶段的 ElementResolver 生成，不在 LLM 输出中
        - Resource 选择是测试数据建模问题，不是语言理解问题，因此不交给 LLM 决策
        - LLM 生成的 upload 动作只包含 ref，不包含路径或 selector
        """
        if not self.resource_manager:
            return False, "上传动作需要 ResourceManager，但未配置"
        
        # Schema 校验：检查 upload 动作的必要字段
        # 防止 LLM 漂移，确保动作格式正确
        try:
            if "inputs" not in extra:
                raise ValueError("upload 动作必须包含 inputs 字段")
            
            inputs = extra["inputs"]
            if not isinstance(inputs, dict):
                raise ValueError("upload 动作的 inputs 必须是字典")
            
            if "file" not in inputs:
                raise ValueError("upload 动作的 inputs 必须包含 file 字段")
            
            file_input = inputs["file"]
            if not isinstance(file_input, dict):
                raise ValueError("upload 动作的 inputs.file 必须是字典")
            
            if "ref" not in file_input:
                raise ValueError("upload 动作必须指定 inputs.file.ref（Resource 选择不交给 LLM，必须在用例数据中定义）")
            
            ref = file_input["ref"]
            if not ref or not isinstance(ref, str):
                raise ValueError("upload 动作的 inputs.file.ref 必须是非空字符串")
            
        except ValueError as e:
            error_msg = f"upload 动作 schema 校验失败: {str(e)}"
            logger.error(error_msg)
            return False, error_msg
        
        # Schema 校验已确保 ref 存在，但为向后兼容保留 fallback
        # （正常情况下不会执行到这里，因为 schema 校验已保证 ref 存在）
        if not ref:
            ref = extra.get("file_ref") or extra.get("ref")
            if not ref:
                return False, "上传动作缺少文件引用（需要 inputs.file.ref 或 file_ref）"
        
        # 解析资源为真实文件路径
        try:
            from src.ui.resources.resource_manager import (
                ResourceError,
                ResourceNotFoundError,
                ResourceSourceNotAllowedError,
                ResourceFileMissingError,
            )
            file_path = self.resource_manager.resolve_resource(self.resources, ref)
        except ResourceNotFoundError as e:
            # 资源引用不存在：用例数据问题
            error_msg = f"资源引用不存在: {str(e)}（请检查用例数据中的 resources 定义）"
            logger.error(error_msg)
            return False, error_msg
        except ResourceSourceNotAllowedError as e:
            # source 类型不允许：环境/配置问题
            error_msg = f"资源 source 不允许: {str(e)}（请检查 execution_mode 配置）"
            logger.error(error_msg)
            return False, error_msg
        except ResourceFileMissingError as e:
            # 文件不存在：文件未放置问题
            error_msg = f"资源文件不存在: {str(e)}（请将文件放置到对应目录）"
            logger.error(error_msg)
            return False, error_msg
        except ResourceError as e:
            # 其他资源错误
            error_msg = f"解析资源失败: {str(e)}"
            logger.error(error_msg)
            return False, error_msg
        except Exception as e:
            logger.error(f"解析资源异常: {e}", exc_info=True)
            return False, f"解析资源异常: {str(e)}"

        normalized_selector = self._normalize_xpath_selector(selector)
        locator = self.page.locator(normalized_selector)
        count = locator.count()
        if count == 0:
            raise RuntimeError(f"未找到元素: selector={selector}, count=0")
        if count > 1:
            logger.info("selector 匹配 %d 个元素，使用第一个: %s", count, selector)
            locator = locator.first
        
        # 等待元素可见
        locator.wait_for(state="attached", timeout=3000)
        
        # 对于 upload 类型的文件，记录清理
        resource = self.resources.get(ref, {})
        source = resource.get("source", "").lower()

        # 记录需要清理的原始文件（upload类型的文件在tests/upload_files_*目录中）
        if source == "upload":
            self.uploaded_files_to_cleanup.append(file_path)

        # 执行上传：使用 Playwright 的 set_input_files 方法
        try:
            locator.set_input_files(str(file_path))
            logger.info(f"上传文件成功: {file_path} -> {selector} (资源: {ref})")
            return True, f"上传文件: {file_path.name} (资源: {ref})"
        except Exception as e:
            logger.error(f"上传文件失败: {e}", exc_info=True)
            return False, f"上传文件失败: {str(e)}"

    # ── 弹窗感知辅助方法 ──

    @staticmethod
    def _intent_targets_dialog_button(intent: str) -> bool:
        """判断 intent 是否指向弹窗内的按钮（如"确定"、"取消"、"确认"等）。"""
        if not intent:
            return False
        kw = ("确定", "取消", "确认", "关闭", "知道了", "ok", "cancel", "confirm", "close")
        intent_lower = intent.lower()
        return any(k in intent_lower for k in kw)

    def _try_find_dialog_trigger(self, intent: str) -> Optional[str]:
        """
        当弹窗消失但 intent 指向弹窗按钮时，尝试找到触发弹窗的按钮。
        策略：从上一步操作记录中获取触发按钮的 selector。
        """
        if hasattr(self, "_last_dialog_trigger") and self._last_dialog_trigger:
            return self._last_dialog_trigger
        return None

    def _record_dialog_trigger(self, selector: str, intent: str) -> None:
        """记录触发弹窗的按钮 selector，供后续弹窗内操作使用。"""
        if selector and self._intent_may_trigger_dialog(intent):
            self._last_dialog_trigger = selector
            logger.debug("记录弹窗触发按钮 | selector=%s | intent=%s", selector[:80], intent[:80])

    @staticmethod
    def _intent_may_trigger_dialog(intent: str) -> bool:
        """判断 intent 是否可能触发弹窗（如"提交"、"删除"等）。"""
        if not intent:
            return False
        kw = (
            "支付", "提交", "删除", "移除", "确认", "保存", "发布",
            "pay", "submit", "delete", "remove", "confirm", "save", "publish",
        )
        intent_lower = intent.lower()
        return any(k in intent_lower for k in kw)


__all__ = ["ActionDispatcher"]

