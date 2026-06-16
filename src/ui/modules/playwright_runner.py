"""Playwright Runner：执行并记录所有中间环节"""

from __future__ import annotations

import copy
import json
import logging
import re
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from playwright.sync_api import Page

from src.ui.modules.action_dispatcher import ActionDispatcher
from src.ui.modules.file_manager import FileManager
from src.ui.modules.playwright_reporter import PlaywrightReporter
from src.ui.resources.resource_manager import ResourceManager

logger = logging.getLogger(__name__)

try:
    from src.ui.modules.step_post_verify import should_post_verify_step, verify_post_step_success
except Exception as _imp_err:
    logger.warning("step_post_verify 模块不可用，降级为不做步骤后页面校验: %s", _imp_err)

    def should_post_verify_step(action: Dict[str, Any]) -> bool:
        return False

    def verify_post_step_success(
        llm_client: Any,
        page: Any,
        action: Dict[str, Any],
        dispatch_success: bool,
        dispatch_message: str,
    ) -> Tuple[bool, Optional[Dict[str, Any]]]:
        return bool(dispatch_success), None

try:
    from src.ui.modules.step_readiness import run_pre_step_readiness_and_recovery
except Exception as _imp_err:
    logger.warning("step_readiness 模块不可用，降级为跳过 pre_step_readiness: %s", _imp_err)

    def run_pre_step_readiness_and_recovery(
        dispatcher: Any,
        llm_client: Any,
        next_action: Dict[str, Any],
        case_id: str,
        *,
        step_index: int,
        max_recovery_actions: int = 5,
        post_verify_llm: Optional[Any] = None,
    ) -> Tuple[List[Dict[str, Any]], bool]:
        return [], True

PRE_STEP_READINESS_GATE_SYSTEM_PROMPT = """你是 UI 自动化步骤门控助手。
你的任务：判断"当前动作"是否属于必须在执行前再次做 pre-step readiness 的推进类动作。

推进类动作定义（语义判断，不依赖关键词匹配）：
- 该动作成功后通常应导致流程状态前进、阶段切换、表单页切换、提交落库、向导步进、弹窗确认提交等。
- 这类动作在前置条件不足（例如必填未满足、约束未满足）时，常出现"点击了但未真正生效"。

若属于推进类动作，输出 {"force_pre_readiness": true, "reason": "..."}；
否则输出 {"force_pre_readiness": false, "reason": "..."}。

仅输出 JSON，不要其它文本。"""


