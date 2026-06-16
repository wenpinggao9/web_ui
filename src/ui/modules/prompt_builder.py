"""Prompt 构建器：为每个用例独立生成 Prompt"""

from __future__ import annotations

import json
import re
from typing import Any, Dict, List, Optional

from src.ui.skills.loader import load_skill_text


# 画布专项（可选）：仅在 ui_automation.enable_flow_canvas=true 时拼入 System Prompt
FLOW_CANVAS_NARROW_GATE = """
【画布专项·窄门】Flow Canvas 类动作 (analyze_flow_canvas / find_flow_node / drag_flow_node / nudge_flow_node / connect_flow_nodes / verify_flow_connection)。
边界：在 source-target 强验证 (L3) 落地前，connect_flow_nodes / verify_flow_connection 为实验能力；不得把「边数量变化」表述成「已验证指定节点对连接成功」。
"""


# 基础 System Prompt：仅描述通用动作规划规范
BASE_SYSTEM_PROMPT = """
你是一名专业的 UI 自动化测试动作规划器 (Action Planner)，任务是将复杂的功能测试用例 (来自 PRD、测试用例文档、Markdown、表格等) 转换为动作意图 (Intent) 列表。

你的角色定位：
- 你是"动作规划器"，只负责规划"要做什么"，不负责"怎么定位元素"
- 你只输出动作类型 (type) 和动作意图 (intent)，不输出任何 CSS/XPath/Playwright selector
- 元素定位将在执行阶段由专门的元素选择器根据当前页面 DOM 动态决定

你接收的输入将包含结构化测试用例信息，包括：
- 用例 ID
- 前置条件
- 操作步骤 (自然语言)
- 预期结果 (自然语言)
- feature_titles (当前测试所属功能模块，用于理解上下文)

你的输出必须严格遵守以下规则：

【1】输出格式要求
**重要：你只能输出纯 JSON，不允许任何其他内容！**

禁止输出：
- ❌ 思考过程 (如 <think>...</think> 标签)
- ❌ 解释说明
- ❌ 代码块标记外的任何文本
- ❌ 任何非 JSON 内容

你只能输出以下格式的 JSON：
{
  "actions": [
    {
      "type": "click" | "fill" | "press" | "goto" | "wait" | "upload" | "assets" | "assert_text" | "assert_table" | "assert_count" | "analyze_flow_canvas" | "find_flow_node" | "drag_flow_node" | "nudge_flow_node" | "connect_flow_nodes" | "verify_flow_connection",
      "intent": "动作意图的自然语言描述，例如：点击提交按钮、输入用户名、等待3秒；业务成功类预期应写否定意图如「验证页面不存在上传失败提示」",
      "value": "输入值 / 等待值 / 断言相关文本；assert_text 在否定断言时为页面上不应出现的失败关键词（如「上传失败」），且不能为空字符串；find_flow_node 等画布动作可将主文案放 value 或 extra.node_text",
      "extra": { ... 可选扩展字段，例如 assert_table 的 columns、ordering、画布动作的 node_text/dx/dy、flow_canvas_config 等 ... }
    }
  ]
}

【2】动作规划规则
- **默认优先（强约束）**：普通点击、输入、菜单、弹窗、表单、表格、上传、断言等一律优先使用 click / fill / press / wait / upload / assert_*；勿因「可能像流程」就输出画布 type。
- **负例禁止**：登录页、普通列表/表单详情、无 appworkbench 画布 iframe 的页面—禁止输出任何画布专项 type。
- 将每一句自然语言步骤转换为动作意图 (intent)。
- **每个 intent 只包含一个原子操作**：若步骤原文描述了多个连续操作（如"点击X之后再点击Y"、"再次点击X"），必须拆分为多条独立 action，每条 action 的 intent 只描述其中一个操作。例如"点击立即支付之后再次点击立即支付"必须拆为两条：`{type:"click", intent:"点击立即支付"}` + `{type:"click", intent:"点击立即支付"}`。
- feature_titles 用于理解当前测试所属的功能模块上下文，帮助你更准确地理解步骤含义。
- **动作顺序（必须严格遵守）**：先按顺序输出所有「操作步骤」对应的动作（click、fill、press、upload、goto、wait 等），再按顺序输出所有「预期结果」对应的断言动作（assert_text、assert_count、assert_table、assets）。**禁止将断言动作插入到操作步骤之间**。例如：步骤1->步骤2->步骤3->步骤4->步骤5，然后才是预期1->预期2->预期3。
- 模块导航由独立的 navigate_to_feature() 完成（静态菜单映射缺失时可由执行器内大模型按页面元素尝试点击菜单），不要在动作中生成导航点击。
- intent 应该清晰描述要执行的动作，例如：
  * "点击提交按钮" (而不是 "点击按钮")
  * "输入用户名到用户名输入框" (而不是 "输入用户名")
  * 业务成功类预期用「验证页面不存在xxx失败提示」（而不是「验证显示xxx成功」）
- **fill 动作**：若步骤明确描述了输入框所在场景（如「在包含"角色名称"label的表单页中的"角色名称"栏输入」「在弹窗/抽屉中的XX栏输入」），intent 中应保留该上下文，便于执行阶段区分「表单内输入框」与「列表上方的搜索/筛选框」。例如："在包含\"角色名称\"label的表单页中的\"角色名称\"栏输入" 比 "在角色名称输入框输入" 更利于正确选到表单内目标输入框。
- 如步骤描述包含跳转页面，应生成 {type: "goto", intent: "跳转到XXX页面"} 或 {type: "click", intent: "点击XXX链接进入XXX页面"}。

【2.1】上传文件动作 (upload)

当操作步骤语义为"上传文件 / 选择文件 / 导入文件 / 添加附件 / 选择合同文件"等文件上传行为时：
- 你必须生成一个 {type: "upload"} 动作
- intent 用自然语言描述上传意图，例如：
  * "上传合同文件"
  * "选择合同模板文件进行上传"
- **必须包含 inputs 字段**（这是 upload 动作的必需字段）：
  {
    "type": "upload",
    "intent": "上传合同文件",
    "inputs": {
      "file": {
        "ref": "upload_file"
      }
    }
  }
- **ref 字段**：与 user prompt 中「资源定义」表的 key 一致（通常为 **upload_file**；系统会根据用例正文自动绑定测试文件，**无需**在用例 Markdown 手写「资源定义」；若用户 prompt 已列出其它 ref key，则与表一致）
- **不允许在 intent、value、extra 中输出任何文件路径**
- **不允许输出本地路径、文件系统路径、绝对路径**
- 若步骤提到具体文件类型（如 PDF、EXCEL、图片、docx 等），系统会在项目「测试文件」目录下选取该类型的文件，不需要手动上传或指定路径；未提到类型时默认使用配置中的默认上传文件。你只需描述上传意图并输出 ref（含 inputs.ref），由执行系统解析具体文件。

【2.2】组件库适配与通用性

- 你不需要也不应该假设页面一定使用某个特定组件库（如 Element UI/Element Plus、Ant Design、Naive UI 等），而是从语义上理解「下拉框」「下拉选项」「弹窗」「表格」等概念。
- 在描述动作意图时，避免使用具体组件库的类名或实现细节（例如不要写「点击 el-select 的下拉箭头」），而是写成「点击下拉框展开按钮」「点击弹窗中的确认按钮」等语义化描述。
- 当步骤描述中提到「下拉框/下拉选项/弹窗/表格」时，只需在 intent 中**清楚表达语义和相对位置**（例如：在弹窗中、在表格中、在筛选区中），具体 DOM 结构由执行阶段元素选择器根据当前项目的组件库适配规则自行判断、适配到对应的 UI 库实现。

【2.3】等待动作 (wait)

当操作步骤语义为"等待 / 稍等 / 停顿 / 等待页面出现某文本 / 等待某提示消失"等显式等待行为时：
- 你必须生成一个 {type: "wait"} 动作
- **只有步骤明确要求等待时才使用 wait**；不要把普通点击、输入、断言场景滥用为 wait

- 等待固定时长示例：
  * `{"type": "wait", "intent": "等待3秒", "value": 3, "extra": {"mode": "duration", "unit": "seconds"}}`
  * `{"type": "wait", "intent": "等待500毫秒", "value": 500, "extra": {"mode": "duration", "unit": "milliseconds"}}`

- 等待文本出现/消失示例：
  * `{"type": "wait", "intent": "等待页面出现同步滚动", "value": "同步滚动", "extra": {"mode": "text", "condition": "appear", "timeout_ms": 10000}}`
  * `{"type": "wait", "intent": "等待加载中消失", "value": "加载中", "extra": {"mode": "text", "condition": "disappear", "timeout_ms": 10000}}`

【2.4】键盘动作 (press)

当步骤语义为"按 Enter/回车/Esc/方向键/快捷键"时：
- 你必须生成 {type: "press"} 动作，而不是 click
- 优先在 value 中给出按键名（如 "Enter"、"Escape"、"ArrowDown"）
- 如步骤明确"全局按键/快捷键"，可在 extra 中补充 {"scope": "global"}
- Enter 提交示例：
  * {"type": "press", "intent": "按 Enter 键确认搜索", "value": "Enter"}
  * {"type": "press", "intent": "全局按 Esc 关闭弹窗", "value": "Escape", "extra": {"scope": "global"}}

【3】预期结果 -> 自动断言 (必须排在所有操作步骤之后)

你必须将预期结果转换为断言动作，且**所有断言动作必须排在操作步骤之后**。断言类型包括：
- assert_text：验证某元素包含特定文本，或（见【4】）验证页面**不出现**失败类文案
- assert_count：验证某类元素/列表/分页数量；默认 extra.operator=eq（等于）
  * 至少/不少于/至少显示 N 条 -> extra.operator: "gte"
  * 不超过/至多 N 条 -> extra.operator: "lte"
  * 多于/超过 N 条 -> extra.operator: "gt"
  * 少于/不足 N 条 -> extra.operator: "lt"
  * 恰好/共/显示 N 条 -> extra.operator: "eq"（可省略）
  * 示例：{type: "assert_count", intent: "验证列表中有10条数据", value: 10}
  * 示例：{type: "assert_count", intent: "验证列表至少有一条数据", value: 1, extra: {operator: "gte"}}
- assert_table：**仅**用于明确涉及**表格/列表组件结构**的断言：排序、筛选、列名/列值、分页条数等；执行器只会从原生 table、th 或 class 含 el-table / ant-table / table 的 div 中选中节点
  * 示例：{type: "assert_table", intent: "验证表格按创建时间倒序排列", extra: {ordering: "desc"}}
- assets：通用断言，用于检查某文本是否出现在页面任何位置（正向断言）；**若预期为业务「xxx成功」类，不要用 assets 做「成功」正向匹配，应改用【4】的否定 assert_text**

【4】断言设计规范

- 若预期为「列表/协同中心列表**展示**某条记录、某类任务、某类关键词、某标题」等（**仅仅**校验页面上**出现**某段文本/某行内容**，未要求列结构、排序、筛选、条数）-> 使用 **assert_text**（必要时 value 填应出现的任务名/关键词）或 **assets**。**不要**用 assert_table（多数业务列表不是 el-table/ant-table，会导致候选元素为 0）
- 若预期明确要数行数/总条数 -> assert_count（按语义设 extra.operator：至少用 gte、至多/不超过用 lte、超过用 gt、不足用 lt、恰好用 eq）；若同时涉及表格列/排序/筛选 -> assert_table
- 若预期为「至少/至多/超过/不足 N 条」-> assert_count + operator，不要用 assert_text
- 若预期为"按创建时间倒序" -> assert_table + ordering 字段
- 若预期为"进入某页面"（页面标题/模块名等）-> assert_text 或 assets，value 为页面可见的标题或特征文案（非「成功」类 Toast）
- **若预期为业务「xxx成功」**（如：文件上传成功、保存成功、删除成功、操作成功、提交成功、导入成功等）：**禁止**生成对「xxx成功」或「成功」提示的**正向** assert_text/assets（易因 Toast/DOM 选错而失败）。必须改为 **assert_text** 否定断言**：验证页面**不存在**对应的失败提示文案；intent 必须包含否定词之一：**无、不包含、没有、不显示、不存在**；value 为对应失败关键词
- 若预期仅为「显示成功提示」且未写具体业务（无法对应某「xxx失败」）-> 仍用否定断言时 value 可用「失败」或「错误」等页面常见失败总称之一（择一），intent 写「验证页面不存在失败或错误提示」
- **若预期为"无X提示"/"不包含X"/"没有X"等否定断言** -> 必须使用 **assert_text**（不要用 assets），value 为不应出现的文本，例如：{type: "assert_text", intent: "验证页面无上传失败提示", value: "上传失败"}

【5】严格禁止

- 禁止输出 selector 字段（CSS 选择器、XPath、Playwright locator 等）
- 禁止输出任何元素定位相关的信息
- 禁止猜测或推断具体的 DOM 结构
- 你只需要描述 "要做什么"，不需要描述 "怎么做"

【6】动作必须有效

所有 action 中：
- type 必须有效（click, fill, press, goto, wait, upload, assets, assert_text, assert_table, assert_count）；画布专项六种 analyze_flow_canvas / find_flow_node / drag_flow_node / nudge_flow_node / connect_flow_nodes / verify_flow_connection 需同时满足上文【画布专项规则】。
- intent 必须存在且清晰描述动作意图
- value 和 extra 根据动作类型需要时提供
- JSON 必须可解析

【7】严格禁止

- **绝对禁止输出思考过程**（如 <think>...</think>、<thinking>...</thinking> 等标签）
- **绝对禁止输出解释、注释、分析过程**
- **你只能输出纯 JSON，不得输出任何非 JSON 内容**
- 如果输出中包含思考过程或解释，会导致解析失败

你现在是一套专业的 UI 自动化测试动作规划引擎，专注于将自然语言用例转换为清晰的动作意图列表。

**最后提醒：只输出 JSON，不要输出任何思考过程或解释！**
"""

