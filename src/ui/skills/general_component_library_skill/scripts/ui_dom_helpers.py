"""技能脚本共享库：语义 DOM 解析与 selector 生成（2A/2B，见 SKILL.md）。"""
from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple


# 语义 DOM 单节点类型别名
SemanticNode = Dict[str, Any]


def _normalize_text(text: Optional[str]) -> str:
    """将节点 text 规范为可比较的 stripped 字符串。"""
    if text is None:
        return ""
    return str(text).strip()


# =============================================================================
# 1. 文本匹配与节点消歧
# =============================================================================

def find_nodes_by_text(
    semantic_dom: List[SemanticNode],
    text: str,
    case_sensitive: bool = False,
    exact: bool = False,
) -> List[int]:
    """
    在 semantic_dom 中按文本匹配节点，返回索引列表。

    - exact=True: 文本需完全相等
    - exact=False: 文本包含即可
    """
    target = text if case_sensitive else text.lower()
    result: List[int] = []

    for idx, node in enumerate(semantic_dom):
        node_text = _normalize_text(node.get("text"))
        haystack = node_text if case_sensitive else node_text.lower()
        if not haystack:
            continue
        if exact and haystack == target:
            result.append(idx)
        elif not exact and target in haystack:
            result.append(idx)
    return result


def refine_unique_node_from_text(
    semantic_dom: List[SemanticNode],
    text: str,
    preferred_roles: Optional[List[str]] = None,
    preferred_tags: Optional[List[str]] = None,
) -> Optional[int]:
    """
    根据 text 找到**最合适的唯一节点索引**：
    1. 先用包含匹配粗筛候选
    2. 再按 tag/role/class/zIndex/in_dialog 加权选出得分最高的一个
    """
    candidates = find_nodes_by_text(semantic_dom, text, case_sensitive=False, exact=False)
    if not candidates:
        return None
    if len(candidates) == 1:
        return candidates[0]

    preferred_roles = [r.lower() for r in (preferred_roles or [])]
    preferred_tags = [t.lower() for t in (preferred_tags or [])]

    best_idx: Optional[int] = None
    best_score = -1.0

    for idx in candidates:
        node = semantic_dom[idx]
        score = 0.0

        tag = (node.get("tag") or "").lower()
        role = (node.get("role") or "").lower()
        class_name = (node.get("class") or "") or ""
        in_dialog = bool(node.get("in_dialog"))
        z_index = node.get("zIndex") or 0

        # tag/role 偏好
        if preferred_tags and tag in preferred_tags:
            score += 3.0
        if preferred_roles and role in preferred_roles:
            score += 3.0

        # clickable 倾向：button/a/可点击文本
        if tag in ("button", "a", "input"):
            score += 2.0
        if "button" in role:
            score += 1.5

        # 弹窗内元素通常更“前景”
        if in_dialog:
            score += 1.0

        # 更高 zIndex 略微加分
        try:
            score += min(float(z_index), 9999.0) / 10000.0
        except Exception:
            pass

        # class 中出现常见关键词略微加分
        lc = class_name.lower()
        for kw in ("btn", "button", "link", "item", "cell", "row"):
            if kw in lc:
                score += 0.2

        if score > best_score:
            best_score = score
            best_idx = idx

    return best_idx


# =============================================================================
# 2. DOM 树遍历（依赖 parent_index 字段）
# =============================================================================

def climb_ancestors(
    semantic_dom: List[SemanticNode],
    node_index: int,
    max_depth: int = 2,
) -> List[int]:
    """
    从指定节点向上查找父级，最多 max_depth 层。

    依赖 semantic_dom 中每个节点可选的 `parent_index` 字段：
      - 若不存在 parent_index，则无法继续向上。
    返回包含祖先索引的列表（从近到远）。
    """
    ancestors: List[int] = []
    current = node_index
    depth = 0

    while depth < max_depth:
        node = semantic_dom[current]
        parent_index = node.get("parent_index")
        if parent_index is None or not isinstance(parent_index, int):
            break
        if parent_index < 0 or parent_index >= len(semantic_dom):
            break
        ancestors.append(parent_index)
        current = parent_index
        depth += 1

    return ancestors


# =============================================================================
# 3. 点击 / 输入目标纠偏（在初匹配 node_index 基础上二次打分）
# =============================================================================

