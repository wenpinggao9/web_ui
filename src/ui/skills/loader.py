"""UI Agent 技能加载器：扫描 SKILL.md frontmatter，供 Planner / Element Resolver 使用。"""
from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Frontmatter 解析：安全拆分 YAML 与 Markdown 正文
# ---------------------------------------------------------------------------

def split_skill_md_frontmatter(text: str) -> tuple[str, str]:
    """
    将 SKILL.md 拆成 (frontmatter 内层 YAML 文本, 正文 Markdown)。

    不能用「第一个 \\n---\\n」截取：component_structures 的 html/click_target 多行块中
    可能出现单独一行的 ---，会误截断。结束符采用：
    1) 顶格单独一行 ---，且其后跳过空行后首行以 # 开头（正文标题）；
    2) 否则回退为第一个顶格单独一行 ---（兼容无标题模板）。
    """
    if not text.startswith("---"):
        raise ValueError("SKILL.md 应以 --- 开头的 YAML frontmatter")

    lines = text.splitlines(keepends=True)
    n = len(lines)
    end_idx: int | None = None

    for i in range(1, n):
        line = lines[i]
        raw = line.rstrip("\r\n")
        if raw != "---":
            continue
        if line.startswith((" ", "\t")):
            continue
        j = i + 1
        while j < n and not lines[j].strip():
            j += 1
        if j < n and lines[j].lstrip().startswith("#"):
            end_idx = i
            break

    if end_idx is None:
        for i in range(1, n):
            line = lines[i]
            raw = line.rstrip("\r\n")
            if raw == "---" and not line.startswith((" ", "\t")):
                end_idx = i
                break

    if end_idx is None:
        raise ValueError("未找到 frontmatter 结束分隔行 ---")

    fm_inner = "".join(lines[1:end_idx])
    body = "".join(lines[end_idx + 1 :])
    return fm_inner, body


def _parse_yaml_frontmatter(text: str) -> Dict[str, Any]:
    """
    解析 Markdown 文件顶部的 YAML frontmatter。
    约定格式：
      ---
      key: value
      ---
    """
    try:
        fm_text, _ = split_skill_md_frontmatter(text)
    except ValueError:
        return {}

    fm_text = fm_text.strip()
    if not fm_text:
        return {}
    try:
        import yaml
    except ImportError:
        logger.debug("未安装 pyyaml，无法解析 SKILL.md frontmatter")
        return {}
    try:
        data = yaml.safe_load(fm_text) or {}
        return data if isinstance(data, dict) else {}
    except Exception as e:
        logger.warning("解析 SKILL.md frontmatter 失败: %s", e)
        return {}


# ---------------------------------------------------------------------------
# 技能发现与加载
# ---------------------------------------------------------------------------

def load_all_skill_frontmatters(base_dir: Optional[Path] = None) -> List[Dict[str, Any]]:
    """
    扫描技能目录下的所有 SKILL.md，返回其 frontmatter 列表（热插拔：仅依赖 SKILL.md）。
    默认扫描 src/ui/skills/ 下的子目录；外部技能目录可由调度层传入 base_dir。
    """
    root = base_dir or Path(__file__).resolve().parent
    results: List[Dict[str, Any]] = []
    try:
        for child in root.iterdir():
            if not child.is_dir():
                continue
            skill_md = child / "SKILL.md"
            if not skill_md.exists():
                continue
            text = skill_md.read_text(encoding="utf-8")
            fm = _parse_yaml_frontmatter(text)
            if not fm:
                continue
            fm["_skill_base_dir"] = str(child)
            fm["_skill_md_path"] = str(skill_md)
            results.append(fm)
    except Exception as e:
        logger.warning("扫描技能目录失败: %s", e)
    return results


def load_skill_text(skill_name: str, file_name: str = "SKILL.md") -> str:
    """
    从 src/ui/skills/{skill_name}/{file_name} 加载 Skill 文本。
    若文件不存在或读取失败，返回空字符串并记录 warning 日志。
    """
    try:
        base_dir = Path(__file__).resolve().parent
        skill_path = base_dir / skill_name / file_name
        if not skill_path.exists():
            logger.warning("未找到 UI Skill 文件: %s", skill_path)
            return ""
        text = skill_path.read_text(encoding="utf-8")
        logger.debug("已加载 UI Skill: %s (长度=%d)", skill_path, len(text))
        return text
    except Exception as e:
        logger.warning("加载 UI Skill 失败: %s", e)
        return ""


# ---------------------------------------------------------------------------
# Prompt 注入：面向 LLM 的技能目录（隐藏 scripts 路径）
# ---------------------------------------------------------------------------