class PlaywrightRunner:
    """Playwright 执行器，负责执行动作并记录所有中间环节"""
    
    def __init__(
        self,
        page: Optional[Page],
        file_manager: FileManager,
        case_dir: Path,
        base_url: str = "",
        element_resolver: Optional[Any] = None,
        execution_mode: str = "server",
        resources: Optional[Dict[str, Dict[str, str]]] = None,
        upload_files: Optional[Dict[str, Path]] = None,
        local_file_config: Optional[Dict[str, str]] = None,
        asset_library_dirs: Optional[List[Path]] = None,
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
        初始化 Playwright Runner

        Args:
            page: Playwright Page；为 None 时仅可生成代码，不可 execute_actions
            file_manager: 文件管理器
            case_dir: 用例目录
            base_url: 基础 URL
            element_resolver: 元素决策解析器（可选，用于运行时元素选择）
            execution_mode: 执行模式（"server" 或 "local_worker"）
            resources: 资源字典（可选，格式：{"resource_name": {"source": "...", "file_name": "...", "path": "..."}}）
            upload_files: 上传文件映射，格式：{"file_name": Path(实际文件路径)}（用于 source="upload"）
            local_file_config: 本地文件配置映射，格式：{"file_name": "绝对路径"}（用于 source="local"）
            asset_library_dirs: 资产库目录列表
            selector_cache: 元素定位缓存（可选，用于短期缓存 + 自愈加速）
            selector_memory: 元素定位长期记忆库（可选，跨批次持续生效）
            rule_engine: 意图规则映射引擎（可选，确定性规则跳过 LLM）
            structure_learner: 页面结构学习器（可选，同页面/相似页面复用规则）
        """
        self.page = page
        self.file_manager = file_manager
        self.case_dir = case_dir
        self.base_url = base_url
        self.execution_mode = execution_mode
        self.resources = resources or {}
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
        if self.resources:
            logger.debug(f"PlaywrightRunner 接收到的 resources: {list(self.resources.keys())}")
        else:
            logger.warning("PlaywrightRunner 接收到的 resources 为空")
        
        # 创建保存语义 DOM 的回调函数（使用 FileManager 的方法）
        def save_semantic_dom(semantic_dom: List[Dict[str, Any]], intent: str, action_type: str) -> None:
            """保存语义 DOM 到文件（通过 FileManager）"""
            # 使用 FileManager 的 save_semantic_dom 方法
            # 该方法会检查 save_debug_files 标志
            self.file_manager.save_semantic_dom(self.case_dir, semantic_dom, intent, action_type)
        
        # 只有在启用调试文件时才设置回调
        save_semantic_dom_callback = save_semantic_dom if self.file_manager.save_debug_files else None
        
        # 创建资源管理器
        # 传递 batch_dir 和 base_output_dir，支持多级 assets 路径查找
        batch_dir = getattr(file_manager, 'batch_dir', None)
        base_output_dir = getattr(file_manager, 'base_output_dir', None)
        
        resource_manager = ResourceManager(
            task_dir=case_dir,
            execution_mode=execution_mode,
            upload_files=upload_files,
            local_file_config=local_file_config,
            batch_dir=batch_dir,
            base_output_dir=base_output_dir,
            asset_library_dirs=asset_library_dirs,
        )
        # 确保资源目录存在
        resource_manager.ensure_resource_dirs()

        if page is not None:
            self.dispatcher = ActionDispatcher(
                page,
                base_url,
                element_resolver=element_resolver,
                save_semantic_dom_callback=save_semantic_dom_callback,
                resource_manager=resource_manager,
                resources=self.resources,
                file_manager=file_manager,
                case_dir=case_dir,
                selector_cache=selector_cache,
                selector_memory=selector_memory,
                rule_engine=rule_engine,
                structure_learner=structure_learner,
                observability=observability,
                enable_flow_canvas=self.enable_flow_canvas,
                flow_canvas_config=self.flow_canvas_config,
                enable_api_call=self.enable_api_call,
                api_base_url=self.api_base_url,
                api_catalog=self.api_catalog,
            )
        else:
            self.dispatcher = None

    @staticmethod
    def _rewrite_intent_value_for_retry(intent: str, suggested_value: str) -> str:
        """
        在 value 重试场景下同步改写 intent 中的目标值，避免校验阶段继续按旧值判失败。
        仅做轻量文案替换：优先替换最后一段引号内容，其次替换"输入XXX"尾部片段。
        """
        src = str(intent or "")
        dst = str(suggested_value or "").strip()
        if not src.strip() or not dst:
            return src

        # 1) 优先替换最后一个引号包裹的值（兼容中英文引号）
        _quote_re = re.compile(r'["\u201c\u201d\u2018\u2019\'](.+?)["\u201c\u201d\u2018\u2019\']')
        quoted = list(_quote_re.finditer(src))
        if quoted:
            m = quoted[-1]
            return src[: m.start()] + "\u201c" + dst + "\u201d" + src[m.end() :]

        # 2) 兜底：替换"输入xxx"末尾片段（尽量保守）
        rewritten = re.sub(r"(输入)\s*([^\s，。；]+)$", r"\1\u201c" + dst + "\u201d", src)
        return rewritten if rewritten != src else src

    def _dispatch_with_post_verify_retries(
        self,
        act: Dict[str, Any],
        case_id: str,
        step_idx: int,
        llm_client: Any,
        max_retries: int,
    ) -> Dict[str, Any]:
        """
        单次用例步骤：执行后按页面校验是否成功；失败则排除已尝试 selector 并重试，最多 max_retries 次（含首次）。
        """
        retry_log: List[Dict[str, Any]] = []
        excluded: List[str] = []
        last_retry_plan: Optional[Dict[str, Any]] = None
        last_resolved_selector: Optional[str] = None
        effective_max = max(1, min(int(max_retries), 5))
        logger.info(
            "_dispatch_with_post_verify_retries 开始 | step_idx=%s | type=%s | max_attempts=%s",
            step_idx,
            act.get("type"),
            effective_max,
        )

        for attempt in range(1, effective_max + 1):
            ac = copy.deepcopy(act)
            ex = ac.setdefault("extra", {})
            if not isinstance(ex, dict):
                ex = {}
                ac["extra"] = ex
            if attempt > 1:
                focus = str((last_retry_plan or {}).get("retry_focus") or "selector").lower()
                sv = (last_retry_plan or {}).get("suggested_value")
                if sv is not None and str(sv).strip() != "":
                    sv_text = str(sv).strip()
                    ac["value"] = sv_text
                    if focus == "value":
                        old_intent = str(ac.get("intent") or "")
                        new_intent = self._rewrite_intent_value_for_retry(old_intent, sv_text)
                        if new_intent != old_intent:
                            ac["intent"] = new_intent
                            logger.info(
                                "value 重试同步改写 intent | from=%s | to=%s",
                                old_intent[:120],
                                new_intent[:120],
                            )
                if focus == "value" and last_resolved_selector:
                    ac["selector"] = last_resolved_selector
                    ex.pop("_post_verify_resolver_hint", None)
                else:
                    ac.pop("selector", None)
                    rh = (last_retry_plan or {}).get("resolver_hint")
                    if rh and str(rh).strip():
                        ex["_post_verify_resolver_hint"] = str(rh).strip()[:800]
                    else:
                        ex.pop("_post_verify_resolver_hint", None)
                ex["_retry_excluded_selectors"] = list(excluded)
                ex["_retry_skip_heuristic_selectors"] = True
                ex["_retry_attempt"] = attempt
            else:
                ex.pop("_post_verify_resolver_hint", None)

            ok, msg = self.dispatcher.dispatch(ac, case_id=case_id)
            self.page = self.dispatcher.page

            used = ac.get("_resolved_selector_for_exec") or ac.get("selector")
            if used and str(used).strip() not in ("body", "TOAST_SEARCH", "NEGATIVE_ASSERT", ""):
                last_resolved_selector = str(used).strip()

            try:
                verify_ok, retry_plan = verify_post_step_success(
                    llm_client,
                    self.page,
                    ac,
                    ok,
                    msg,
                )
            except Exception as ve:
                logger.warning("步骤后页面校验异常，以 dispatch 结果为准: %s", ve)
                verify_ok = bool(ok)
                retry_plan = None

            last_retry_plan = retry_plan if not verify_ok else None

            # post_verify 失败时，清除该动作对应的缓存条目，
            # 避免下次重试或后续用例继续使用错误的 selector
            if not verify_ok and self.selector_cache and self.page:
                try:
                    action_intent = str(ac.get("intent") or "").strip()
                    action_type = str(ac.get("type") or "").strip()
                    if action_intent and action_type:
                        self.selector_cache.invalidate(
                            self.page.url, action_type, action_intent
                        )
                except Exception as cache_err:
                    logger.debug("selector_cache invalidate 异常: %s", cache_err)

            # post_verify 失败时，记忆库也记录失败
            if not verify_ok and self.selector_memory and self.page:
                try:
                    action_intent = str(ac.get("intent") or "").strip()
                    action_type = str(ac.get("type") or "").strip()
                    if action_intent and action_type:
                        self.selector_memory.record_failure(
                            self.page.url, action_type, action_intent
                        )
                except Exception as mem_err:
                    logger.debug("selector_memory record_failure 异常: %s", mem_err)

            # post_verify 失败时，结构学习器也记录失败
            if not verify_ok and self.structure_learner and self.page:
                try:
                    route = self.page.url
                    component_type = str(ac.get("type") or "").strip()
                    self.structure_learner.record_failure(
                        route, component_type, component_type
                    )
                except Exception as learn_err:
                    logger.debug("structure_learner record_failure 异常: %s", learn_err)

            if used and str(used).strip() not in ("body", "TOAST_SEARCH", "NEGATIVE_ASSERT", ""):
                su = str(used).strip()
                skip_exclude = (not verify_ok) and retry_plan is not None and (
                    str(retry_plan.get("retry_focus") or "").lower() == "value"
                )
                # 校验未过且策略为「只改 value」时，不把本 selector 加入排除，下一轮可复用同一控件
                if not skip_exclude and su not in excluded:
                    excluded.append(su)

            retry_log.append(
                {
                    "attempt": attempt,
                    "dispatch_ok": ok,
                    "post_verify_ok": verify_ok,
                    "message": msg,
                    "post_verify_retry_plan": retry_plan,
                }
            )

            if ok and verify_ok:
                return {
                    "step": f"动作{step_idx}: {act.get('type')}",
                    "action": ac,
                    "success": True,
                    "status": "passed",
                    "message": msg,
                    "timestamp": datetime.now().isoformat(),
                    "post_step_retries": retry_log,
                    "post_verify_ok": True,
                }

        last_msg = retry_log[-1]["message"] if retry_log else ""
        screenshot_path = self._save_screenshot(f"error_step_{step_idx}")
        return {
            "step": f"动作{step_idx}: {act.get('type')}",
            "action": copy.deepcopy(act),
            "success": False,
            "status": "failed",
            "message": f"{last_msg} | 已重试{effective_max}次，页面校验或执行仍失败",
            "screenshot": str(screenshot_path),
            "timestamp": datetime.now().isoformat(),
            "post_step_retries": retry_log,
            "post_verify_ok": False,
        }

    def _llm_force_pre_readiness_for_action(self, llm_client: Any, action: Dict[str, Any]) -> bool:
        """
        使用 LLM 判断当前动作是否必须执行 pre-step readiness（即使上一步骤已 post-verify 成功）。
        不使用本地关键词解析。
        """
        try:
            user = (
                f"type={action.get('type')}\n"
                f"intent={action.get('intent')}\n"
                f"value={action.get('value')!r}\n"
            )
            raw = llm_client.llm.chat(
                prompt=user,
                system_prompt=PRE_STEP_READINESS_GATE_SYSTEM_PROMPT,
            )
            data = llm_client._extract_json(raw if isinstance(raw, str) else str(raw))
            force = bool(data.get("force_pre_readiness") is True)
            logger.info(
                "pre_step_readiness 门控（LLM）| force=%s | type=%s | intent=%s | reason=%s",
                force,
                action.get("type"),
                str(action.get("intent") or "")[:120],
                str(data.get("reason") or "")[:200],
            )
            return force
        except Exception as e:
            logger.warning("pre_step_readiness 门控（LLM）失败，回退为保持原跳过策略: %s", e)
            return False

    def _llm_split_action_intent(self, llm_client: Any, action: Dict[str, Any]) -> List[Dict[str, Any]]:
        """
        使用 LLM 判断并拆分单个 action；若无需拆分则返回空列表。
        若拆分，每条子步骤须含 intent 与 type（可与父 type 不同，例如父为 click 子步可为 wait）。
        """
        from src.ui.actions.action_types import ALLOWED_ACTIONS

        intent = str(action.get("intent") or "").strip()
        if not intent:
            return []
        parent_type = str(action.get("type") or "click").strip().lower()
        allowed = ", ".join(sorted(ALLOWED_ACTIONS))
        system_prompt = (
            "你是 UI 自动化步骤拆分助手。"
            "判断输入 intent 是否包含多个顺序操作。"
            "若包含多个操作，按执行顺序拆成最小必要子步骤；每条子步骤必须同时给出 intent 与 type。"
            "若仅一个操作，不拆分。"
            "仅输出 JSON，不要其它文本。"
            "输出格式（推荐）：\n"
            '{"split": true|false, "steps": [\n'
            '  {"intent": "子意图1", "type": "click"},\n'
            '  {"intent": "子意图2", "type": "wait", "value": 1, "extra": {"mode": "duration", "unit": "seconds"}}\n'
            "]}\n"
            f"type 必须是以下之一：{allowed}。\n"
            "子步骤可选字段：与父动作一致时可带 value、extra（如 wait 的 mode/condition/timeout_ms、fill 的填写值）。\n"
            "规则：\n"
            "1) split=false 时 steps 必须为空数组；\n"
            "2) split=true 时 steps 至少 2 条，且每条必须含非空 intent 与合法 type；\n"
            "3) 等待类语义（等…出现/消失、停留、延迟）用 type=wait，不要用 click 代替；\n"
            "4) 仅当子步骤提供明确 URL（value 或 extra.url）时才可使用 type=goto；"
            "像\u201c进入XX页面/已进入XX页面\u201d这类结果描述，不要拆成 goto，可使用 wait 或 assert_text。\n"
            "5) 不要改写业务含义，不要编造页面上不存在的按钮文案。\n"
            "兼容旧格式：若只输出 intents 数组而无 steps，则须同时给出 types 数组（与 intents 等长），"
            "或省略 types（此时每条子意图继承输入的 action_type）。"
        )
        user_prompt = (
            f"action_type={action.get('type')}\n"
            f"intent={intent}\n"
            f"value={action.get('value')!r}\n"
        )
        try:
            raw = llm_client.llm.chat(prompt=user_prompt, system_prompt=system_prompt)
            data = llm_client._extract_json(raw)
            if not isinstance(data, dict) or not bool(data.get("split")):
                return []

            steps_raw = data.get("steps")
            out: List[Dict[str, Any]] = []

            if isinstance(steps_raw, list) and steps_raw:
                for item in steps_raw:
                    if not isinstance(item, dict):
                        continue
                    si = str(item.get("intent") or "").strip()
                    st = str(item.get("type") or "").strip().lower()
                    if not si:
                        continue
                    if not st or st not in ALLOWED_ACTIONS:
                        st = parent_type if parent_type in ALLOWED_ACTIONS else "click"
                    row: Dict[str, Any] = {"intent": si, "type": st}
                    if "value" in item and item["value"] is not None:
                        row["value"] = item["value"]
                    ex = item.get("extra")
                    if isinstance(ex, dict) and ex:
                        row["extra"] = ex
                    out.append(row)
                if len(out) >= 2:
                    return out
                out.clear()

            # 兼容旧格式：intents + 可选 types（等长则一一对应，否则继承 parent_type）
            intents = data.get("intents")
            if not isinstance(intents, list):
                return []
            types_list = data.get("types")
            intent_strs = [str(x or "").strip() for x in intents if str(x or "").strip()]
            if len(intent_strs) < 2:
                return []
            type_strs: List[str] = []
            if isinstance(types_list, list) and len(types_list) == len(intent_strs):
                type_strs = [str(x or "").strip().lower() for x in types_list]
            else:
                type_strs = [parent_type] * len(intent_strs)
            for si, st in zip(intent_strs, type_strs):
                st = st if st in ALLOWED_ACTIONS else parent_type
                out.append({"intent": si, "type": st})
            return out if len(out) >= 2 else []
        except Exception as e:
            logger.debug("LLM 意图拆分失败，回退原步骤 | intent=%s | err=%s", intent[:120], e)
            return []

    def _expand_actions_by_intent_split(self, actions: List[Dict[str, Any]], llm_client: Optional[Any]) -> List[Dict[str, Any]]:
        """执行前对步骤意图做拆分：LLM 判定多操作才拆分，单操作保持原状。"""
        if llm_client is None:
            logger.info("未提供可用 LLM，跳过步骤意图拆分")
            return actions
        expanded: List[Dict[str, Any]] = []
        for idx, act in enumerate(actions, start=1):
            intent = str(act.get("intent") or "").strip()
            parts = self._llm_split_action_intent(llm_client, act)
            if len(parts) < 2:
                expanded.append(act)
                continue
            logger.info(
                "步骤意图拆分（LLM）| 原步骤=%s | type=%s | sub_steps=%s | intent=%s",
                idx,
                act.get("type"),
                len(parts),
                intent[:160],
            )
            sub_lines = "\n".join(
                f"{p_idx}/{len(parts)} | type={step.get('type')} | intent={str(step.get('intent') or '')}"
                for p_idx, step in enumerate(parts, start=1)
            )
            logger.info(
                "意图拆分子步 | parent_step=%s | parent_type=%s | sub_steps=%s | parent_intent=%s\n%s",
                idx,
                act.get("type"),
                len(parts),
                intent[:500],
                sub_lines,
            )
            for p_idx, step in enumerate(parts, start=1):
                cloned = copy.deepcopy(act)
                cloned["intent"] = step["intent"]
                cloned["type"] = str(step.get("type") or act.get("type") or "click").strip().lower()
                if "value" in step:
                    cloned["value"] = step["value"]
                sub_ex = step.get("extra")
                ex = cloned.setdefault("extra", {})
                if not isinstance(ex, dict):
                    ex = {}
                    cloned["extra"] = ex
                if isinstance(sub_ex, dict) and sub_ex:
                    merged = dict(ex)
                    merged.update(sub_ex)
                    cloned["extra"] = merged
                    ex = merged
                if isinstance(ex, dict):
                    ex["_intent_split"] = True
                    ex["_intent_split_seq"] = p_idx
                    ex["_intent_split_total"] = len(parts)
                    ex["_intent_split_parent_intent"] = intent[:500]
                # 子意图已变：去掉父级 selector，避免 dispatch 不复解析而重复点同一节点
                cloned.pop("selector", None)
                cloned.pop("_resolved_selector_for_exec", None)
                expanded.append(cloned)
        return expanded

    @staticmethod
    def _should_skip_main_action_after_recovery(
        recovery_results: List[Dict[str, Any]],
        main_action: Dict[str, Any],
    ) -> bool:
        """
        判断恢复动作是否已完成主步骤的意图，若已完成则跳过主步骤。

        条件：恢复动作中包含与主步骤意图相同的提交/保存类点击，且该恢复动作执行成功。
        """
        if not recovery_results:
            return False

        main_intent = str(main_action.get("intent") or "").lower().strip()
        main_type = str(main_action.get("type") or "").lower().strip()
        if not main_intent or main_type not in ("click", "fill", "upload"):
            return False

        # 检查主步骤是否为提交/保存类动作
        submit_keywords = (
            "保存", "提交", "确认", "发布", "完成", "新增", "创建",
            "save", "submit", "confirm", "create",
        )
        is_main_submit = any(k in main_intent for k in submit_keywords)
        if not is_main_submit:
            return False

        # 遍历恢复动作，检查是否有与主步骤意图相同的成功提交操作
        for er in recovery_results:
            if not er.get("success"):
                continue
            er_action = er.get("action") or {}
            er_type = str(er_action.get("type") or "").lower().strip()
            er_intent = str(er_action.get("intent") or "").lower().strip()
            if er_type != main_type:
                continue
            # 恢复动作意图与主步骤意图高度相似：
            # 1. 包含相同提交关键词 且 2. 意图文本整体相似度高
            shared_keywords = [
                k for k in submit_keywords
                if len(k) >= 2 and k in er_intent and k in main_intent
            ]
            # 至少共享两个关键词，或意图文本有高重叠率
            if len(shared_keywords) >= 2:
                return True
            if shared_keywords:
                # 计算意图文本重叠率（去除关键词后的剩余部分也需相似）
                er_remain = er_intent
                main_remain = main_intent
                for k in shared_keywords:
                    er_remain = er_remain.replace(k, "", 1)
                    main_remain = main_remain.replace(k, "", 1)
                # 计算意图文本重叠率（使用词级别 token，而非字符级别）
                import re as _re
                er_tokens = set(_re.split(r"[\s,，。、]+", er_remain)) - {""}
                main_tokens = set(_re.split(r"[\s,，。、]+", main_remain)) - {""}
                overlap_ratio = len(er_tokens & main_tokens) / max(len(er_tokens | main_tokens), 1)
                if overlap_ratio > 0.5:
                    return True
                return False

        return False

    def execute_actions(
        self,
        actions: List[Dict[str, Any]],
        case_id: str,
        *,
        persist_process_log: bool = True,
        emit_playwright_report: bool = True,
        cleanup_uploads_after: bool = True,
        pre_step_readiness: bool = False,
        readiness_llm: Optional[Any] = None,
        post_step_verify: bool = False,
        post_step_max_retries: int = 5,
        post_step_llm: Optional[Any] = None,
        intent_split_llm: Optional[Any] = None,
    ) -> List[Dict[str, Any]]:
        """
        执行动作列表并记录结果
        
        Args:
            actions: 动作列表
            case_id: 用例ID
            persist_process_log: 是否写入 process_log.json（多段执行合并时可关）
            emit_playwright_report: 是否生成本次执行的 Playwright HTML 报告
            cleanup_uploads_after: 是否在末尾清理本次产生的临时上传文件（前置重放中间段可关）
            pre_step_readiness: 是否在部分动作前做页面就绪判断并在需要时执行恢复动作（DOM）
            readiness_llm: 就绪判断使用的 LLM 客户端（与 pre_step_readiness 同时生效）
            post_step_verify: 是否在部分动作后根据页面判断成功与否，失败则重试并排除已尝试元素
            post_step_max_retries: 含首次在内的最大尝试次数（上限 5）
            post_step_llm: 步骤后校验专用 LLM；省略时复用 readiness_llm
            intent_split_llm: 步骤意图拆分专用 LLM；省略时复用 post_step_llm / readiness_llm
        
        Returns:
            执行结果列表
        """
        if self.dispatcher is None:
            raise RuntimeError("execute_actions 需要浏览器 Page（请使用 DOM 定位模式或先初始化浏览器）")
        split_llm = intent_split_llm or post_step_llm or readiness_llm
        actions = self._expand_actions_by_intent_split(actions, split_llm)
        results: List[Dict[str, Any]] = []
        execution_start = datetime.now()
        _warned_no_llm_post = False
        prev_post_verify_ok = False

        for idx, act in enumerate(actions, start=1):
            # 可观测性：开始步骤追踪
            if self.observability:
                try:
                    self.observability.begin_step(idx - 1, act)
                except Exception as e:
                    logger.warning("observability begin_step 异常: %s", e)
            try:
                if pre_step_readiness and readiness_llm is not None:
                    must_force_pre = False
                    if prev_post_verify_ok:
                        must_force_pre = self._llm_force_pre_readiness_for_action(readiness_llm, act)
                    if prev_post_verify_ok and not must_force_pre:
                        logger.info(
                            "跳过 pre_step_readiness：上一步骤已通过步骤后页面校验，且 LLM 门控判定当前非推进类动作 | step_idx=%s",
                            idx,
                        )
                    else:
                        if prev_post_verify_ok and must_force_pre:
                            logger.info(
                                "不跳过 pre_step_readiness：LLM 门控判定当前为推进类动作 | step_idx=%s",
                                idx,
                            )
                        _pv = (post_step_llm or readiness_llm) if post_step_verify else None
                        extra_rows, _skipped = run_pre_step_readiness_and_recovery(
                            self.dispatcher,
                            readiness_llm,
                            act,
                            case_id,
                            step_index=idx,
                            post_verify_llm=_pv,
                        )
                        if _skipped:
                            logger.warning(
                                "pre_step_readiness 模块未初始化或跳过，无法确认页面状态 | step_idx=%s",
                                idx,
                            )
                        for er in extra_rows:
                            results.append(er)
                        self.page = self.dispatcher.page

                        # 若恢复动作中已包含与主动作意图相同的提交类操作且已成功，
                        # 则跳过主步骤，避免在页面状态已变后重复执行导致失败
                        if self._should_skip_main_action_after_recovery(extra_rows, act):
                            logger.info(
                                "跳过主步骤 %s：恢复动作已完成其意图 | type=%s | intent=%s",
                                idx,
                                act.get("type"),
                                str(act.get("intent") or "")[:120],
                            )
                            # 构造一条跳过记录
                            skip_result = {
                                "step": f"动作{idx}: {act.get('type')}（已由恢复动作完成，跳过）",
                                "action": act,
                                "success": True,
                                "status": "passed",
                                "message": "恢复动作已达成此步骤意图，无需重复执行",
                                "timestamp": datetime.now().isoformat(),
                                "skipped_by_recovery": True,
                            }
                            results.append(skip_result)
                            # 恢复跳过未执行 post-verify，不预设为 True
                            prev_post_verify_ok = False
                            continue

                llm_for_post = post_step_llm or readiness_llm
                want_post = post_step_verify and should_post_verify_step(act)
                if want_post and llm_for_post is not None:
                    logger.info(
                        "本步将执行「步骤后页面校验 + 失败重试」| 动作序号=%s | type=%s | intent=%s",
                        idx,
                        (act.get("type") or ""),
                        str(act.get("intent") or "")[:160],
                    )
                    result = self._dispatch_with_post_verify_retries(
                        act,
                        case_id,
                        idx,
                        llm_for_post,
                        post_step_max_retries,
                    )
                    results.append(result)
                    self.page = self.dispatcher.page
                    prev_post_verify_ok = bool(result.get("post_verify_ok") is True)
                    continue

                if want_post and llm_for_post is None and not _warned_no_llm_post:
                    logger.warning(
                        "post_step_verify 已开启但无可用 LLM（请传入 post_step_llm 或 readiness_llm），"
                        "本批次将不做步骤后页面校验与重试",
                    )
                    _warned_no_llm_post = True

                success, message = self.dispatcher.dispatch(act, case_id=case_id)
                # 若上一步点击打开了新标签页，dispatcher.page 已切换；保持 runner 的 page 一致（截图与后续步骤用）
                self.page = self.dispatcher.page
                result = {
                    "step": f"动作{idx}: {act.get('type')}",
                    "action": act,
                    "success": success,
                    "status": "passed" if success else "failed",
                    "message": message,
                    "timestamp": datetime.now().isoformat(),
                }
                screenshot_path = None

                if not success:
                    # 失败时截图
                    screenshot_path = self._save_screenshot(f"error_step_{idx}")
                    result["screenshot"] = str(screenshot_path)

                # 可观测性：结束步骤追踪
                if self.observability:
                    try:
                        self.observability.end_step(idx - 1, result)
                        if not success and screenshot_path:
                            self.observability.record_screenshot(screenshot_path, idx - 1, False)
                    except Exception as e:
                        logger.warning("observability end_step 异常: %s", e)

                results.append(result)
                prev_post_verify_ok = success

            except Exception as exc:
                logger.error("执行动作异常: %s | err=%s", act, exc)
                screenshot_path = self._save_screenshot(f"exception_step_{idx}")
                result = {
                    "step": f"动作{idx}: {act.get('type')}",
                    "action": act,
                    "success": False,
                    "status": "failed",
                    "message": f"执行异常: {exc}",
                    "screenshot": str(screenshot_path),
                    "timestamp": datetime.now().isoformat(),
                }
                results.append(result)
                prev_post_verify_ok = False

        execution_end = datetime.now()
        execution_time = (execution_end - execution_start).total_seconds()
        
        # 记录执行日志
        process_log = {
            "case_id": case_id,
            "execution_start": execution_start.isoformat(),
            "execution_end": execution_end.isoformat(),
            "execution_time_seconds": execution_time,
            "total_actions": len(results),
            "results": results,
        }
        if persist_process_log:
            self.file_manager.save_process_log(self.case_dir, process_log)
        
        # 清理上传的文件（upload 类型的文件）
        if cleanup_uploads_after:
            self._cleanup_uploaded_files()
        
        # 生成 Playwright HTML 报告
        if emit_playwright_report:
            try:
                batch_timestamp = self.file_manager.batch_timestamp if hasattr(self.file_manager, 'batch_timestamp') else None
                task_id = self.file_manager.task_id if hasattr(self.file_manager, 'task_id') else None
                reporter = PlaywrightReporter(
                    self.case_dir, 
                    batch_timestamp=batch_timestamp, 
                    task_id=task_id, 
                    case_id=case_id,
                    save_debug_files=self.file_manager.save_debug_files
                )
                playwright_report_dir = reporter.generate_html_report(
                    case_id, results, execution_time
                )
                logger.info("Playwright HTML 报告已生成: %s", playwright_report_dir)
            except Exception as e:
                logger.warning("生成 Playwright HTML 报告失败: %s", e)
        
        return results
    
    def _cleanup_uploaded_files(self) -> None:
        """清理上传的文件（upload 类型的文件）"""
        if not hasattr(self.dispatcher, 'uploaded_files_to_cleanup'):
            return
        
        for file_path in self.dispatcher.uploaded_files_to_cleanup:
            try:
                if file_path.exists():
                    file_path.unlink()
                    logger.info(f"已清理上传文件: {file_path}")
                
                # 尝试删除空的上传文件目录
                upload_files_dir = file_path.parent
                if upload_files_dir.exists() and not any(upload_files_dir.iterdir()):
                    upload_files_dir.rmdir()
                    logger.debug(f"已删除空的上传文件目录: {upload_files_dir}")
            except Exception as e:
                logger.warning(f"清理上传文件失败: {file_path}, 错误: {e}")
        
        # 清空列表
        self.dispatcher.uploaded_files_to_cleanup.clear()
    
    def _save_screenshot(self, name: Optional[str] = None) -> Path:
        """保存截图到本地"""
        screenshot_path = self.file_manager.save_screenshot(self.case_dir, name)
        try:
            self.page.screenshot(path=str(screenshot_path))
            logger.info("截图已保存: %s", screenshot_path)
        except Exception as exc:
            logger.warning("截图失败: %s", exc)
        return screenshot_path
    
    def generate_playwright_code(
        self,
        actions: List[Dict[str, Any]],
        feature_titles: List[str],
        case_id: str,
    ) -> str:
        """
        生成可独立运行的 Playwright TypeScript 代码
        
        Args:
            actions: 动作列表
            feature_titles: 模块链路
            case_id: 用例ID
        
        Returns:
            Playwright TypeScript 代码
        """
        action_json = json.dumps(actions, ensure_ascii=False, indent=2)
        feature_json = json.dumps(feature_titles, ensure_ascii=False)
        
        code = f'''import {{ test }} from '@playwright/test';
import {{ runUiActions, type UiAction }} from './support/run-actions';

const ACTIONS: UiAction[] = {action_json};
const FEATURE_TITLES = {feature_json};
const CASE_ID = "{case_id}";

test(CASE_ID, async ({{ page }}) => {{
  // 登录和导航逻辑需要根据实际情况实现
  // await login(page);
  // await navigateToFeature(page, FEATURE_TITLES);

  await runUiActions(page, ACTIONS);
}});
'''
        return code


__all__ = ["PlaywrightRunner"]