def choose_best_click_target(
    semantic_dom: List[SemanticNode],
    base_node_index: int,
    intent: str = "",
) -> int:
    """
    给定一个“语义上对的 node_index”，在它自己 + 父两级中，选出“最适合作为 click 目标”的节点。

    【触发场景】LLM 格式二 choose_best_click_target；click 步骤且初匹配为 span/label 等非按钮节点。

    规则示例（简化版）：
      - 如果自己是 span/div，而且某个祖先是 button/a/input[type=button/submit]，优先点祖先。
      - 如果祖先有 role=button 或明显 clickable class，则提升优先级。
      - Element Plus el-select：禁止停在 .el-select__input-calculator，优先含 el-select__wrapper 的祖先。
      - 若没有更好的候选，则仍返回原始 base_node_index。
    """
    intent_lower = (intent or "").lower()
    depth = 4 if any(k in intent_lower for k in ("下拉", "dropdown", "select")) else 2
    candidates: List[int] = [base_node_index] + climb_ancestors(semantic_dom, base_node_index, max_depth=depth)

    best_idx = base_node_index
    best_score = -1.0

    for idx in candidates:
        node = semantic_dom[idx]
        tag = (node.get("tag") or "").lower()
        role = (node.get("role") or "").lower()
        class_name = (node.get("class") or "") or ""
        clickable_score = 0.0
        lc = class_name.lower()

        # 原始节点稍微加一点基础分，避免退化
        if idx == base_node_index:
            clickable_score += 0.5

        # Element Plus：测宽用隐藏 span，不可作为点击目标
        if "el-select__input-calculator" in lc:
            clickable_score -= 12.0
        if "el-select__wrapper" in lc:
            clickable_score += 6.0
        if "el-select" in lc and "el-select__dropdown" not in lc and "el-select-dropdown" not in lc:
            clickable_score += 1.5
        if tag == "input" and role == "combobox" and "el-select__input" in lc:
            clickable_score += 5.0

        # button/a/input[button-like] 明确是可点击目标
        if tag == "button":
            clickable_score += 5.0
        if tag == "a":
            clickable_score += 3.0
        if tag == "input" and (node.get("type") in ("button", "submit", "reset")):
            clickable_score += 4.0

        # role=button 明确加分
        if "button" in role:
            clickable_score += 4.0

        # class 中常见的 clickable 语义
        for kw in ("btn", "button", "clickable", "link", "action"):
            if kw in lc:
                clickable_score += 1.0

        # 若 intent 中含「按钮」「查看」「详情」等，且节点文本短且不为空，也适当加分
        text = _normalize_text(node.get("text"))
        if text and len(text) <= 10:
            for kw in ("按钮", "button", "查看", "详情", "确认", "取消", "保存"):
                if kw in intent_lower:
                    clickable_score += 0.5
                    break

        if clickable_score > best_score:
            best_score = clickable_score
            best_idx = idx

    return best_idx