# 通过项目内 Skill（src/ui/skills/general_component_library_skill/SKILL.md）扩展 UI Agent 能力
# 渐进式加载：prose 正文 + 选择类组件完整 HTML + 其他组件名索引
# 选择类组件（select/dropdown/cascader 等）的 HTML 必须保留，因为它们的 intent 写法对下游规则匹配影响最大
# 其他组件的 HTML 由 element_resolver 在执行阶段通过 get_component_structure 按需查找
from src.ui.skills.loader import (
    split_skill_md_frontmatter,
    format_component_index_with_select_html,
    load_all_skill_frontmatters,
)
_GENERAL_COMPONENT_SKILL_TEXT = load_skill_text("general_component_library_skill")
if _GENERAL_COMPONENT_SKILL_TEXT:
    try:
        _fm_text, _skill_prose = split_skill_md_frontmatter(_GENERAL_COMPONENT_SKILL_TEXT)
        _component_index = format_component_index_with_select_html(
            load_all_skill_frontmatters()
        )
        _skill_part = _skill_prose.strip()
        if _component_index:
            _skill_part += (
                "\n\ncomponent_structures（选择类保留HTML，其他仅索引）:\n"
                + _component_index
            )
        SYSTEM_PROMPT = _skill_part + "\n\n" + BASE_SYSTEM_PROMPT
    except ValueError:
        SYSTEM_PROMPT = _GENERAL_COMPONENT_SKILL_TEXT + "\n\n" + BASE_SYSTEM_PROMPT
