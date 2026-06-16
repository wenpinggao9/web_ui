"""运行时元素决策解析器：根据语义 DOM 和动作意图选择目标元素"""

from __future__ import annotations

import json
import logging
import tempfile
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from src.ui.modules.llm_client import LLMClient
from src.ui.skills.loader import load_all_skill_frontmatters, format_skills_for_prompt, get_component_structure

logger = logging.getLogger(__name__)

# 首次 LLM 未返回有效 node_index 时：二次 LLM 仅用「文本/属性锚点」选节点（不限制元素类型）
TEXT_ANCHOR_RETRY_SYSTEM_PROMPT = """
你是「文本锚点定位」助手。首次元素选择未成功时，你的任务是：
在给出的语义 DOM 节点列表中，找出 **text、placeholder、aria-label、name 等可见语义**
与「用户 intent」**一致或包含 intent 关键词** 的**那一个**节点。

规则：
1. **不限制标签类型**：可以是 label、span、div、li、input 等任意节点，只要语义文本最贴合 intent 即可。
2. 优先：**字段名 / 引号内文案** 与 intent 描述一致（如 intent 提到「文档分类」则优先选 text 或 label 含「文档分类」的节点）。
3. 必须返回列表中给出的 **原始 node_index**（方括号内的整数），禁止编造索引。
4. 只输出纯 JSON，格式如下（不要输出思考过程）：
{"node_index": <int 或 null>, "reason": "...", "confidence": 0.0-1.0}
"""

# 基础 Runtime SYSTEM PROMPT（最小版）
BASE_RUNTIME_SYSTEM_PROMPT = """
你是 UI 元素选择助手。根据语义 DOM、intent、action_type 选出最匹配的 node_index，只输出 JSON，不输出 selector。

动作类型：
- fill → 可编辑 input/textarea（非 checkbox/radio/combobox 触发框）
- click → button/a/可点击元素；按钮文本须与 intent 精确匹配
- assert_text / assert_count / assert_table → 按语义选含文本/容器/表格元素

多候选时：按 intent 场景区分（表单内 vs 搜索栏）；弹窗内优先选 [在弹窗中] 节点。

输出格式（二选一）：
格式一：{"target": {"node_index": int|null, "reason": "...", "confidence": 0.0-1.0}}
格式二A（节点选择技能）：{"use_skill": {"skill_name": "choose_best_input_target|choose_best_click_target|choose_best_checkbox_target|find_switch_in_row", "node_index": int|null, "reason": "..."}}
格式二B（selector 技能）：{"use_skill": {"skill_name": "build_*", "node_index": int|null, "component_library": "ant-design|element-ui|unknown", "target_text": "...", "reason": "..."}}
导航步可选：{"skip_navigation": true, "reason": "..."}

node_index 必须为列表中标注的原始索引。只输出 JSON。
"""

# 从 skill frontmatter 生成技能描述，注入 system prompt
_SKILLS_PROMPT_SECTION = format_skills_for_prompt()
if _SKILLS_PROMPT_SECTION:
    RUNTIME_SYSTEM_PROMPT = BASE_RUNTIME_SYSTEM_PROMPT + "\n\n" + _SKILLS_PROMPT_SECTION
else:
    RUNTIME_SYSTEM_PROMPT = BASE_RUNTIME_SYSTEM_PROMPT