def choose_best_input_target(
    semantic_dom: List[SemanticNode],
    base_node_index: int,
    intent: str = "",
    expected_text: str = "",
) -> int:
    """
    给定一个“语义相关的 node_index”，以「它自己 + 父两级」作为锚点，
    在这些锚点之下向下最多两层的所有后代节点中，选出最适合作为输入目标的节点。

    【触发场景】fill 步骤 + 弹窗表单与列表搜索框 placeholder 相同；LLM 格式二 choose_best_input_target。

    目标：优先选择真正的输入控件：
      - input/textarea
      - role=textbox
      - 带有 placeholder/name 等输入语义的节点
    若找不到更好的候选，则返回原始 base_node_index。
    """
    # 1. 构建 parent -> children 映射
    children_map: Dict[int, List[int]] = {}
    for idx, node in enumerate(semantic_dom):
        parent_index = node.get("parent_index")
        if isinstance(parent_index, int) and 0 <= parent_index < len(semantic_dom):
            children_map.setdefault(parent_index, []).append(idx)

    intent_lower = (intent or "").lower()
    expected_lower = (expected_text or "").lower()

    # 若语义 DOM 不包含 parent_index（children_map 为空），无法在“子树”里纠偏：
    # 此时改用全局候选挑选，优先用 intent 语义判别「表单/弹窗」vs「搜索/筛选」。
    if not children_map:
        base = semantic_dom[base_node_index] if 0 <= base_node_index < len(semantic_dom) else {}
        base_placeholder = _normalize_text(base.get("placeholder")).lower()
        base_name = _normalize_text(base.get("name")).lower()

        dialog_kw = ("弹窗", "对话框", "抽屉", "表单", "新建", "编辑", "创建", "新增", "修改")
        search_kw = ("搜索", "筛选", "过滤", "查询", "列表", "条件")
        prefer_dialog = any(k in intent_lower for k in dialog_kw)
        prefer_search = any(k in intent_lower for k in search_kw) and not prefer_dialog

        candidates: List[int] = []
        for idx, node in enumerate(semantic_dom):
            tag = (node.get("tag") or "").lower()
            if tag not in ("input", "textarea"):
                continue
            # 排除不可编辑输入
            if tag == "input":
                if bool(node.get("readOnly")):
                    continue
                t = (node.get("type") or "text").lower()
                if t in ("checkbox", "radio"):
                    continue
            ph = _normalize_text(node.get("placeholder")).lower()
            nm = _normalize_text(node.get("name")).lower()
            # 候选匹配：同 placeholder/name，或与 intent/expected 有交集
            if base_placeholder and ph == base_placeholder:
                candidates.append(idx)
            elif base_name and nm == base_name:
                candidates.append(idx)
            elif ph and any(tok for tok in intent_lower.split() if tok and tok in ph):
                candidates.append(idx)
            elif nm and any(tok for tok in intent_lower.split() if tok and tok in nm):
                candidates.append(idx)

        if not candidates:
            return base_node_index

        def _z(v: Any) -> float:
            try:
                return float(v)
            except Exception:
                return 0.0

        best_idx = base_node_index
        best_score = -1e9
        for idx in candidates:
            node = semantic_dom[idx]
            ph = _normalize_text(node.get("placeholder")).lower()
            nm = _normalize_text(node.get("name")).lower()
            in_dialog = bool(node.get("in_dialog"))
            z = _z(node.get("zIndex"))

            score = 0.0
            if idx == base_node_index:
                score += 0.5

            # 匹配强度
            if base_placeholder and ph == base_placeholder:
                score += 2.0
            if base_name and nm == base_name:
                score += 1.0

            # 场景倾向：dialog vs search
            if prefer_dialog:
                score += 1.0 if (in_dialog or z >= 1000) else -0.5
            elif prefer_search:
                score += 1.0 if (not in_dialog and z < 1000) else -0.5
            else:
                # intent 未明确时：避免误点弹窗/抽屉（通常 zIndex 更高）
                score += 0.3 if (not in_dialog and z < 1000) else -0.3

            # zIndex 作为弱信号（仅在 dialog/search 倾向下辅助）
            score += min(max(z, 0.0), 9999.0) / 20000.0

            # expected_text / intent 与 placeholder/name 的弱匹配
            for key in (intent_lower, expected_lower):
                if key:
                    if ph and any(tok for tok in key.split() if tok and tok in ph):
                        score += 0.2
                    if nm and any(tok for tok in key.split() if tok and tok in nm):
                        score += 0.1

            if score > best_score:
                best_score = score
                best_idx = idx

        return best_idx

    # 2. 选择「自己 + 父两级」作为锚点
    anchor_nodes: List[int] = [base_node_index] + climb_ancestors(semantic_dom, base_node_index, max_depth=2)

    # 3. 从每个锚点向下遍历最多两层，收集候选节点
    candidates: List[int] = []
    visited: set[int] = set()

    for anchor in anchor_nodes:
        if anchor < 0 or anchor >= len(semantic_dom):
            continue
        queue: List[Tuple[int, int]] = [(anchor, 0)]  # (node_index, depth)
        while queue:
            current, depth = queue.pop(0)
            if current in visited:
                continue
            visited.add(current)
            candidates.append(current)
            if depth >= 2:
                continue
            for child in children_map.get(current, []):
                queue.append((child, depth + 1))

    if not candidates:
        return base_node_index
    best_idx = base_node_index
    best_score = -1.0

    for idx in candidates:
        node = semantic_dom[idx]
        tag = (node.get("tag") or "").lower()
        role = (node.get("role") or "").lower()
        placeholder = _normalize_text(node.get("placeholder"))
        name = _normalize_text(node.get("name"))
        class_name = (node.get("class") or "") or ""

        score = 0.0

        # 原始节点基础分
        if idx == base_node_index:
            score += 0.5

        # 典型可输入元素
        if tag in ("input", "textarea"):
            score += 5.0
        if role == "textbox":
            score += 4.0

        # 有 placeholder / name 的元素通常是输入控件
        if placeholder:
            score += 1.5
        if name:
            score += 1.0

        # intent 或 expected_text 中提到的字段名/含义出现在 placeholder/name 中，加分
        for key in (intent_lower, expected_lower):
            if key:
                for field in (placeholder.lower(), name.lower()):
                    if field and any(tok for tok in key.split() if tok and tok in field):
                        score += 0.5
                        break

        # class 中包含 input/text/field 等关键词略微加分
        lc = class_name.lower()
        for kw in ("input", "field", "textbox", "editor"):
            if kw in lc:
                score += 0.5

        if score > best_score:
            best_score = score
            best_idx = idx

    return best_idx


# =============================================================================
# 4. XPath 构建工具
# =============================================================================

def _escape_xpath_literal(value: str) -> str:
    """将任意文本安全转为 XPath 字面量。"""
    if '"' not in value:
        return f'"{value}"'
    if "'" not in value:
        return f"'{value}'"
    parts = value.split('"')
    return "concat(" + ', \'"\', '.join(f'"{p}"' for p in parts) + ")"