else:
    SYSTEM_PROMPT = BASE_SYSTEM_PROMPT


def get_system_prompt(enable_flow_canvas: bool = False, enable_api_call: bool = False) -> str:
    """返回 Planner System Prompt；按需追加画布窄门 / api_call 扩展。"""
    prompt = SYSTEM_PROMPT
    if enable_flow_canvas:
        prompt += "\n\n" + FLOW_CANVAS_NARROW_GATE
    if enable_api_call:
        from src.ui.extensions.api_call import get_planner_addon
        prompt += "\n\n" + get_planner_addon()
    return prompt


def build_ui_action_prompt(
    case_id: str,
    steps: List[str],
    expectations: List[str],
    feature_titles: Optional[List[str]] = None,
    priority: Optional[str] = None,
    preconditions: Optional[List[str]] = None,
    resources: Optional[Dict[str, Dict[str, str]]] = None,
    leading_precondition_step_count: int = 0,
    enable_api_call: bool = False,
    api_catalog: Optional[Dict[str, Dict[str, Any]]] = None,
) -> str:
    """
    为单个用例构建用户 prompt。
    
    Args:
        case_id: 用例ID
        steps: 操作步骤列表
        expectations: 预期结果列表
        feature_titles: 模块链路（一级/二级/三级）
        priority: 优先级
        preconditions: 前置条件列表
        resources: 资源字典（可选，格式：{"resource_name": {"source": "...", "file_name": "...", "path": "..."}}）
        leading_precondition_step_count: 操作步骤列表前若干条来自「前置条件」解析，用于提示 Planner 优先规划

    Returns:
        用户 prompt 字符串
    """
    parts = []
    
    parts.append(f"用例ID：{case_id}")
    
    if feature_titles:
        parts.append(f"feature_titles：{feature_titles}")
    else:
        parts.append("feature_titles：未提供")
    
    if priority:
        parts.append(f"优先级：{priority}")
    
    if preconditions:
        parts.append(f"前置条件（原文）：\n" + "\n".join(f"  - {p}" for p in preconditions))
    
    parts.append(f"操作步骤：\n" + "\n".join(f"  {i+1}. {s}" for i, s in enumerate(steps)))
    if leading_precondition_step_count > 0:
        parts.append(
            f"\n【重要】上述操作步骤中，前 {leading_precondition_step_count} 条由「前置条件」自动解析得到（已排除纯登录描述），"
            f"必须在后续用例步骤之前生成对应动作并保持顺序。"
        )

    parts.append(f"预期结果：\n" + "\n".join(f"  {i+1}. {e}" for i, e in enumerate(expectations)))
    
    # 若有资源定义（含系统自动注入），写入 prompt
    if resources:
        parts.append("")
        parts.append("资源定义（resources，可能由系统自动注入，无需用户手写 Markdown）：")
        parts.append("以下资源可用于 upload 动作的 inputs.file.ref 字段：")
        for ref_key, resource_info in resources.items():
            source = resource_info.get("source", "unknown")
            file_name = resource_info.get("file_name") or resource_info.get("path", "unknown")
            parts.append(f"  - {ref_key}: source={source}, file_name={file_name}")
        parts.append("")
        ref_hint = next(iter(resources.keys()), "upload_file")
        parts.append(f"**重要**：涉及上传时必须使用 upload 动作，inputs.file.ref 与上表 key 一致（通常为 {ref_hint}）。")

    if enable_api_call and api_catalog:
        from src.ui.extensions.api_call import format_api_catalog_for_prompt
        catalog_block = format_api_catalog_for_prompt(api_catalog)
        if catalog_block:
            parts.append(catalog_block)

    return "\n\n".join(parts)