class ElementDecisionResolver:
    """运行时元素决策解析器"""
    
    def __init__(
        self,
        llm_client: LLMClient,
        run_script_executor: Optional[Callable[..., Dict[str, Any]]] = None,
        skills_frontmatters: Optional[List[Dict[str, Any]]] = None,
    ):
        """
        初始化元素决策解析器

        Args:
            llm_client: LLM 客户端实例
            run_script_executor: 可选，agent.run_python_script 的引用，用于按 SKILL.md 声明的 entrypoints 调用外置技能
            skills_frontmatters: 可选，技能 frontmatter 列表；若未传则默认扫描 src/ui/skills/*/SKILL.md
        """
        self.llm_client = llm_client
        self.run_script_executor = run_script_executor
        self.skills_frontmatters = skills_frontmatters or load_all_skill_frontmatters()

    def _get_entrypoint(self, helper_name: str) -> Optional[Dict[str, Any]]:
        """
        从已加载的 skills frontmatter 中找到某 helper 的 entrypoint 定义。
        约定：frontmatter.entrypoints.<helper_name> 存在则认为可调用。
        """
        for fm in self.skills_frontmatters:
            entrypoints = fm.get("entrypoints") or {}
            if not isinstance(entrypoints, dict):
                continue
            ep = entrypoints.get(helper_name)
            if isinstance(ep, dict):
                ep = dict(ep)
                ep["_skill_base_dir"] = fm.get("_skill_base_dir")
                ep["_skill_md_path"] = fm.get("_skill_md_path")
                return ep
        return None

    def _invoke_skill_helper(
        self,
        helper_name: str,
        payload: Dict[str, Any],
        timeout: int = 30,
    ) -> Optional[Any]:
        """
        按 SKILL.md frontmatter.entrypoints.<helper_name> 的声明，通过 run_python_script 调用外置技能。
        I/O 约定：通过 input_json/output_json 文件交互，脚本/模块负责写 output_json。
        """
        if not self.run_script_executor:
            logger.debug("skill 调用跳过（未注入 run_script_executor）| helper=%s", helper_name)
            return None
        ep = self._get_entrypoint(helper_name)
        if not ep:
            logger.debug("skill 未命中 entrypoint（SKILL.md frontmatter 无定义）| helper=%s", helper_name)
            return None

        skill_base_dir = ep.get("_skill_base_dir") or ""
        kind = (ep.get("kind") or "python").lower()
        module = ep.get("module")
        script = ep.get("script")
        args_tpl = ep.get("args") or []
        if not isinstance(args_tpl, list):
            return None

        with tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False, encoding="utf-8") as f_in:
            json.dump(payload, f_in, ensure_ascii=False)
            input_json = f_in.name
        with tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False, encoding="utf-8") as f_out:
            # 先写空对象，脚本可覆盖
            f_out.write("{}")
            output_json = f_out.name

        try:
            args = []
            for a in args_tpl:
                if not isinstance(a, str):
                    continue
                args.append(
                    a.replace("{baseDir}", skill_base_dir)
                    .replace("{input_json}", input_json)
                    .replace("{output_json}", output_json)
                )

            if kind != "python":
                logger.debug("skill entrypoint kind 不支持，回退默认逻辑 | helper=%s | kind=%s", helper_name, kind)
                return None

            result: Dict[str, Any]
            if module and isinstance(module, str) and module.strip():
                logger.debug(
                    "调用 skill(module) | helper=%s | module=%s | cwd=%s | args=%s",
                    helper_name,
                    module.strip(),
                    skill_base_dir,
                    args,
                )
                result = self.run_script_executor(module=module.strip(), args=args, cwd=skill_base_dir or None, timeout=timeout)
            elif script and isinstance(script, str) and script.strip():
                sp = script.replace("{baseDir}", skill_base_dir)
                logger.debug(
                    "调用 skill(script) | helper=%s | script=%s | cwd=%s | args=%s",
                    helper_name,
                    sp,
                    skill_base_dir,
                    args,
                )
                result = self.run_script_executor(script_path=sp, args=args, cwd=skill_base_dir or None, timeout=timeout)
            else:
                logger.debug("skill entrypoint 缺少 module/script，回退默认逻辑 | helper=%s", helper_name)
                return None

            if not result.get("success"):
                logger.debug(
                    "skill 执行失败，回退默认逻辑 | helper=%s | returncode=%s | stderr=%s",
                    helper_name,
                    result.get("returncode"),
                    (result.get("stderr") or "")[:300],
                )
                return None
            try:
                out_obj = json.loads(Path(output_json).read_text(encoding="utf-8"))
                if isinstance(out_obj, dict) and "result" in out_obj:
                    logger.debug(
                        "skill 执行成功并返回 result | helper=%s | result=%s",
                        helper_name,
                        out_obj.get("result"),
                    )
                    return out_obj.get("result")
            except Exception:
                logger.debug("skill 输出文件解析失败，回退默认逻辑 | helper=%s", helper_name)
                return None
            return None
        finally:
            Path(input_json).unlink(missing_ok=True)
            Path(output_json).unlink(missing_ok=True)

    # ------------------------------------------------------------------
    # LLM 格式二分发：根据 LLM 返回的 skill_name 调用对应技能
    # ------------------------------------------------------------------

    _NODE_SELECTION_SKILLS = frozenset({
        "choose_best_input_target",
        "choose_best_click_target",
        "choose_best_checkbox_target",
        "find_switch_in_row",
    })

    _SELECTOR_BUILD_SKILLS = frozenset({
        "build_dropdown_option_selector",
        "build_el_select_trigger_selector",
        "build_checkbox_selector",
        "build_tree_checkbox_selector",
        "build_tree_node_selector",
    })

    # component_type → skill_name（反向映射，用于自动检测）
    _COMPONENT_TYPE_TO_SKILL = {
        "select_trigger": "build_el_select_trigger_selector",
        "dropdown_option": "build_dropdown_option_selector",
        "checkbox": "build_checkbox_selector",
        "tree_checkbox": "build_tree_checkbox_selector",
        "tree_node": "build_tree_node_selector",
    }

    # intent 关键词 → component_type
    _INTENT_COMPONENT_PATTERNS = [
        # el-select 触发器：须含「展开」类语境，避免与「下拉选项」混淆
        (["下拉框", "下拉菜单", "下拉栏"], "select_trigger", ["展开", "展开按钮"]),
        (["勾选", "取消勾选", "复选框", "checkbox"], "tree_checkbox", ["树", "tree", "treeitem", "节点"]),
        (["勾选", "取消勾选", "复选框", "checkbox", "选中", "取消选中"], "checkbox", []),
        (["下拉", "选项", "dropdown", "option", "select", "级联"], "dropdown_option", []),
        (["展开", "收起", "折叠", "树节点", "tree"], "tree_node", []),
    ]

    # skill_name → component_structures 中的 component_type 键
    _SKILL_TO_COMPONENT_TYPE = {
        "build_dropdown_option_selector": "dropdown_option",
        "build_el_select_trigger_selector": "select_trigger",
        "build_checkbox_selector": "checkbox",
        "build_tree_checkbox_selector": "tree_checkbox",
        "build_tree_node_selector": "tree_node",
    }

    def _dispatch_skill_from_llm(
        self,
        skill_name: str,
        base_node_index: Optional[int],
        semantic_dom: List[Dict[str, Any]],
        intent: str,
        action_type: Optional[str] = None,
        action_value: Optional[str] = None,
        component_library: Optional[str] = None,
        target_text: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        根据 LLM 格式二返回的 skill_name 分发调用。

        - 节点选择类（2A）：调用外置脚本返回精炼 node_index
        - selector 构建类（2B）：从 SKILL.md component_structures 中按需查找
          click_target 模板，替换 {{text}} 后返回 recommended_selector

        Returns:
            {
                "node_index": int or None,
                "recommended_selector": str or None,
                "component_library": str or None,
            }
        """
        empty: Dict[str, Any] = {"node_index": None, "recommended_selector": None, "component_library": None}

        if skill_name in self._NODE_SELECTION_SKILLS:
            payload: Dict[str, Any] = {
                "semantic_dom": semantic_dom,
                "base_node_index": base_node_index,
                "intent": intent,
            }
            if skill_name == "choose_best_input_target":
                payload["expected_text"] = action_value or ""

            result = self._invoke_skill_helper(skill_name, payload)
            idx = None
            if isinstance(result, int):
                idx = result
            elif result is not None:
                try:
                    idx = int(result)
                except (ValueError, TypeError):
                    pass
            return {"node_index": idx if idx is not None else base_node_index, "recommended_selector": None, "component_library": None}

        if skill_name in self._SELECTOR_BUILD_SKILLS:
            lib = (component_library or "unknown").strip()
            txt = (target_text or "").strip()
            comp_type = self._SKILL_TO_COMPONENT_TYPE.get(skill_name, "")

            # 从 SKILL.md frontmatter 按需查找组件 HTML 结构 + 可点击元素 HTML
            structure = get_component_structure(self.skills_frontmatters, lib, comp_type)
            if structure and txt:
                selector = self._build_selector_via_llm(
                    component_library=lib,
                    component_type=comp_type,
                    target_text=txt,
                    html_structure=structure.get("html", ""),
                    click_target_html=structure.get("click_target", ""),
                )
                if selector:
                    logger.info(
                        "LLM 生成 selector | skill=%s | lib=%s | comp=%s | target_text=%s | selector=%s",
                        skill_name, lib, comp_type, txt, selector,
                    )
                    return {"node_index": base_node_index, "recommended_selector": selector, "component_library": lib}
                logger.warning("LLM 未能生成有效 selector，回退常规构建")
            else:
                if not structure:
                    logger.warning("未找到组件结构 | lib=%s | comp=%s，回退常规构建", lib, comp_type)
                if not txt:
                    logger.warning("LLM 未提供 target_text，回退常规构建")
            return {"node_index": base_node_index, "recommended_selector": None, "component_library": lib}

        logger.warning("LLM 请求了未知技能: %s，忽略并回退", skill_name)
        return empty

    def _build_selector_via_llm(
        self,
        component_library: str,
        component_type: str,
        target_text: str,
        html_structure: str,
        click_target_html: str,
    ) -> Optional[str]:
        """
        根据组件 HTML 结构和可点击元素 HTML 片段，调用 LLM 生成 XPath selector。
        """
        prompt = (
            f"根据以下信息，生成一个 Playwright 可用的 XPath selector。\n\n"
            f"组件库：{component_library}\n"
            f"组件类型：{component_type}\n"
            f"目标文本：{target_text}\n\n"
            f"该组件的典型 HTML 结构：\n{html_structure}\n\n"
            f"需要点击的元素（HTML 片段）：\n{click_target_html}\n\n"
            f"要求：\n"
            f"1. 用目标文本「{target_text}」做文本锚定（用 normalize-space(.) 或 contains）\n"
            f"2. 最终定位到「需要点击的元素」所描述的那个 HTML 元素\n"
            f"3. XPath 末尾加 [1] 确保唯一\n"
            f"4. 只输出一行纯 XPath 字符串，以 (// 开头，以 )[1] 结尾，不要输出其他任何内容\n"
        )

        system = (
            "你是 XPath 构建专家。根据用户提供的 HTML 结构和需要点击的元素片段，"
            "生成精确的 XPath selector。只输出一行 XPath，不要解释。"
        )

        try:
            raw = self.llm_client.llm.chat(prompt=prompt, system_prompt=system)
            xpath = raw.strip()
            # 清理可能的 markdown 代码块包裹
            if xpath.startswith("```"):
                # 处理 ```lang\nxpath``` 和 ```xpath``` 两种格式
                lines = xpath.split("\n", 1)
                if len(lines) > 1:
                    # 多行格式：第一行是 ```lang，取后续行
                    xpath = lines[-1]
                else:
                    # 单行格式：去掉开头 ``` 和可能的语言标识
                    xpath = xpath[3:]
                    # 去掉可能的语言标识（如 ```xpath//div）
                    if xpath and not xpath.startswith("/") and not xpath.startswith("("):
                        xpath = xpath.lstrip("abcdefghijklmnopqrstuvwxyz")
            if xpath.endswith("```"):
                xpath = xpath[:-3]
            xpath = xpath.strip().strip("`").strip('"').strip("'").strip()

            if xpath and ("/" in xpath or "role=" in xpath):
                return xpath
            logger.debug("LLM 返回的 XPath 不合法: %s", xpath[:200])
            return None
        except Exception as e:
            logger.warning("调用 LLM 生成 XPath 失败: %s", e)
            return None

    # ------------------------------------------------------------------
    # 自动检测：当 LLM 返回格式一时，系统主动尝试 skill 路径
    # ------------------------------------------------------------------

    def _detect_component_library_from_dom(
        self,
        semantic_dom: List[Dict[str, Any]],
    ) -> Optional[str]:
        """从 semantic DOM 元素的 class 中识别组件库（基于 SKILL.md 的 class_features）。"""
        class_features_map: Dict[str, List[str]] = {}
        for fm in self.skills_frontmatters:
            structs = fm.get("component_structures")
            if not isinstance(structs, dict):
                continue
            for lib_name, lib_conf in structs.items():
                if not isinstance(lib_conf, dict):
                    continue
                features = lib_conf.get("class_features")
                if isinstance(features, list):
                    class_features_map[lib_name] = [str(f).lower() for f in features]

        if not class_features_map:
            return None

        hit_counts: Dict[str, int] = {}
        for node in semantic_dom:
            cls = str(node.get("class") or node.get("className") or "").lower()
            if not cls:
                attrs = node.get("attributes") or {}
                cls = str(attrs.get("class") or "").lower()
            if not cls:
                continue
            for lib_name, prefixes in class_features_map.items():
                for prefix in prefixes:
                    if prefix in cls:
                        hit_counts[lib_name] = hit_counts.get(lib_name, 0) + 1
                        break

        if not hit_counts:
            return None
        return max(hit_counts, key=hit_counts.get)

    def _detect_component_type_from_intent(
        self,
        intent: str,
        action_type: Optional[str],
    ) -> Optional[str]:
        """
        根据 intent 关键词和 action_type 推断组件类型。
        只对 click 类动作检测 selector 构建类组件。
        """
        if action_type and action_type not in ("click", "fill", "check", "uncheck", "toggle", "select"):
            return None

        lower_intent = intent.lower()

        for keywords, comp_type, context_keywords in self._INTENT_COMPONENT_PATTERNS:
            if any(kw in lower_intent for kw in keywords):
                if context_keywords:
                    if any(ck in lower_intent for ck in context_keywords):
                        return comp_type
                else:
                    return comp_type
        return None

    @staticmethod
    def _extract_target_text_from_intent(intent: str) -> Optional[str]:
        """
        从 intent 中提取目标文本，支持多种引号和常见句式。
        例如 '勾选菜单根复选框' → '菜单根'，'选择下拉选项「北京」' → '北京'
        """
        import re
        # 引号包裹的文本优先
        for pat in (
            r'[「"\'](.*?)[」"\'"]',
            r'选[择中](?:下拉)?(?:选项|项)?[：:]*\s*(.+?)(?:\s|$)',
        ):
            m = re.search(pat, intent)
            if m and m.group(1).strip():
                return m.group(1).strip()

        # Element Plus el-select 触发器：从「弹窗中的分类标签下拉框」类句式取字段名
        for pat in (
            r"(?:弹窗|对话框|抽屉|窗口)中的\s*[\"']?(.+?)[\"']?\s*下拉框",
            r"(?:弹窗|对话框|抽屉|窗口)中的\s*[\"']?(.+?)[\"']?\s*下拉菜单",
            r"(?:弹窗|对话框|抽屉|窗口)中的\s*[\"']?(.+?)[\"']?\s*下拉栏",
            r"中的\s*[\"']?(.+?)[\"']?\s*下拉框\s*展开",
            r"中的\s*[\"']?(.+?)[\"']?\s*下拉菜单\s*展开",
        ):
            m = re.search(pat, intent)
            if m and m.group(1).strip():
                lab = m.group(1).strip().strip('"\'')
                if 1 <= len(lab) <= 50:
                    return lab

        # 关键词后的名词提取（树/节点等前缀会被剥离）
        suffix_patterns = [
            r'(?:勾选|取消勾选|选中|取消选中)\s*(?:树节点|树|节点)?\s*(.+?)(?:的?复选框|checkbox|$)',
            r'(?:下拉|dropdown).*?选[择中]\s*(.+?)(?:\s|$)',
        ]

        for pat in suffix_patterns:
            m = re.search(pat, intent, re.IGNORECASE)
            if m and m.group(1).strip():
                return m.group(1).strip()

        return None

    @staticmethod
    def _extract_feature_menu_target_from_intent(intent: str) -> Optional[str]:
        """
        从 feature_titles 菜单导航 intent 中提取目标菜单名（优先取「...」中的文本）。
        例如：点击用于切换到「工作流」模块 -> 工作流
        """
        import re
        if not intent:
            return None
        for pattern in (r"「([^」]+)」", r'"([^"]+)"', r"'([^']+)'"):
            m = re.search(pattern, intent)
            if m and (m.group(1) or "").strip():
                return m.group(1).strip()
        return None

    @staticmethod
    def _menu_node_matches_target(node: Dict[str, Any], target: str) -> bool:
        """菜单导航校验：节点语义必须包含目标菜单名。"""
        if not target:
            return True
        text = str(node.get("text") or "")
        name = str(node.get("name") or "")
        placeholder = str(node.get("placeholder") or "")
        aria = node.get("aria") or {}
        aria_label = str(aria.get("aria-label") or "") if isinstance(aria, dict) else ""
        merged = f"{text} {name} {placeholder} {aria_label}"
        return target in merged

    def _try_auto_skill_selector(
        self,
        semantic_dom: List[Dict[str, Any]],
        intent: str,
        action_type: Optional[str],
        node_index: int,
    ) -> Optional[Dict[str, Any]]:
        """
        LLM 返回格式一后，系统主动检测是否可以走 skill 路径构建更精确的 selector。

        Returns:
            {"recommended_selector": str, "component_library": str} 或 None
        """
        comp_type = self._detect_component_type_from_intent(intent, action_type)
        if not comp_type:
            return None

        skill_name = self._COMPONENT_TYPE_TO_SKILL.get(comp_type)
        if not skill_name:
            return None

        lib = self._detect_component_library_from_dom(semantic_dom)
        if not lib:
            logger.debug("自动 skill 检测：未能从 DOM 识别组件库，跳过")
            return None

        target_text = self._extract_target_text_from_intent(intent)
        if not target_text:
            logger.debug("自动 skill 检测：未能从 intent 提取目标文本，跳过")
            return None

        logger.info(
            "自动 skill 检测命中 | comp_type=%s | skill=%s | lib=%s | target_text=%s",
            comp_type, skill_name, lib, target_text,
        )

        structure = get_component_structure(self.skills_frontmatters, lib, comp_type)
        if not structure:
            logger.debug("自动 skill 检测：未找到组件结构 | lib=%s | comp=%s", lib, comp_type)
            return None

        selector = self._build_selector_via_llm(
            component_library=lib,
            component_type=comp_type,
            target_text=target_text,
            html_structure=structure.get("html", ""),
            click_target_html=structure.get("click_target", ""),
        )
        if selector:
            logger.info(
                "自动 skill 生成 selector | lib=%s | comp=%s | target_text=%s | selector=%s",
                lib, comp_type, target_text, selector,
            )
            return {"recommended_selector": selector, "component_library": lib}

        logger.debug("自动 skill 检测：LLM 未生成有效 selector")
        return None

    def resolve(
        self,
        semantic_dom: List[Dict[str, Any]],
        intent: str,
        action_type: Optional[str] = None,
        action_value: Optional[str] = None,
        *,
        feature_titles_menu_nav: bool = False,
        excluded_selectors: Optional[List[str]] = None,
        resolver_hint: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        根据语义 DOM 和动作意图选择目标元素节点
        
        Args:
            semantic_dom: 语义 DOM 元素列表（来自 semantic_dom.extract）
            intent: 动作意图描述
            action_type: 动作类型（fill、click、assert_text 等），用于过滤候选元素
            action_value: 动作的值（如 assert_text 的期望文本），用于更准确地选择元素
            feature_titles_menu_nav: 是否为 navigate_to_feature 的侧栏菜单点击；为 True 时若首轮
                confidence < 0.5 则不发起二次 LLM，并返回 node_index=None（上层不执行点击）。
                为 True 时模型可返回 ``skip_navigation``，由上层视为「不跳转」成功。
            resolver_hint: 步骤后校验失败时由策略 LLM 给出的解析线索，会写入 user prompt 供消歧。
        
        Returns:
            包含 node_index, reason, confidence 的字典：
            {
                "node_index": 元素在 semantic_dom 中的索引,
                "reason": "选择原因",
                "confidence": 0.0-1.0 之间的置信度
            }
        """
        if not semantic_dom:
            logger.warning("语义 DOM 为空，无法解析元素")
            return {"node_index": None, "reason": None, "confidence": 0.0}
        
        if not intent:
            logger.warning("动作意图为空，无法解析元素")
            return {"node_index": None, "reason": None, "confidence": 0.0}
        
        # 根据 action_type 预过滤候选元素
        filtered_dom = self._filter_by_action_type(semantic_dom, action_type)
        if not filtered_dom:
            logger.warning(f"根据 action_type={action_type} 过滤后，没有符合条件的候选元素")
            return {"node_index": None, "reason": f"没有符合 action_type={action_type} 的元素", "confidence": 0.0}

        # 为过滤后的候选元素显式补充其在原始 semantic_dom 中的索引，
        # 提示 LLM 直接返回原始索引，避免后续做 filtered -> original 的复杂映射。
        annotated_filtered_dom: List[Dict[str, Any]] = []
        original_index_by_id = {id(element): idx for idx, element in enumerate(semantic_dom)}
        for fi, filtered_element in enumerate(filtered_dom):
            original_index = original_index_by_id.get(id(filtered_element))
            if original_index is None:
                try:
                    original_index = semantic_dom.index(filtered_element)
                except ValueError:
                    original_index = fi
            enriched = dict(filtered_element)
            enriched["original_index"] = original_index
            annotated_filtered_dom.append(enriched)
        
        try:
            # 构建 USER PROMPT（使用过滤后的元素列表）
            user_prompt = self._build_user_prompt(
                annotated_filtered_dom,
                intent,
                action_type,
                action_value,
                feature_titles_menu_nav=feature_titles_menu_nav,
                excluded_selectors=excluded_selectors,
                resolver_hint=resolver_hint,
            )
            # 调用 LLM 进行元素选择
            raw_response = self.llm_client.llm.chat(
                prompt=user_prompt,
                system_prompt=RUNTIME_SYSTEM_PROMPT
            )
            
            # 解析 LLM 响应
            result = self._parse_response(raw_response)

            if result.get("skip_navigation") and not feature_titles_menu_nav:
                logger.info("忽略非菜单导航场景下的 skip_navigation，按无有效 node 继续解析")
                result = {"node_index": None, "reason": None, "confidence": 0.0}
            elif feature_titles_menu_nav and result.get("skip_navigation"):
                logger.info(
                    "菜单导航：模型选择不跳转 | reason=%s",
                    (result.get("reason") or "")[:200],
                )
                return {
                    "node_index": None,
                    "skip_navigation": True,
                    "reason": str(result.get("reason") or "").strip(),
                    "confidence": float(result.get("confidence", 1.0)),
                }

            # ── 格式二：LLM 请求调用技能 ──
            use_skill = result.get("use_skill")
            if isinstance(use_skill, dict):
                skill_name = str(use_skill.get("skill_name") or "").strip()
                base_index = use_skill.get("node_index")
                skill_reason = str(use_skill.get("reason") or "")
                llm_component_lib = use_skill.get("component_library")
                llm_target_text = use_skill.get("target_text")
                logger.info(
                    "LLM 请求调用技能 | skill=%s | base_node_index=%s | lib=%s | target_text=%s | reason=%s",
                    skill_name, base_index,
                    llm_component_lib, llm_target_text,
                    skill_reason[:120],
                )
                dispatch_result = self._dispatch_skill_from_llm(
                    skill_name=skill_name,
                    base_node_index=base_index if isinstance(base_index, int) else None,
                    semantic_dom=semantic_dom,
                    intent=intent,
                    action_type=action_type,
                    action_value=action_value,
                    component_library=str(llm_component_lib) if llm_component_lib else None,
                    target_text=str(llm_target_text) if llm_target_text else None,
                )
                final_idx = dispatch_result.get("node_index")
                rec_sel = dispatch_result.get("recommended_selector")
                if final_idx is not None and isinstance(final_idx, int):
                    # 确保 skill 返回的索引在合法范围内
                    if final_idx < 0 or final_idx >= len(semantic_dom):
                        logger.warning(
                            "skill %s 返回 node_index=%s 超出范围 [0, %d)，忽略",
                            skill_name, final_idx, len(semantic_dom),
                        )
                        final_idx = None
                    else:
                        ret = {
                            "node_index": final_idx,
                            "reason": f"[skill:{skill_name}] {skill_reason}",
                            "confidence": 0.85,
                        }
                        if rec_sel:
                            ret["recommended_selector"] = rec_sel
                        if dispatch_result.get("component_library"):
                            ret["component_library"] = dispatch_result["component_library"]
                        # 2A 仅精炼节点索引时，仍可自动走 2B（如 el-select 触发器按 SKILL 结构生成 XPath）
                        if action_type == "click" and not ret.get("recommended_selector"):
                            auto_skill = self._try_auto_skill_selector(
                                semantic_dom=semantic_dom,
                                intent=intent,
                                action_type=action_type,
                                node_index=final_idx,
                            )
                            if auto_skill and auto_skill.get("recommended_selector"):
                                ret["recommended_selector"] = auto_skill["recommended_selector"]
                                ret["component_library"] = auto_skill.get("component_library")
                        return ret
                logger.warning("技能 %s 未返回有效结果，回退到格式一解析", skill_name)

            # ── 格式一：直接返回 node_index ──
            node_index = result.get("node_index")
            if node_index is None or not isinstance(node_index, int):
                target = result.get("target")
                if isinstance(target, dict):
                    node_index = target.get("node_index")
                    if isinstance(node_index, int):
                        result["node_index"] = node_index
                        result["reason"] = target.get("reason", result.get("reason"))
                        result["confidence"] = target.get("confidence", result.get("confidence"))

            # 第一轮 LLM 是否给出了「可直接用于原始 semantic_dom」的有效索引（未因无效而走兜底）
            first_llm_gave_valid_index = True

            node_index = result.get("node_index")
            if node_index is None or not isinstance(node_index, int):
                logger.info("LLM 未返回有效的 node_index，尝试从语义 DOM 中查找")
                first_llm_gave_valid_index = False
                result = self._fallback_resolve(annotated_filtered_dom, intent, action_type)
            
            node_index = result.get("node_index")
            if node_index is not None:
                if node_index < 0 or node_index >= len(semantic_dom):
                    if 0 <= node_index < len(annotated_filtered_dom):
                        original_index = annotated_filtered_dom[node_index].get("original_index")
                        if isinstance(original_index, int):
                            logger.warning(
                                "LLM 返回的 node_index=%s 更像过滤后列表位置，自动转换为原始索引 %s",
                                node_index,
                                original_index,
                            )
                            result["node_index"] = original_index
                        else:
                            logger.warning(f"node_index {node_index} 超出原始范围 [0, {len(semantic_dom)})，使用兜底解析")
                            first_llm_gave_valid_index = False
                            result = self._fallback_resolve(annotated_filtered_dom, intent, action_type)
                    else:
                        logger.warning(f"node_index {node_index} 超出原始范围 [0, {len(semantic_dom)})，使用兜底解析")
                        first_llm_gave_valid_index = False
                        result = self._fallback_resolve(annotated_filtered_dom, intent, action_type)

            final_index = result.get("node_index")
            first_confidence = result.get("confidence", 0.0)

            # ── 二次 LLM（取消 action_type 过滤）+ 祖先爬升 ──
            # 触发条件：第一轮置信度过低，或第一轮 LLM 未返回有效 node_index（已走本地兜底）
            should_retry_llm = bool(action_type) and (
                first_confidence <= 0.3 or not first_llm_gave_valid_index
            )
            if feature_titles_menu_nav and first_confidence < 0.5:
                logger.info(
                    "feature_titles 菜单导航：首轮置信度 %.2f < 0.5，跳过二次 LLM且不执行点击",
                    first_confidence,
                )
                return {
                    "node_index": None,
                    "reason": f"菜单导航置信度过低（{first_confidence:.2f}），不执行点击",
                    "confidence": float(first_confidence),
                }

            if should_retry_llm:
                if not first_llm_gave_valid_index:
                    logger.info(
                        "第一轮 LLM 未返回有效 node_index，取消 action_type 过滤，发起二次 LLM",
                    )
                else:
                    logger.info(
                        "第一轮置信度过低（%.2f），取消 action_type 过滤，发起二次 LLM",
                        first_confidence,
                    )
                try:
                    # 用完整 semantic_dom（不过滤）重新标注
                    unfiltered_annotated: List[Dict[str, Any]] = []
                    for ui, elem in enumerate(semantic_dom):
                        enriched = dict(elem)
                        enriched["original_index"] = ui
                        unfiltered_annotated.append(enriched)

                    retry_prompt = self._build_user_prompt(
                        unfiltered_annotated,
                        intent,
                        None,
                        action_value,
                        feature_titles_menu_nav=feature_titles_menu_nav,
                        excluded_selectors=excluded_selectors,
                        resolver_hint=resolver_hint,
                    )
                    retry_raw = self.llm_client.llm.chat(
                        prompt=retry_prompt,
                        system_prompt=TEXT_ANCHOR_RETRY_SYSTEM_PROMPT,
                    )
                    retry_result = self._parse_response(retry_raw)
                    if (
                        feature_titles_menu_nav
                        and retry_result.get("skip_navigation")
                    ):
                        logger.info(
                            "二次 LLM：菜单导航选择不跳转 | reason=%s",
                            (retry_result.get("reason") or "")[:200],
                        )
                        return {
                            "node_index": None,
                            "skip_navigation": True,
                            "reason": str(retry_result.get("reason") or "").strip(),
                            "confidence": float(retry_result.get("confidence", 1.0)),
                        }
                    retry_idx = retry_result.get("node_index")
                    if retry_idx is None:
                        target = retry_result.get("target")
                        if isinstance(target, dict):
                            retry_idx = target.get("node_index")

                    if isinstance(retry_idx, int) and 0 <= retry_idx < len(semantic_dom):
                        logger.info(
                            "二次 LLM 返回 node_index=%d | tag=%s | text=%s",
                            retry_idx,
                            semantic_dom[retry_idx].get("tag"),
                            (semantic_dom[retry_idx].get("text") or "")[:40],
                        )
                        # 检查该节点是否符合 action_type，若不符合则做祖先爬升
                        if self._node_matches_action_type(semantic_dom[retry_idx], action_type):
                            final_index = retry_idx
                            result = {
                                "node_index": final_index,
                                "reason": f"二次LLM（无类型过滤）直接命中",
                                "confidence": 0.75,
                            }
                        else:
                            climbed = self._climb_to_matching_node(
                                semantic_dom, retry_idx, action_type, intent,
                            )
                            if climbed is not None:
                                logger.info(
                                    "祖先爬升命中 | from=%d -> to=%d | tag=%s",
                                    retry_idx, climbed, semantic_dom[climbed].get("tag"),
                                )
                                final_index = climbed
                                result = {
                                    "node_index": final_index,
                                    "reason": f"二次LLM + 祖先爬升（{retry_idx}->{climbed}）",
                                    "confidence": 0.70,
                                }
                            else:
                                logger.debug("祖先爬升未找到匹配 action_type=%s 的节点", action_type)
                    else:
                        logger.debug("二次 LLM 未返回有效 node_index: %s", retry_idx)
                except Exception as e:
                    logger.warning("二次 LLM 重试失败: %s", e)

            # ── 格式一也尝试自动走 skill 路径 ──
            ret = {
                "node_index": final_index,
                "reason": result.get("reason", "未提供原因"),
                "confidence": result.get("confidence", 0.0),
            }
            if feature_titles_menu_nav and isinstance(final_index, int):
                target_menu = ElementResolver._extract_feature_menu_target_from_intent(intent)
                selected = semantic_dom[final_index]
                if target_menu and not self._menu_node_matches_target(selected, target_menu):
                    logger.warning(
                        "feature_titles 菜单导航命中元素与目标不一致，拒绝点击 | target=%s | node_index=%d | tag=%s | text=%s",
                        target_menu,
                        final_index,
                        selected.get("tag"),
                        (selected.get("text") or "")[:40],
                    )
                    return {
                        "node_index": None,
                        "reason": f"菜单导航命中元素与目标不一致（target={target_menu}）",
                        "confidence": 0.0,
                    }
            if final_index is not None and isinstance(final_index, int):
                auto_skill = self._try_auto_skill_selector(
                    semantic_dom=semantic_dom,
                    intent=intent,
                    action_type=action_type,
                    node_index=final_index,
                )
                if auto_skill:
                    ret["recommended_selector"] = auto_skill["recommended_selector"]
                    ret["component_library"] = auto_skill["component_library"]
            return ret

        except Exception as e:
            logger.error("元素决策解析失败: %s", e, exc_info=True)
            return self._fallback_resolve(annotated_filtered_dom, intent, action_type)
    
    def _filter_by_action_type(
        self,
        semantic_dom: List[Dict[str, Any]],
        action_type: Optional[str],
    ) -> List[Dict[str, Any]]:
        """
        根据 action_type 过滤候选元素
        
        Args:
            semantic_dom: 语义 DOM 元素列表
            action_type: 动作类型（fill、click、assert_text 等）
        
        Returns:
            过滤后的元素列表
        """
        if not action_type:
            return semantic_dom
        
        action_type_lower = action_type.lower()
        filtered = []
        for element in semantic_dom:
            tag = element.get("tag", "").lower()
            role = element.get("role", "").lower() if element.get("role") else ""
            
            if action_type_lower == "fill":
                # fill 操作：只允许可编辑的可输入元素（排除 readonly 等）
                if tag in ("input", "textarea"):
                    input_type = (element.get("type") or "text").lower()
                    if tag == "input" and input_type in (
                        "button", "submit", "reset", "checkbox", "radio", "file", "image", "hidden"
                    ):
                        continue
                    # 排除只读 input（如下拉框的触发输入 el-select__input），无法 fill
                    if tag == "input" and element.get("readOnly"):
                        continue
                    filtered.append(element)
                elif role == "textbox" or element.get("contenteditable"):
                    filtered.append(element)
            
            elif action_type_lower == "click":
                # click 操作：允许可点击元素（不直接选择 input，避免点到隐藏/不可见的原始控件）
                if tag in ("button", "a"):
                    filtered.append(element)
                elif role in ("button", "link", "menuitem", "tab"):
                    filtered.append(element)
                elif tag == "input":
                    input_type = (element.get("type") or "").lower()
                    # 复选框/单选框需要能被点击选中
                    if input_type in ("checkbox", "radio"):
                        filtered.append(element)
                    # 其他 input（text/file/hidden 等）由 label/容器区域触发，跳过
                    else:
                        continue
                else:
                    # 也允许其他元素（可能通过 JS 处理点击），如可点击的 div/span 等
                    filtered.append(element)
            
            elif action_type_lower == "upload":
                # upload 操作：只允许文件输入框
                if tag == "input":
                    input_type = element.get("type", "").lower()
                    # 方法1：直接检查 type="file"
                    if input_type == "file":
                        filtered.append(element)
                    # 方法2：Element UI 等框架可能没有提取 type 属性，但可以通过其他特征识别
                    # 检查：name="file" 且 class 包含 "upload" 关键词
                    elif element.get("name") == "file":
                        class_name = element.get("class", "")
                        if isinstance(class_name, str) and any(keyword in class_name.lower() for keyword in ["upload", "el-upload"]):
                            filtered.append(element)
                # 注意：不允许 button、a 等其他元素，upload 必须定位到 input[type="file"] 或 input[name="file"]
            
            elif action_type_lower in ("check", "uncheck", "toggle"):
                # check/uncheck/toggle：只允许 checkbox/radio 或角色为 switch/checkbox 的元素
                if tag == "input":
                    input_type = (element.get("type") or "").lower()
                    if input_type in ("checkbox", "radio"):
                        filtered.append(element)
                elif role in ("checkbox", "switch"):
                    filtered.append(element)

            elif action_type_lower == "assert_table":
                # assert_table：允许原生 table、表头 th，或表格容器 div（el-table、ant-table 等）
                if tag == "table":
                    filtered.append(element)
                elif tag == "th":
                    filtered.append(element)
                elif tag == "div":
                    class_name = element.get("class") or ""
                    if isinstance(class_name, str):
                        cn = class_name.lower()
                        if any(kw in cn for kw in ("el-table", "ant-table", "table")):
                            filtered.append(element)

            else:
                # 其他操作（assert_text、assert_count 等）：允许所有元素
                filtered.append(element)
        return filtered
    
    def _build_user_prompt(
        self,
        semantic_dom: List[Dict[str, Any]],
        intent: str,
        action_type: Optional[str] = None,
        action_value: Optional[str] = None,
        *,
        feature_titles_menu_nav: bool = False,
        excluded_selectors: Optional[List[str]] = None,
        resolver_hint: Optional[str] = None,
    ) -> str:
        """
        构建 USER PROMPT
        
        Args:
            semantic_dom: 语义 DOM 元素列表（已过滤，且每个元素包含 original_index）
            intent: 动作意图
            action_type: 动作类型
            action_value: 动作的值（如 assert_text 的期望文本）
        
        Returns:
            USER PROMPT 字符串
        """
        filtered_label = "已根据 action_type 过滤" if action_type else "未过滤（完整候选列表）"
        parts = []
        parts.append(f"当前页面可操作元素列表（{filtered_label}）：")
        
        # 格式化元素列表
        for idx, element in enumerate(semantic_dom, start=1):
            element_desc = self._format_element(element)
            original_index = element.get("original_index")
            parts.append(f"{idx}. [node_index={original_index}] {element_desc}")
        
        parts.append("")
        parts.append(f"动作类型（action_type）：{action_type or '未指定'}")
        parts.append(f"用户操作意图：{intent}")
        parts.append("【强约束】选择 node_index 时必须核对元素属性语义（text/placeholder/name/aria-label/role/id/type/class）与 intent 的一致性。")

        if resolver_hint:
            parts.append("")
            parts.append(
                "【重试策略提示】上一步执行后页面校验未通过，策略模型给出如下线索（若与意图冲突以意图为准，但请认真参考）："
            )
            parts.append(str(resolver_hint).strip()[:800])

        if excluded_selectors:
            parts.append("")
            parts.append(
                "【重要】下列选择器表示**上一轮流已经尝试过的元素**（执行后页面校验未通过），"
                "请**不要**再选择会命中相同/等价目标的节点；请从列表中选择**不同**的 node_index："
            )
            for es in excluded_selectors[:16]:
                es_s = str(es).strip()
                if es_s:
                    parts.append(f"  - {es_s[:500]}")

        if feature_titles_menu_nav:
            parts.append("")
            parts.append("**【本步为侧栏/顶栏模块导航】** 请在「点击菜单进入目标模块」与「不跳转」之间二选一：")
            parts.append("1. 若当前页面**已是**意图中的目标模块（例如面包屑、页面标题、侧栏高亮已表明无需再点），或侧栏/顶栏**没有**与意图匹配的安全可点入口，可输出 **格式三**，**不要**强行选择 node_index：")
            parts.append('   {"skip_navigation": true, "reason": "一句话说明为何不点击（中文）"}')
            parts.append("2. 若需要点击菜单项进入目标模块，请使用下方的格式一或格式二，返回有效的 node_index。")
        
        # 对于 click 操作，强调文本内容匹配的重要性
        if action_type == "click":
            # 尝试从 intent 中提取按钮文本关键词
            button_keywords = ["搜索", "提交", "确认", "取消", "重置", "保存", "删除", "编辑", "添加", "上传", "下载"]
            matched_keywords = [kw for kw in button_keywords if kw in intent]
            if matched_keywords:
                parts.append("")
                parts.append(f"**重要提示**：intent 中提到了按钮关键词：{', '.join(matched_keywords)}")
                parts.append("请选择文本内容与这些关键词完全匹配的元素。")
                parts.append("**文本匹配规则**：")
                parts.append("1. 如果 intent 是'点击删除按钮'，必须选择 text='删除' 的按钮，而不是 text='删除当前版本' 或其他包含'删除'的文本。")
                parts.append("2. 如果 intent 是'点击搜索按钮'，必须选择 text='搜索' 的按钮，而不是 text='高级搜索' 或其他包含'搜索'的文本。")
                parts.append("3. 文本必须完全匹配关键词，不能是包含关键词的长文本。")
                parts.append("4. 优先选择 BUTTON 标签的元素，而不是菜单项（LI/MENUITEM）或其他元素。")
            
            # 检查是否涉及弹窗/对话框
            dialog_keywords = ["弹窗", "对话框", "dialog", "modal", "popup", "确认框", "提示框", "操作弹窗"]
            if any(kw in intent for kw in dialog_keywords):
                parts.append("")
                parts.append("**关键提示**：intent 提到了弹窗/对话框中的元素。")
                parts.append("1. **必须优先选择标记为[在弹窗中]的元素**，不要选择弹窗外的元素。")
                parts.append("2. **文本精确匹配优先**：如果 intent 提到'上传按钮'，优先选择 text='上传' 的元素，而不是 text='上传新版本' 或其他包含'上传'的长文本。")
                parts.append("3. **允许非 button 标签**：弹窗内的可点击元素可能不是 button 标签（可能是 em、span、a 等），只要文本匹配且在弹窗内，也要选择。")
                parts.append("4. **label 关联优先**：如果 intent 提到'上传文档'相关，优先选择在 label='上传文档' 表单项内的元素。")
                parts.append("**示例**：intent 是'点击上传弹窗中的上传按钮'：")
                parts.append("  - ✅ 正确：选择 text='上传' 且在弹窗内的元素（即使不是 button 标签）")
                parts.append("  - ❌ 错误：选择 text='上传新版本' 但位于弹窗外的 button 元素")
            
        # 对于 upload 操作，明确说明必须选择文件输入框
        if action_type == "upload":
            parts.append("")
            parts.append("**关键提示**：upload 操作必须选择文件输入框（input[type='file']）。")
            parts.append("1. **只允许选择 input[type='file'] 元素**，不要选择触发文件选择的按钮（button）或其他元素。")
            parts.append("2. 即使按钮能打开文件选择对话框，upload 动作也必须直接定位到文件输入框本身。")
            parts.append("3. 系统会通过 Playwright 的 setInputFiles 方法直接上传文件到 input[type='file']，不需要点击按钮。")
            parts.append("4. 如果 intent 提到'上传文件'、'选择文件'等，必须选择 input[type='file'] 元素。")
            parts.append("**示例**：intent 是'上传附件'或'选择文件'：")
            parts.append("  - ✅ 正确：选择 input[type='file'] 元素（即使它在弹窗内或隐藏）")
            parts.append("  - ❌ 错误：选择 button、span、em 等触发文件选择的元素")
        
        # 对于 fill 操作，强调步骤描述上下文 + placeholder/label 匹配
        if action_type == "fill":
            parts.append("**fill 提示**：多输入框时按 intent 区分表单内 vs 搜索栏，优先 [在弹窗中]。")
        
        # 对于 assert_text，提供期望的文本内容，帮助更准确地选择元素
        if action_type == "assert_text" and action_value:
            parts.append(f"期望的文本内容：{action_value}")
            parts.append("")
            parts.append("重要提示：请选择文本内容与期望文本内容最匹配的元素。")
            parts.append("如果期望文本是具体的文件名等，请选择包含该完整文本或主要部分的元素。")
        
        parts.append("")
        parts.append("请从上述元素列表中选择最匹配的元素，输出 JSON（格式一或格式二）：")
        parts.append("格式一（直接返回）：")
        parts.append('{"target": {"node_index": 0, "reason": "...", "confidence": 0.9}}')
        parts.append("格式二A（节点选择技能）：")
        parts.append('{"use_skill": {"skill_name": "choose_best_click_target", "node_index": 0, "reason": "..."}}')
        parts.append("格式二B（selector 构建技能，提供组件库和目标文本）：")
        parts.append('{"use_skill": {"skill_name": "build_el_select_trigger_selector", "node_index": 0, "component_library": "element-ui", "target_text": "分类标签", "reason": "el-select 展开触发器，需定位 wrapper/combobox"}}')
        parts.append('{"use_skill": {"skill_name": "build_tree_checkbox_selector", "node_index": 0, "component_library": "ant-design", "target_text": "菜单根", "reason": "class 含 ant- 前缀"}}')
        parts.append("")
        parts.append("**重要**：必须返回每个元素前显示的 `[node_index=xxx]` 中的数字，不要返回列表序号 1/2/3。")
        valid_indices = [str(e.get("original_index")) for e in semantic_dom if isinstance(e.get("original_index"), int)]
        parts.append(f"当前可选的有效 node_index 有：{', '.join(valid_indices[:80])}")
        parts.append("如果列表序号是 1. 2. 3.，而元素前显示的是 [node_index=17]，则必须返回 17。")
        parts.append("无论如何必须返回一个最符合要求的索引（格式一）或请求一个技能（格式二）")
        
        return "\n".join(parts)
    
    def _format_element(self, element: Dict[str, Any]) -> str:
        """
        格式化单个元素为可读字符串
        
        Args:
            element: 元素信息字典
        
        Returns:
            格式化后的字符串，例如：'Button | text="提交" | testId="user-submit-btn"'
        """
        tag = element.get("tag", "unknown").upper()
        text = element.get("text", "").strip()
        test_id = element.get("testId")
        role = element.get("role")
        aria = element.get("aria")
        placeholder = element.get("placeholder")
        name = element.get("name")
        node_id = element.get("id")
        node_type = element.get("type")
        title = element.get("title")
        z_index = element.get("zIndex")
        class_name = element.get("class", "")
        
        parts = [tag]
        
        if text:
            # 截断过长的文本
            display_text = text if len(text) <= 50 else text[:50] + "..."
            parts.append(f'text="{display_text}"')
        
        if test_id:
            parts.append(f'testId="{test_id}"')
        
        # 对于 input/textarea 元素，placeholder 是非常重要的语义信息
        if placeholder:
            parts.append(f'placeholder="{placeholder}"')
        
        # name 属性也很有用
        if name:
            parts.append(f'name="{name}"')
        if node_id:
            parts.append(f'id="{node_id}"')
        if node_type:
            parts.append(f'type="{node_type}"')
        if title:
            parts.append(f'title="{title}"')
        
        if role:
            parts.append(f'role="{role}"')
        
        if aria:
            aria_label = aria.get("aria-label")
            if aria_label:
                parts.append(f'aria-label="{aria_label}"')
            aria_desc = aria.get("aria-describedby")
            if aria_desc:
                parts.append(f'aria-describedby="{aria_desc}"')

        # z-index（用于区分前后层级）
        if z_index:
            parts.append(f'z-index="{z_index}"')
        if isinstance(class_name, str) and class_name.strip():
            # 仅保留前几个 class token，避免 prompt 过长
            class_tokens = [t for t in class_name.split() if t][:4]
            if class_tokens:
                parts.append(f'class~="{ " ".join(class_tokens) }"')
        
        # 检查是否在弹窗/对话框中（semantic_dom 抽取时已检测祖先、或通过 class/role/xpath 判断）
        in_dialog = bool(element.get("in_dialog"))
        
        if not in_dialog and isinstance(class_name, str):
            if any(keyword in class_name.lower() for keyword in ["dialog", "modal", "overlay", "message-box", "drawer"]):
                parts.append("[在弹窗中]")
                in_dialog = True
            elif role == "dialog":
                parts.append("[在弹窗中]")
                in_dialog = True
        
        xpath = element.get("xpath_candidate", "")
        if not in_dialog and xpath:
            xpath_lower = xpath.lower()
            if any(keyword in xpath_lower for keyword in ["dialog", "modal", "overlay", "drawer"]):
                parts.append("[在弹窗中]")
                in_dialog = True
        
        # 标记：如果是文本元素但在弹窗内，可能是可点击的
        if in_dialog and tag in ("em", "span", "p") and not role and tag != "button":
            parts.append("[可点击文本]")
        
        return " | ".join(parts)
    
    def _parse_response(self, raw_response: str) -> Dict[str, Any]:
        """
        解析 LLM 响应
        
        Args:
            raw_response: LLM 原始响应
        
        Returns:
            解析后的结果字典
        """
        try:
            parsed = self.llm_client._extract_json(raw_response)

            # 格式三：菜单导航 — 显式不跳转（与 feature_titles_menu_nav 配套）
            if parsed.get("skip_navigation") is True:
                return {
                    "skip_navigation": True,
                    "reason": parsed.get("reason"),
                    "node_index": None,
                    "confidence": float(parsed.get("confidence", 1.0)),
                }
            _tgt0 = parsed.get("target")
            if isinstance(_tgt0, dict) and _tgt0.get("skip_navigation") is True:
                return {
                    "skip_navigation": True,
                    "reason": _tgt0.get("reason") or parsed.get("reason"),
                    "node_index": None,
                    "confidence": float(_tgt0.get("confidence", parsed.get("confidence", 1.0))),
                }

            # 格式二：use_skill
            if "use_skill" in parsed and isinstance(parsed.get("use_skill"), dict):
                return {"use_skill": parsed["use_skill"]}

            # 格式一：target
            target = parsed.get("target", {})
            
            return {
                "node_index": target.get("node_index"),
                "reason": target.get("reason"),
                "confidence": target.get("confidence", 0.0)
            }
            
        except (json.JSONDecodeError, KeyError, ValueError) as e:
            logger.warning("解析 LLM 响应失败: %s，原始响应: %s", e, raw_response[:200])
            return {"node_index": None, "reason": None, "confidence": 0.0}
    
    def _node_matches_action_type(self, node: Dict[str, Any], action_type: Optional[str]) -> bool:
        """判断节点是否符合 action_type 要求的元素类型"""
        if not action_type:
            return True
        tag = (node.get("tag") or "").lower()
        role = (node.get("role") or "").lower()
        at = action_type.lower()
        if at == "fill":
            if tag in ("input", "textarea"):
                input_type = (node.get("type") or "text").lower()
                if input_type in ("button", "submit", "reset", "checkbox", "radio", "file", "image", "hidden"):
                    return False
                if node.get("readOnly"):
                    return False
                return True
            return role == "textbox" or bool(node.get("contenteditable"))
        if at == "click":
            return tag in ("button", "a", "li", "div", "span", "em", "label") or role in (
                "button", "link", "menuitem", "tab", "option", "treeitem", "checkbox",
            )
        return True

    def _fill_field_match_score(self, fill_field: str, placeholder: str, aria_label: str) -> float:
        """字段名与 placeholder/aria 的匹配分（支持整词与半词，适配中文）。"""
        fl = (fill_field or "").strip().lower()
        if not fl:
            return 0.0
        ph = (placeholder or "").lower()
        al = (aria_label or "").lower()
        s = 0.0
        if fl in ph:
            s += 5.0
        if fl in al:
            s += 3.0
        if len(fl) >= 4:
            half = len(fl) // 2
            a, b = fl[:half], fl[half:]
            if len(a) >= 2 and a in ph:
                s += 2.0
            if len(b) >= 2 and b in ph:
                s += 2.0
            if len(a) >= 2 and a in al:
                s += 1.5
            if len(b) >= 2 and b in al:
                s += 1.5
        return s

    def _climb_to_matching_node(
        self,
        semantic_dom: List[Dict[str, Any]],
        anchor_idx: int,
        action_type: str,
        intent: str,
    ) -> Optional[int]:
        """
        从 anchor_idx 出发，在 semantic_dom 中寻找附近（xpath 前缀相近）的匹配 action_type 的节点。
        用于"二次 LLM 选中文本标签但需要填写输入框"等场景。
        """
        import re
        anchor = semantic_dom[anchor_idx]
        anchor_xpath = anchor.get("xpath_candidate") or anchor.get("xpath") or ""

        # 提取 intent 中的字段名
        fill_field = None
        if action_type.lower() == "fill":
            for pattern in [
                r"在\s*[\"']?(.+?)[\"']?\s*输入框中(?:填写|输入)",
                r"在\s*[\"']?(.+?)[\"']?\s*输入框",
                r"在\s*[\"']?(.+?)[\"']?\s*(?:填写|输入)",
            ]:
                m = re.search(pattern, intent)
                if m:
                    lbl = (m.group(1) or "").strip().strip('"\'')
                    if "的" in lbl:
                        lbl = lbl.split("的")[-1].strip()
                    lbl = re.sub(r"(输入框|输入栏|文本框|字段)$", "", lbl).strip()
                    if lbl:
                        fill_field = lbl
                        break

        def _z_to_float(z: Any) -> Optional[float]:
            if z is None:
                return None
            try:
                v = float(str(z).strip())
                return v if v == v else None  # NaN
            except (TypeError, ValueError):
                return None

        anchor_z = _z_to_float(anchor.get("zIndex"))
        anchor_in_dialog = bool(anchor.get("in_dialog"))

        best_idx = None
        best_score = -1.0
        search_range = max(30, len(semantic_dom) // 4)

        start = max(0, anchor_idx - search_range)
        end = min(len(semantic_dom), anchor_idx + search_range + 1)

        for i in range(start, end):
            if i == anchor_idx:
                continue
            node = semantic_dom[i]
            if not self._node_matches_action_type(node, action_type):
                continue
            score = 0.0
            node_xpath = node.get("xpath_candidate") or node.get("xpath") or ""
            # xpath 段级别前缀匹配：按 '/' 分段，比较各段是否相同
            if anchor_xpath and node_xpath:
                a_segs = [s for s in anchor_xpath.split("/") if s]
                n_segs = [s for s in node_xpath.split("/") if s]
                common_len = 0
                for a, b in zip(a_segs, n_segs):
                    if a == b:
                        common_len += 1
                    else:
                        break
                score += common_len * 1.0

            # placeholder / aria-label 与字段名匹配
            placeholder = (node.get("placeholder") or "").lower()
            aria = node.get("aria") or {}
            aria_label = (aria.get("aria-label") or "").lower() if isinstance(aria, dict) else ""
            field_score = 0.0
            if fill_field:
                field_score = self._fill_field_match_score(fill_field, placeholder, aria_label)
                score += field_score

            # 弹窗内优先（与 intent「弹窗」一致时）
            if "弹窗" in intent or "对话框" in intent:
                if node.get("in_dialog"):
                    score += 4.0
                if anchor_in_dialog and node.get("in_dialog"):
                    score += 2.0
                nx = (node_xpath or "").lower()
                if "dialog" in nx or "overlay" in nx or "drawer" in nx:
                    score += 1.5

            # z-index 与锚点接近（同层叠上下文）
            nz = _z_to_float(node.get("zIndex"))
            if anchor_z is not None and nz is not None and abs(anchor_z - nz) < 50:
                score += 1.0

            # 距离惩罚
            distance = abs(i - anchor_idx)
            score -= distance * 0.05

            if score > best_score:
                best_score = score
                best_idx = i

        # 有明确字段名时，禁止仅靠「邻近 / 弹窗」选中：placeholder 或 aria 须与字段名有部分以上重合
        if fill_field and best_idx is not None:
            bn = semantic_dom[best_idx]
            ph = (bn.get("placeholder") or "").lower()
            aria = bn.get("aria") or {}
            al = (aria.get("aria-label") or "").lower() if isinstance(aria, dict) else ""
            fs = self._fill_field_match_score(fill_field, ph, al)
            if fs < 0.3:
                best_idx = None
                logger.debug(
                    "fill_field 安全检查：最佳候选 placeholder/aria 与字段名不匹配，丢弃 | fill_field=%s | fs=%.2f",
                    fill_field[:60], fs,
                )

        if best_idx is not None and best_score > 0:
            return best_idx
        return None

    def _fallback_resolve(
        self,
        semantic_dom: List[Dict[str, Any]],
        intent: str,
        action_type: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        兜底解析：当 LLM 解析失败时，使用简单的文本匹配 + 结构启发

        Args:
            semantic_dom: 语义 DOM 元素列表（已过滤，且优先包含 original_index）
            intent: 动作意图
            action_type: 动作类型

        Returns:
            包含 node_index, reason, confidence 的字典
        """
        # 检查是否是下拉框/下拉菜单场景
        dropdown_keywords = ["下拉框", "下拉菜单", "dropdown", "下拉", "菜单"]
        is_dropdown_scenario = any(kw in intent for kw in dropdown_keywords)

        # 区分「展开/点击下拉框触发器」和「点击下拉选项」
        # 前者需要找 input/combobox（触发器），后者找 li/menuitem（选项）
        expand_trigger_keywords = ["展开按钮", "展开下拉", "下拉框展开", "下拉菜单展开"]
        option_keywords = ["下拉选项", "选项"]
        is_dropdown_trigger_scenario = is_dropdown_scenario and any(kw in intent for kw in expand_trigger_keywords)
        is_dropdown_option_scenario = is_dropdown_scenario and any(kw in intent for kw in option_keywords) and not is_dropdown_trigger_scenario

        # 从 intent 提取字段名（如 "点击文档分类下拉框展开按钮" → "文档分类"）
        import re
        dropdown_field_label = None
        if is_dropdown_scenario:
            for pattern in [
                r"点击\s*[\"']?(.+?)[\"']?\s*下拉(?:框|菜单|栏)",
                r"展开\s*[\"']?(.+?)[\"']?\s*下拉(?:框|菜单|栏)",
            ]:
                m = re.search(pattern, intent)
                if m:
                    lbl = (m.group(1) or "").strip().strip('"\'')
                    if 1 <= len(lbl) <= 30:
                        dropdown_field_label = lbl
                        break

        # fill 场景：提取“XX输入框中填写”的字段名，优先匹配 placeholder/aria-label
        fill_field_label = None
        is_fill_action = (action_type or "").lower() == "fill"
        if is_fill_action:
            for pattern in [
                r"在\s*[\"']?(.+?)[\"']?\s*输入框中(?:填写|输入)",
                r"在\s*[\"']?(.+?)[\"']?\s*(?:填写|输入)",
                r"向\s*[\"']?(.+?)[\"']?\s*输入框",
            ]:
                m = re.search(pattern, intent)
                if m:
                    lbl = (m.group(1) or "").strip().strip('"\'')
                    # 常见写法：在XX页面的YY输入框中填写 -> 取最后一个“的”后的字段名 YY
                    if "的" in lbl:
                        lbl = lbl.split("的")[-1].strip()
                    # 再去掉可能残留的描述词尾
                    lbl = re.sub(r"(输入框|输入栏|文本框|字段)$", "", lbl).strip()
                    if 1 <= len(lbl) <= 40:
                        fill_field_label = lbl
                        break
        if is_fill_action:
            logger.debug("fallback fill 字段提取 | intent=%s | field_label=%s", intent, fill_field_label)

        # 简单的文本匹配逻辑
        intent_lower = intent.lower()
        # click 文本锚点（如：点击 add-flow 字样 / 点击“xxx” / 点击xxx名称）
        click_text_anchor = None
        if (action_type or "").lower() == "click":
            import re
            for pat in (
                r"点击\s*[\"'“”‘’「」]?\s*([^\"'“”‘’「」\s]{2,80}?)\s*[\"'“”‘’「」]?\s*(?:字样|文本|名称|按钮|链接)?(?:\s|$)",
            ):
                m = re.search(pat, intent)
                if m:
                    cand = (m.group(1) or "").strip().strip('"\'“”‘’「」')
                    # 去掉常见尾词，保留真正关键词
                    cand = re.sub(r"(字样|文本|名称|按钮|链接)$", "", cand).strip()
                    if 2 <= len(cand) <= 80:
                        click_text_anchor = cand
                        break

        # 如果已提取到 click 文本锚点，先做强匹配（优先 text，其次 name/aria/testId）
        if click_text_anchor:
            anchor_lower = click_text_anchor.lower()
            for idx, element in enumerate(semantic_dom):
                text = (element.get("text") or "").strip().lower()
                name = (element.get("name") or "").strip().lower()
                test_id = (element.get("testId") or "").strip().lower()
                aria = element.get("aria") or {}
                aria_label = (aria.get("aria-label") or "").strip().lower() if isinstance(aria, dict) else ""
                if (
                    text == anchor_lower
                    or anchor_lower in text
                    or name == anchor_lower
                    or anchor_lower in name
                    or test_id == anchor_lower
                    or anchor_lower in test_id
                    or aria_label == anchor_lower
                    or anchor_lower in aria_label
                ):
                    return {
                        "node_index": semantic_dom[idx].get("original_index", idx),
                        "reason": f"兜底文本锚点命中（{click_text_anchor}）",
                        "confidence": 0.8,
                    }

        # 尝试提取意图中引号包裹的按钮文本作为关键词
        button_text_keywords = []
        quoted_match = re.findall(r"[「'\"']([^'\"」「」]+)['\"'」]", intent)
        for qm in quoted_match:
            if 2 <= len(qm) <= 200:
                button_text_keywords.append(qm)

        # 如果没有明确的按钮文本，使用通用关键词提取
        if not button_text_keywords:
            intent_keywords = [kw for kw in re.split(r"[\s,，。、]+", intent_lower) if len(kw) > 1]
        else:
            intent_keywords = button_text_keywords

        best_match_idx = None
        best_match_score = 0.0

        for idx, element in enumerate(semantic_dom):
            score = 0.0
            tag = (element.get("tag") or "").lower()
            text = (element.get("text") or "").strip()
            text_lower = text.lower()
            role = (element.get("role") or "").lower()
            test_id = (element.get("testId") or "").lower()
            placeholder = (element.get("placeholder") or "").lower()
            class_name = (element.get("class") or "").lower()
            aria = element.get("aria") or {}
            aria_label = (aria.get("aria-label") or "").lower() if isinstance(aria, dict) else ""

            # 如果是下拉框场景，优先选择 li/menuitem 元素
            if is_dropdown_scenario:
                if tag == "li" or role == "menuitem":
                    score += 1.0  # 大幅提升下拉菜单项的分数
                elif tag == "button" and not is_dropdown_scenario:
                    score -= 0.5  # 降低普通按钮的分数（除非不是下拉框场景）

            # fill 场景优先输入控件，并使用 placeholder 进行字段名匹配
            if is_fill_action:
                if tag in ("input", "textarea") or role == "textbox":
                    score += 1.2
                if fill_field_label:
                    fill_lbl_lower = fill_field_label.lower()
                    if fill_lbl_lower in placeholder:
                        score += 3.0
                    if fill_lbl_lower in aria_label:
                        score += 1.5
                    if fill_lbl_lower in text_lower:
                        score += 0.4

            # 计算文本匹配分数
            for keyword in intent_keywords:
                keyword_lower = keyword.lower()
                # 精确匹配文本（完全匹配）
                if text_lower == keyword_lower:
                    score += 2.0  # 完全匹配权重最高
                # 文本包含关键词
                elif keyword_lower in text_lower:
                    score += 0.5
                # 其他属性匹配
                if keyword_lower in test_id:
                    score += 0.3
                if keyword_lower in placeholder:
                    score += 0.4
                if keyword_lower in aria_label:
                    score += 0.2
                if keyword_lower in class_name:
                    score += 0.4

            # 英文 class 语义兜底：中文 intent 无法直接命中文案时，尝试 class 关键词
            # 典型：create-button / btn-create / add-btn
            is_create_intent = any(kw in intent for kw in ["创建", "新建", "新增"])
            if is_create_intent:
                if "create" in class_name or "new" in class_name or "add" in class_name:
                    score += 1.2
                if "button" in class_name or "btn" in class_name:
                    score += 0.6
                # click 场景优先可点击语义标签
                if action_type and action_type.lower() == "click" and tag in ("button", "a"):
                    score += 0.4

            if score > best_match_score:
                best_match_score = score
                best_match_idx = idx

        # 如果找到匹配，返回该元素的索引
        if best_match_idx is not None and best_match_score > 0:
            return {
                "node_index": semantic_dom[best_match_idx].get("original_index", best_match_idx),
                "reason": f"兜底文本匹配（score={best_match_score:.2f}）",
                "confidence": min(best_match_score / 2.0, 1.0)  # 归一化到 0-1
            }

        # 如果都找不到，返回 None（不再返回第一个元素，避免误操作）
        return {"node_index": None, "reason": "兜底：未找到匹配元素", "confidence": 0.0}


__all__ = ["ElementDecisionResolver", "RUNTIME_SYSTEM_PROMPT"]