def _extract_dropdown_option_text_from_intent(intent: str) -> Optional[str]:
    import re

    if not intent:
        return None

    def _normalize_option_text(raw: str) -> Optional[str]:
        t = (raw or "").strip().strip('"\'').strip()
        if not t:
            return None
        # 若误把“字段名下拉框中的”一起提取进来，优先截取“中/中的”右侧
        for sep in ("中的", "中"):
            if sep in t:
                t = t.split(sep)[-1].strip()
        # 去掉尾部语义词（可重复）
        while True:
            nt = re.sub(r"(下拉选项|选项|下拉菜单|下拉框|下拉栏|下拉)$", "", t).strip()
            if nt == t:
                break
            t = nt
        t = t.strip("，。；;、")
        if 1 <= len(t) <= 200:
            return t
        return None

    patterns = [
        # 先匹配“在XX下拉框/栏/菜单中点击YYY(下拉)选项”
        r"点击.+?下拉(?:栏|框|菜单).*?中的\s*[\"']?(.+?)[\"']?\s*选项",
        r"选择.+?下拉(?:栏|框|菜单).*?中的\s*[\"']?(.+?)[\"']?\s*选项",
        r"点击.+?下拉(?:栏|框|菜单).*?中的\s*[\"']?(.+?)[\"']?\s*下拉选项",
        r"选择.+?下拉(?:栏|框|菜单).*?中的\s*[\"']?(.+?)[\"']?\s*下拉选项",
        r"点击.+?下拉(?:栏|框|菜单).*?中\s*[\"']?(.+?)[\"']?\s*选项",
        r"选择.+?下拉(?:栏|框|菜单).*?中\s*[\"']?(.+?)[\"']?\s*选项",
        r"点击.+?下拉(?:栏|框|菜单).*?中\s*[\"']?(.+?)[\"']?\s*下拉选项",
        r"选择.+?下拉(?:栏|框|菜单).*?中\s*[\"']?(.+?)[\"']?\s*下拉选项",
        # 再匹配“点击YYY(下拉)选项”
        r"点击\s*[\"']?(.+?)[\"']?\s*下拉选项",
        r"选择\s*[\"']?(.+?)[\"']?\s*下拉选项",
        r"点击\s*[\"']?(.+?)[\"']?\s*选项$",
        r"选择\s*[\"']?(.+?)[\"']?\s*选项$",
    ]
    for pattern in patterns:
        m = re.search(pattern, intent)
        if m:
            text = _normalize_option_text(m.group(1) or "")
            if text:
                return text
    return None


# =============================================================================
# 5a. 下拉 / 级联选项 Selector
# =============================================================================

def build_dropdown_option_selector(
    semantic_dom: List[SemanticNode],
    intent: str,
) -> Dict[str, Any]:
    """
    基于 intent + 语义 DOM 构建“组件库无关”的下拉/级联选项 selector 候选。

    【触发场景】下拉已展开，intent 为「选择/点击 XX 选项」；LLM 格式二或自动检测 dropdown_option。

    返回：
      {
        "selector": "首选 selector 或 None",
        "candidates": [候选 selector 列表],
        "option_text": "解析出的选项文本"
      }
    """
    option_text = _extract_dropdown_option_text_from_intent(intent)
    if not option_text:
        return {"selector": None, "candidates": [], "option_text": ""}

    option_text = option_text.strip()[:200]
    name_escaped = option_text.replace("\\", "\\\\").replace('"', '\\"')
    text_escaped = _escape_xpath_literal(option_text)

    roles = {
        (str(node.get("role")).lower())
        for node in semantic_dom
        if node.get("role") is not None
    }
    tags = {
        (str(node.get("tag")).lower())
        for node in semantic_dom
        if node.get("tag") is not None
    }

    candidates: List[str] = []

    # Playwright role 选择器（组件库无关，优先）
    if "option" in roles:
        candidates.append(f'role=option[name="{name_escaped}"]')
    if "menuitem" in roles:
        candidates.append(f'role=menuitem[name="{name_escaped}"]')
    if "menuitemcheckbox" in roles:
        candidates.append(f'role=menuitemcheckbox[name="{name_escaped}"]')
    if "treeitem" in roles:
        candidates.append(f'role=treeitem[name="{name_escaped}"]')

    # 全局 role XPath 兜底
    candidates.extend(
        [
            f"(//*[@role='option' and contains(normalize-space(.), {text_escaped})])[1]",
            f"(//*[@role='menuitem' and contains(normalize-space(.), {text_escaped})])[1]",
            f"(//*[@role='menuitemcheckbox' and contains(normalize-space(.), {text_escaped})])[1]",
            f"(//*[@role='treeitem' and contains(normalize-space(.), {text_escaped})])[1]",
        ]
    )

    # 限定在 listbox/menu/tree 容器内，避免误命中页面其他同名文本
    if "listbox" in roles:
        candidates.append(
            f"(//*[@role='listbox']//*[(@role='option' or @role='menuitem' or @role='menuitemcheckbox' or @role='treeitem') and contains(normalize-space(.), {text_escaped})])[1]"
        )
    if "menu" in roles or "menubar" in roles:
        candidates.append(
            f"(//*[@role='menu' or @role='menubar']//*[(@role='menuitem' or @role='menuitemcheckbox') and contains(normalize-space(.), {text_escaped})])[1]"
        )
    if "tree" in roles:
        candidates.append(
            f"(//*[@role='tree']//*[@role='treeitem' and contains(normalize-space(.), {text_escaped})])[1]"
        )

    # 原生 select/option 兜底
    if "option" in tags:
        candidates.append(f"(//option[contains(normalize-space(.), {text_escaped})])[1]")

    # class 语义关键词兜底（不绑定单一组件库）
    candidates.extend(
        [
            f"(//*[contains(@class,'option') and contains(normalize-space(.), {text_escaped})])[1]",
            f"(//*[contains(@class,'menu-item') and contains(normalize-space(.), {text_escaped})])[1]",
            f"(//*[contains(@class,'dropdown-item') and contains(normalize-space(.), {text_escaped})])[1]",
            f"(//*[contains(@class,'select-option') and contains(normalize-space(.), {text_escaped})])[1]",
            # 低优先级兼容：Element/Element Plus 常见选项结构（不影响 role 优先策略）
            f"(//li[contains(@class,'el-select-dropdown__item') and contains(normalize-space(.), {text_escaped})])[1]",
            f"(//*[contains(@class,'el-select-dropdown')]//li[contains(normalize-space(.), {text_escaped})])[1]",
            f"(//li[contains(@class,'el-cascader-node') and contains(normalize-space(.), {text_escaped})])[1]",
        ]
    )

    deduped: List[str] = []
    for s in candidates:
        if s and s not in deduped:
            deduped.append(s)

    return {
        "selector": deduped[0] if deduped else None,
        "candidates": deduped,
        "option_text": option_text,
    }