def format_skills_for_prompt(
    frontmatters: Optional[List[Dict[str, Any]]] = None,
) -> str:
    """
    将已加载的 skill frontmatter 格式化为可直接拼入 system prompt 的文本。
    只提取 name / description / entrypoints，不暴露脚本路径等内部细节。
    component_structures 不注入 prompt，由 get_component_click_target 按需查找。

    Returns:
        格式化后的技能描述文本；若无可用技能则返回空字符串。
    """
    fms = frontmatters if frontmatters is not None else load_all_skill_frontmatters()
    if not fms:
        return ""

    lines: List[str] = ["你可以使用以下技能："]
    lines.append("")

    for fm in fms:
        skill_name = fm.get("name") or "unnamed_skill"
        skill_desc = fm.get("description") or ""
        tags = fm.get("tags") or []

        lines.append(f"### 技能：{skill_name}")
        if skill_desc:
            lines.append(f"  说明：{skill_desc}")
        if tags:
            lines.append(f"  标签：{', '.join(str(t) for t in tags)}")

        entrypoints = fm.get("entrypoints") or {}
        if isinstance(entrypoints, dict) and entrypoints:
            lines.append("  能力列表：")
            for ep_name, ep_conf in entrypoints.items():
                if not isinstance(ep_conf, dict):
                    continue
                ep_desc = ep_conf.get("description") or ep_name
                lines.append(f"    - {ep_name}：{ep_desc}")

        # 告知 LLM 支持哪些组件库（仅列名称和 class 特征，不暴露完整结构）
        comp_structs = fm.get("component_structures")
        if isinstance(comp_structs, dict) and comp_structs:
            libs_info = []
            for lib_name, lib_conf in comp_structs.items():
                if not isinstance(lib_conf, dict):
                    continue
                feats = lib_conf.get("class_features") or []
                feat_str = "/".join(str(f) for f in feats) if feats else "通用"
                libs_info.append(f"{lib_name}(class 含 {feat_str})")
            if libs_info:
                lines.append(f"  已适配组件库：{', '.join(libs_info)}")

        lines.append("")

    lines.append("以上技能由系统在执行阶段自动调用，你无需手动触发。请在规划动作时充分利用这些能力覆盖的场景。")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 执行期组件结构查询 + Planner 组件索引
# ---------------------------------------------------------------------------

def get_component_structure(
    frontmatters: List[Dict[str, Any]],
    component_library: str,
    component_type: str,
) -> Optional[Dict[str, str]]:
    """
    从 frontmatter 的 component_structures 中按需查找组件的 HTML 结构和点击目标。

    Args:
        frontmatters: 已加载的 skill frontmatter 列表
        component_library: 组件库名称（如 'ant-design'、'element-ui'）
        component_type: 组件类型（如 'dropdown_option'、'tree_checkbox'）

    Returns:
        {"html": "组件完整 HTML 结构", "click_target": "需要点击的元素 HTML 片段"}
        未找到时返回 None
    """
    lib_key = (component_library or "").strip().lower()
    comp_key = (component_type or "").strip().lower()
    if not lib_key or not comp_key:
        return None

    for fm in frontmatters:
        structs = fm.get("component_structures")
        if not isinstance(structs, dict):
            continue
        lib_conf = structs.get(lib_key)
        if not isinstance(lib_conf, dict):
            for k, v in structs.items():
                if lib_key in k.lower() or k.lower() in lib_key:
                    lib_conf = v
                    break
        if not isinstance(lib_conf, dict):
            continue
        comp_conf = lib_conf.get(comp_key)
        if isinstance(comp_conf, dict):
            html = (comp_conf.get("html") or "").strip()
            click_target = (comp_conf.get("click_target") or "").strip()
            if html or click_target:
                return {"html": html, "click_target": click_target}

    if lib_key != "generic":
        return get_component_structure(frontmatters, "generic", component_type)
    return None


def format_component_index_with_select_html(
    frontmatters: List[Dict[str, Any]],
) -> str:
    """
    为 Action Planner 生成渐进式组件索引：
    - 选择类组件（select/dropdown/cascader/picker 等）：保留完整 HTML，因为 intent 写法对这些组件影响最大
    - 其他组件：只保留名称列表 + class_features，保留风格参照但不占空间
    HTML 的完整内容仍由 element_resolver 通过 get_component_structure 按需查找。

    Returns:
        格式化的组件索引文本
    """
    if not frontmatters:
        return ""

    _SELECT_KEYWORDS = (
        "select", "dropdown", "cascad", "picker", "transfer", "mention",
    )
    _MEDIUM_RISK_KEYWORDS = (
        "table", "tree", "dialog", "upload", "tab", "collapse",
        "popover", "menu", "checkbox", "switch",
    )

    lines: List[str] = []
    for fm in frontmatters:
        structs = fm.get("component_structures")
        if not isinstance(structs, dict):
            continue
        for lib_name, lib_conf in structs.items():
            if not isinstance(lib_conf, dict):
                continue
            class_feats = lib_conf.get("class_features", [])
            lines.append(f"{lib_name}:")
            lines.append(f"  class_features: {class_feats}")
            lines.append(f"  components:")
            for comp_name, comp_conf in lib_conf.items():
                if comp_name == "class_features":
                    continue
                is_select = any(k in comp_name.lower() for k in _SELECT_KEYWORDS)
                is_medium = any(k in comp_name.lower() for k in _MEDIUM_RISK_KEYWORDS)
                keep_html = is_select or is_medium
                if keep_html and isinstance(comp_conf, dict):
                    # 选择类 + 中风险组件：保留完整 HTML（压缩 SVG）
                    lines.append(f"    {comp_name}:")
                    html = comp_conf.get("html", "")
                    if html:
                        # 压缩 SVG 内联图标
                        html = re.sub(
                            r"<svg[^>]*>.*?</svg>", "<svg/>", html, flags=re.DOTALL
                        )
                        lines.append(f"      html: |")
                        for hl in html.splitlines():
                            lines.append(f"        {hl}")
                    ct = comp_conf.get("click_target", "")
                    if ct:
                        lines.append(f"      click_target: |")
                        for cl in ct.splitlines():
                            lines.append(f"        {cl}")
                else:
                    # 非选择类：只保留组件名（提供风格参照）
                    lines.append(f"    - {comp_name}")

    return "\n".join(lines)


__all__ = [
    "load_skill_text",
    "load_all_skill_frontmatters",
    "format_skills_for_prompt",
    "get_component_structure",
    "split_skill_md_frontmatter",
    "format_component_index",
    "format_component_index_with_select_html",
]