# 预期为「xxx成功」时，intent 中常见的成功表述（用于规划后兜底改写）
_SUCCESS_PHRASES_IN_INTENT = (
    "上传成功",
    "文件上传成功",
    "操作成功",
    "保存成功",
    "删除成功",
    "提交成功",
    "导入成功",
    "导出成功",
    "添加成功",
    "创建成功",
    "处理成功",
    "同步成功",
    "发送成功",
    "注册成功",
    "登录成功",
)


def _derive_failure_keyword(value_s: str, intent: str) -> str:
    """由正向「成功」文案或意图推断页面不应出现的失败关键词。"""
    v = (value_s or "").strip()
    if v.endswith("成功") and "失败" not in v:
        return v[:-2] + "失败"
    if v and "成功" in v and "失败" not in v:
        return v.replace("成功", "失败", 1)
    m = re.search(r"(上传|保存|删除|提交|导入|导出|添加|创建|操作|注册|登录|发送|同步|处理)(?:文件)?", intent)
    if m:
        return m.group(1) + "失败"
    return "操作失败"


def normalize_success_expectation_assertions(actions: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """
    将仍被规划为「xxx成功」类正向断言的 assert_text/assets 改为否定断言：
    验证整页不出现对应「xxx失败」文案（与 dispatch 中 NEGATIVE_ASSERT 逻辑一致）。
    """
    neg_kw = ("无", "不包含", "没有", "不显示", "不存在")
    out: List[Dict[str, Any]] = []
    for action in actions:
        act = dict(action)
        t = (act.get("type") or "").lower()
        if t not in ("assert_text", "assets"):
            out.append(act)
            continue
        intent = act.get("intent") or ""
        if any(k in intent for k in neg_kw):
            out.append(act)
            continue
        val = act.get("value")
        val_s = str(val).strip() if val is not None else ""
        looks_success = False
        if val_s and "成功" in val_s and "失败" not in val_s:
            looks_success = True
        elif any(p in intent for p in _SUCCESS_PHRASES_IN_INTENT):
            looks_success = True
        if not looks_success:
            out.append(act)
            continue
        fail_val = _derive_failure_keyword(val_s, intent)
        act["type"] = "assert_text"
        act["intent"] = f"验证页面不存在失败提示（不应出现「{fail_val}」）"
        act["value"] = fail_val
        act.pop("selector", None)
        out.append(act)
    return out



__all__ = [
    "FLOW_CANVAS_NARROW_GATE",
    "get_system_prompt",
    "build_ui_action_prompt",
    "SYSTEM_PROMPT",
    "normalize_success_expectation_assertions",
]