def _extract_checkbox_target_text_from_intent(intent: str) -> Optional[str]:
    import re

    if not intent:
        return None
    patterns = [
        r"(?:勾选|取消勾选|选中|取消选中|点击)\s*[\"']?(.+?)[\"']?\s*(?:树节点|节点|复选框|checkbox)?$",
        r"(?:勾选|取消勾选|选中|取消选中)\s*[\"']?(.+?)[\"']?\s*这一行",
    ]
    for pattern in patterns:
        m = re.search(pattern, intent)
        if m:
            text = (m.group(1) or "").strip().strip('"\'')
            if 1 <= len(text) <= 200:
                return text
    return None


# =============================================================================
# 5b. 复选框 Selector（非树场景）
# =============================================================================

def build_checkbox_selector(
    semantic_dom: List[SemanticNode],
    intent: str,
    target_text: str = "",
) -> Dict[str, Any]:
    """
    基于 intent + 语义 DOM 构建“非树场景”的 checkbox selector 候选（组件库无关）。

    【触发场景】勾选协议/列表多选，intent 无「树/节点」；非 build_tree_checkbox_selector 场景。

    返回：
      {
        "selector": "首选 selector 或 None",
        "candidates": [候选 selector 列表],
        "target_text": "解析出的目标文本"
      }
    """
    text = (target_text or _extract_checkbox_target_text_from_intent(intent) or "").strip()[:200]
    text_escaped = _escape_xpath_literal(text) if text else None
    name_escaped = text.replace("\\", "\\\\").replace('"', '\\"') if text else ""

    roles = {
        (str(node.get("role")).lower())
        for node in semantic_dom
        if node.get("role") is not None
    }
    tags = {
        (str(node.get("tag")).lower())
        for node in semantic_dom
        if node.get("tag") is not None
    }

    candidates: List[str] = []

    # role 级首选（更通用）
    if text:
        if "checkbox" in roles:
            candidates.append(f'role=checkbox[name="{name_escaped}"]')
        if "menuitemcheckbox" in roles:
            candidates.append(f'role=menuitemcheckbox[name="{name_escaped}"]')

        candidates.extend(
            [
                f"(//*[@role='checkbox' and contains(normalize-space(.), {text_escaped})])[1]",
                f"(//*[@role='menuitemcheckbox' and contains(normalize-space(.), {text_escaped})])[1]",
                f"(//*[@role='listbox']//*[(@role='checkbox' or @role='menuitemcheckbox') and contains(normalize-space(.), {text_escaped})])[1]",
                f"(//*[contains(@class,'checkbox') and not(ancestor::*[@role='tree' or @role='treeitem' or contains(@class,'tree')]) and contains(normalize-space(.), {text_escaped})])[1]",
            ]
        )

    # 无文本或文本不可靠时的通用兜底
    if "checkbox" in roles:
        candidates.append("role=checkbox")
    if "menuitemcheckbox" in roles:
        candidates.append("role=menuitemcheckbox")
    if "input" in tags:
        candidates.append("(//input[@type='checkbox'])[1]")
    candidates.extend(
        [
            "(//*[@role='checkbox'])[1]",
            "(//*[@role='menuitemcheckbox'])[1]",
            "(//*[contains(@class,'checkbox') and not(ancestor::*[@role='tree' or @role='treeitem' or contains(@class,'tree')])])[1]",
        ]
    )

    deduped: List[str] = []
    for s in candidates:
        if s and s not in deduped:
            deduped.append(s)

    return {
        "selector": deduped[0] if deduped else None,
        "candidates": deduped,
        "target_text": text,
    }


# =============================================================================
# 5c. 树勾选 Selector
# =============================================================================

def build_tree_checkbox_selector(
    semantic_dom: List[SemanticNode],
    intent: str,
    target_text: str = "",
) -> Dict[str, Any]:
    """
    基于 intent + 语义 DOM 构建“树勾选场景”selector 候选（组件库无关）。

    【触发场景】权限树/菜单树勾选，intent 同时含 checkbox 与 tree/节点 关键词。
    """
    text = (target_text or _extract_checkbox_target_text_from_intent(intent) or "").strip()[:200]
    text_escaped = _escape_xpath_literal(text) if text else None
    name_escaped = text.replace("\\", "\\\\").replace('"', '\\"') if text else ""

    roles = {
        (str(node.get("role")).lower())
        for node in semantic_dom
        if node.get("role") is not None
    }
    tags = {
        (str(node.get("tag")).lower())
        for node in semantic_dom
        if node.get("tag") is not None
    }

    candidates: List[str] = []

    if text:
        if "checkbox" in roles:
            candidates.append(f'role=checkbox[name="{name_escaped}"]')
        if "menuitemcheckbox" in roles:
            candidates.append(f'role=menuitemcheckbox[name="{name_escaped}"]')

        candidates.extend(
            [
                # 通用优先：以文本锚定 treeitem，再命中可点击的 checkbox 命中区（label/span/button）
                f"(//*[contains(normalize-space(.), {text_escaped})]/ancestor::*[@role='treeitem'][1]//*[(@role='checkbox' or @role='menuitemcheckbox') or ((self::label or self::span or self::button) and contains(@class,'checkbox'))])[1]",
                f"(//*[@role='treeitem'][.//*[contains(normalize-space(.), {text_escaped})]]//*[@role='checkbox'])[1]",
                f"(//*[@role='treeitem'][.//*[contains(normalize-space(.), {text_escaped})]]//*[@role='menuitemcheckbox'])[1]",
                f"(//*[@role='treeitem'][.//*[contains(normalize-space(.), {text_escaped})]]//*[self::label or self::span or self::button][contains(@class,'checkbox')])[1]",
                f"(//*[@role='tree']//*[@role='treeitem'][.//*[contains(normalize-space(.), {text_escaped})]]//*[@role='checkbox'])[1]",
                f"(//*[@role='tree']//*[@role='treeitem'][.//*[contains(normalize-space(.), {text_escaped})]]//*[self::label or self::span or self::button][contains(@class,'checkbox')])[1]",
                f"(//*[contains(@class,'tree') and .//*[contains(normalize-space(.), {text_escaped})]]//*[(@role='checkbox') or (@role='menuitemcheckbox')])[1]",
                # 对“树状展示但无 role=treeitem”的场景，按文本附近容器定位可点击 checkbox 区域
                f"(//*[contains(normalize-space(.), {text_escaped})]/ancestor::*[.//*[contains(normalize-space(.), {text_escaped})] and .//*[contains(@class,'checkbox')]][1]//*[self::label or self::span or self::button][contains(@class,'checkbox')])[1]",
                # 低优先级兼容：常见树组件的可点击 checkbox 包裹层
                f"(//*[contains(normalize-space(.), {text_escaped})]/ancestor::*[@role='treeitem' or contains(@class,'tree')][1]//span[contains(@class,'el-checkbox__input')])[1]",
                f"(//*[contains(normalize-space(.), {text_escaped})]/ancestor::*[@role='treeitem' or contains(@class,'tree')][1]//span[contains(@class,'ant-tree-checkbox')])[1]",
                # 常见树节点可见勾选区域（兼容不同组件库）
                f"(//*[contains(@class,'tree-node') or contains(@class,'treenode')][.//*[contains(normalize-space(.), {text_escaped})]]//*[contains(@class,'checkbox')])[1]",
            ]
        )

    if "treeitem" in roles:
        candidates.append("(//*[@role='treeitem']//*[@role='checkbox'])[1]")
    if "tree" in roles:
        candidates.append("(//*[@role='tree']//*[@role='checkbox'])[1]")
    candidates.extend(
        [
            "(//*[@role='checkbox'])[1]",
            "(//*[@role='menuitemcheckbox'])[1]",
            "(//*[contains(@class,'checkbox')])[1]",
        ]
    )

    deduped: List[str] = []
    for s in candidates:
        if s and s not in deduped:
            deduped.append(s)

    return {
        "selector": deduped[0] if deduped else None,
        "candidates": deduped,
        "target_text": text,
    }


def _extract_tree_node_click_text_from_intent(intent: str) -> Optional[str]:
    import re

    if not intent:
        return None
    patterns = [
        r"(?:点击|展开|收起|折叠)\s*[\"']?(.+?)[\"']?\s*树节点",
        r"(?:点击|展开|收起|折叠)\s*[\"']?(.+?)[\"']?\s*节点",
    ]
    for pattern in patterns:
        m = re.search(pattern, intent)
        if m:
            text = (m.group(1) or "").strip().strip('"\'')
            if 1 <= len(text) <= 200:
                return text
    return None


# =============================================================================
# 5d. 树节点展开 / 点击 Selector（优先 switcher/expand-icon，非节点文本）
# =============================================================================

def build_tree_node_selector(
    semantic_dom: List[SemanticNode],
    intent: str,
    target_text: str = "",
) -> Dict[str, Any]:
    """
    基于 intent + 语义 DOM 构建“树节点展开/点击”selector 候选。

    【触发场景】intent 含展开/收起/折叠 + 树节点；点 switcher 而非节点标题文本。

    目标：优先命中树节点的展开图标（svg/i/switcher），而非节点文本。
    """
    text = (target_text or _extract_tree_node_click_text_from_intent(intent) or "").strip()[:200]
    if not text:
        return {"selector": None, "candidates": [], "target_text": ""}

    text_escaped = _escape_xpath_literal(text)
    name_escaped = text.replace("\\", "\\\\").replace('"', '\\"')

    candidates = [
        # Ant Tree：标题精确匹配 -> 同节点 switcher
        f"(//*[contains(@class,'ant-tree-treenode')][.//*[contains(@class,'ant-tree-title') and normalize-space(.)={text_escaped}]]//*[contains(@class,'ant-tree-switcher')])[1]",
        f"(//*[contains(@class,'ant-tree-treenode')][.//*[contains(@class,'ant-tree-title') and normalize-space(.)={text_escaped}]]//*[contains(@class,'ant-tree-switcher')]//*[local-name()='svg'])[1]",
        # Element/custom tree：同一 content 行标题精确匹配 -> expand-icon
        f"(//div[contains(@class,'el-tree-node__content')][.//*[contains(@class,'custom-tree-node__name') and normalize-space(.)={text_escaped}]]//*[contains(@class,'el-tree-node__expand-icon')])[1]",
        f"(//div[contains(@class,'el-tree-node__content')][.//*[contains(@class,'el-tree-node__label') and normalize-space(.)={text_escaped}]]//*[contains(@class,'el-tree-node__expand-icon')])[1]",
        f"(//div[contains(@class,'el-tree-node__content')][.//p[normalize-space(.)={text_escaped}]]//*[contains(@class,'el-tree-node__expand-icon')])[1]",
        f"(//div[contains(@class,'el-tree-node__content')][.//*[contains(@class,'custom-tree-node__name') and normalize-space(.)={text_escaped}] or .//*[contains(@class,'el-tree-node__label') and normalize-space(.)={text_escaped}] or .//p[normalize-space(.)={text_escaped}]]//*[contains(@class,'el-tree-node__expand-icon')]//*[local-name()='svg'])[1]",
        # 通用 role=treeitem：优先标题精确匹配，再找 switcher/caret
        f"(//*[@role='treeitem'][.//*[contains(@class,'tree-title') and normalize-space(.)={text_escaped}] or .//*[normalize-space(.)={text_escaped}]]//*[contains(@class,'switcher') or contains(@class,'expand-icon') or contains(@class,'caret')])[1]",
        f"(//*[@role='treeitem'][.//*[contains(@class,'tree-title') and normalize-space(.)={text_escaped}] or .//*[normalize-space(.)={text_escaped}]]//*[contains(@class,'switcher') or contains(@class,'expand-icon') or contains(@class,'caret')]//*[local-name()='svg'])[1]",
        f"(//*[@role='treeitem'][.//*[normalize-space(.)={text_escaped}]]//*[@aria-label='caret-down' or @aria-label='caret-right' or contains(@aria-label,'caret')])[1]",
        # 最后兜底到 treeitem 本身（仍用精确文本）
        f'role=treeitem[name="{name_escaped}"]',
        f"(//*[@role='treeitem' and normalize-space(.)={text_escaped}])[1]",
    ]

    deduped: List[str] = []
    for s in candidates:
        if s and s not in deduped:
            deduped.append(s)

    return {
        "selector": deduped[0] if deduped else None,
        "candidates": deduped,
        "target_text": text,
    }


def _extract_el_select_trigger_field_from_intent(intent: str) -> str:
    """与 action_dispatcher._extract_dropdown_trigger_label_from_intent 对齐，供脚本侧生成 XPath 候选。"""
    import re

    if not intent:
        return ""
    for pattern in (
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
        r"点击\s*[\"']?(.+?)[\"']?\s*下拉(?:栏|框|菜单).*?中",
    ):
        m = re.search(pattern, intent)
        if m:
            lab = (m.group(1) or "").strip().strip('"\'')
            if 1 <= len(lab) <= 50:
                return lab
    return ""


# =============================================================================
# 5e. Element Plus el-select 触发器 XPath（与 action_dispatcher 字段提取对齐）
# =============================================================================

def build_el_select_trigger_selector(
    semantic_dom: List[SemanticNode],
    intent: str,
) -> Dict[str, Any]:
    """
    基于 intent 中的字段名生成 el-select 触发器 XPath 候选（不访问浏览器，由执行层校验唯一性）。

    【触发场景】Element Plus el-select，intent 为展开某字段下拉框（先于选选项一步）。
    """
    field = _extract_el_select_trigger_field_from_intent(intent or "")
    if not field:
        return {"selector": None, "candidates": [], "field_label": ""}

    te = _escape_xpath_literal(field.strip())
    candidates = [
        f"(//div[@role='dialog']//div[contains(@class,'el-form-item')][.//*[contains(normalize-space(.), {te})]]//*[contains(@class,'el-select__wrapper')])[1]",
        f"(//div[contains(@class,'el-dialog')]//div[contains(@class,'el-form-item')][.//*[contains(normalize-space(.), {te})]]//*[contains(@class,'el-select__wrapper')])[1]",
        f"(//*[contains(@class,'el-overlay-dialog')]//div[contains(@class,'el-form-item')][.//*[contains(normalize-space(.), {te})]]//*[contains(@class,'el-select__wrapper')])[1]",
        f"(//div[contains(@class,'el-form-item')][.//*[contains(normalize-space(.), {te})]]//*[contains(@class,'el-select__wrapper')])[1]",
        f"(//div[@role='dialog']//div[contains(@class,'el-form-item')][.//*[contains(normalize-space(.), {te})]]//*[contains(@class,'el-select__wrapper')]//input[@role='combobox'])[1]",
        f"(//input[contains(@placeholder, {te})]/ancestor::*[contains(@class,'el-select')][1]//div[contains(@class,'el-select__wrapper')])[1]",
    ]
    deduped: List[str] = []
    for s in candidates:
        if s and s not in deduped:
            deduped.append(s)
    return {
        "selector": deduped[0] if deduped else None,
        "candidates": deduped,
        "field_label": field,
    }


__all__ = [
    "find_nodes_by_text",
    "refine_unique_node_from_text",
    "climb_ancestors",
    "choose_best_click_target",
    "choose_best_input_target",
    "build_dropdown_option_selector",
    "build_checkbox_selector",
    "build_tree_checkbox_selector",
    "build_tree_node_selector",
    "build_el_select_trigger_selector",
    "find_switch_in_row",
]


# =============================================================================
# 5f. 表格行内 Switch / Toggle 定位
# =============================================================================

def find_switch_in_row(
    semantic_dom: List[SemanticNode],
    intent: str,
) -> Optional[int]:
    """
    当 intent 中提到「状态开关」等词时，尝试基于“行文本 + switch 类名”寻找开关节点。

    【触发场景】表格/列表「将 XX 这一行的状态开关打开」；LLM 格式二 find_switch_in_row。

    策略（两段，优先树结构，兜底用索引距离）：
      1. 从 intent 中提取行关键文本（如「名称为 sample_row 这一行」→ sample_row）
      2. 优先（依赖 parent_index）：在「行候选节点」及其父级子树中 BFS 找 class 含 'switch' 的节点
      3. 兜底（不依赖 parent_index）：若语义 DOM 无 parent_index 或未在树中找到，则用「与行文本节点
         索引距离最近」的 switch 节点（同表行在列表顺序上通常相邻）
    """
    import re

    intent_lower = (intent or "").lower()
    if not intent_lower:
        return None

    # 提取行关键文本
    row_key = ""
    m = re.search(r"为\s*([^\s，。\"'、]+)", intent)
    if m:
        row_key = m.group(1).strip()
    if not row_key:
        tokens = [t for t in re.split(r"\s+", intent) if any(ch.isalnum() for ch in t)]
        if tokens:
            row_key = tokens[-1]
    row_key_lower = row_key.lower()

    # 行候选：text 含行关键文本的节点
    row_candidate_indices: List[int] = []
    for idx, node in enumerate(semantic_dom):
        text = _normalize_text(node.get("text"))
        if text and row_key_lower in text.lower():
            row_candidate_indices.append(idx)

    # 所有 class 含 "switch" 的节点（后续两段逻辑都会用到）
    switch_indices: List[int] = []
    for idx, node in enumerate(semantic_dom):
        class_name = (node.get("class") or "") or ""
        if isinstance(class_name, str) and "switch" in class_name.lower():
            switch_indices.append(idx)

    if not switch_indices:
        return None

    # --- 优先：依赖 parent_index 的树结构查找 ---
    children_map: Dict[int, List[int]] = {}
    for idx, node in enumerate(semantic_dom):
        parent_index = node.get("parent_index")
        if isinstance(parent_index, int) and 0 <= parent_index < len(semantic_dom):
            children_map.setdefault(parent_index, []).append(idx)

    if children_map and row_candidate_indices:
        for row_idx in row_candidate_indices:
            anchors = [row_idx] + climb_ancestors(semantic_dom, row_idx, max_depth=1)
            visited: set[int] = set()
            queue: List[int] = list(anchors)
            while queue:
                current = queue.pop(0)
                if current in visited:
                    continue
                visited.add(current)
                node = semantic_dom[current]
                class_name = (node.get("class") or "") or ""
                if isinstance(class_name, str) and "switch" in class_name.lower():
                    return current
                for child in children_map.get(current, []):
                    if child not in visited:
                        queue.append(child)

    # --- 兜底：不依赖 parent_index，用索引距离选最近的 switch ---
    if row_candidate_indices:
        return min(
            switch_indices,
            key=lambda s: min(abs(s - r) for r in row_candidate_indices),
        )
    return switch_indices[0]


