from __future__ import annotations

import re
import logging
from pathlib import Path
from typing import Any, Dict, List, Optional

import yaml

logger = logging.getLogger(__name__)


def _get_heading_level(line: str) -> Optional[int]:
    """获取标题层级，返回 # 的数量，如果不是标题返回 None"""
    match = re.match(r"^(#+)\s", line)
    if match:
        return len(match.group(1))
    return None


def _extract_heading_text(line: str) -> str:
    """提取标题文本（去除 # 符号）"""
    return re.sub(r"^#+\s*", "", line).strip()


def parse_functional_testcase_md(md_text: str, file_name: str = "") -> List[Dict[str, Any]]:
    """
    解析功能型 Markdown，按标题层级拆分多个用例。
    
    格式要求：
    # 一级模块  
    ## 二级模块  
    ### 三级模块  
    #### 用例ID：xxx  
    ##### 优先级  
    ##### 前置条件  
    ##### 操作步骤  
    ##### 预期结果
    ##### 资源定义 (Resources)
    
    注意：如果未来标题层级发生变化（例如"操作步骤"不再是 h5），
    需要修改此函数中对应的层级判断逻辑。
    
    返回用例列表，每个用例包含：
    - case_id: 用例ID
    - priority: 优先级
    - preconditions: 前置条件列表
    - steps: 操作步骤列表
    - expectations: 预期结果列表
    - case_dependencies: 用例依赖列表（自然语言，可选）
    - feature_titles: 模块链路 [一级, 二级, 三级]
    - resources: 资源定义（可选，格式：{"resource_name": {"source": "...", "file_name": "...", "path": "..."}}）
    - notes: 解析备注
    
    资源定义格式（YAML）：
    ```yaml
    upload_file:
      source: assets | upload | local
      file_name: sample.docx
    ```
    
    重要说明：
    - Resource 选择是测试数据建模问题，不是语言理解问题，因此不交给 LLM 决策
    - Markdown 中资源路径只能写文件名，不能写绝对路径
    - LLM 生成的 upload 动作只包含 ref，不包含路径或 selector
    """
    # 不要 strip() 所有行，保留原始缩进（YAML 依赖缩进）
    # 只在检查标题等需要时再 strip()
    lines = md_text.splitlines()
    
    # 当前模块路径（一级/二级/三级）
    level1: Optional[str] = None
    level2: Optional[str] = None
    level3: Optional[str] = None
    
    # 当前用例数据
    current_case: Optional[Dict[str, Any]] = None
    cases: List[Dict[str, Any]] = []
    
    section: Optional[str] = None  # "pre", "steps", "expect", "dep", "resources"
    resources_lines: List[str] = []  # 用于收集资源定义的 YAML 内容
    
    for raw in lines:
        # 检查空行（去除空白字符后）
        if not raw.strip():
            continue
        
        heading_level = _get_heading_level(raw)
        
        # 处理标题层级
        if heading_level == 1:
            # 一级模块：保存上一个用例（如果有），重置模块路径
            if current_case:
                cases.append(current_case)
                current_case = None
            level1 = _extract_heading_text(raw)
            level2 = None
            level3 = None
            section = None
            continue
        elif heading_level == 2:
            # 二级模块
            level2 = _extract_heading_text(raw)
            level3 = None
            section = None
            resources_lines = []  # 重置资源定义行（新模块开始）
            continue
        elif heading_level == 3:
            # 三级模块
            level3 = _extract_heading_text(raw)
            section = None
            resources_lines = []  # 重置资源定义行（新模块开始）
            continue
        elif heading_level == 4:
            # 用例ID：保存上一个用例（如果有），开始新用例
            if current_case:
                # 处理上一个用例的资源定义（如果有）
                if resources_lines:
                    try:
                        resources = _parse_resources_yaml(resources_lines)
                        current_case["resources"] = resources
                    except Exception as e:
                        logger.warning(f"用例 {current_case.get('case_id', 'unknown')} 的资源定义解析失败: {e}")
                        current_case["notes"].append(f"资源定义解析失败: {str(e)}")
                    finally:
                        resources_lines = []  # 重置资源定义行
                cases.append(current_case)
            
            # 提取用例ID
            case_id_match = re.search(r"用例ID[:：]\s*(.+)", raw)
            if case_id_match:
                case_id = case_id_match.group(1).strip()
                # 构建 feature_titles（模块链路）
                feature_titles = []
                if level1:
                    feature_titles.append(level1)
                if level2:
                    feature_titles.append(level2)
                if level3:
                    feature_titles.append(level3)
                
                # 初始化新用例
                current_case = {
                    "case_id": case_id,
                    "priority": None,
                    "preconditions": [],
                    "steps": [],
                    "expectations": [],
                    "case_dependencies": [],
                    "feature_titles": feature_titles,
                    "resources": {},  # 资源定义（可选）
                    "notes": [],
                }
                section = None
                resources_lines = []  # 重置资源定义行
            continue
        elif heading_level == 5:
            # h5 可能是：优先级、前置条件、操作步骤、预期结果
            heading_text = _extract_heading_text(raw)
            
            if re.search(r"优先级[:：]", heading_text):
                if current_case:
                    priority_match = re.search(r"优先级[:：]\s*(.+)", heading_text)
                    if priority_match:
                        current_case["priority"] = priority_match.group(1).strip()
                section = None
                continue
            elif re.search(r"前置条件", heading_text):
                section = "pre"
                if current_case:
                    # 尝试从标题行提取前置条件内容（忽略标题上仅有「：」等无实质文案）
                    pre_match = re.search(r"前置条件[:：]?\s*(.+)", heading_text)
                    if pre_match:
                        rest = pre_match.group(1).strip()
                        if rest and not _is_garbage_list_line(rest):
                            current_case["preconditions"].append(rest)
                continue
            elif re.search(r"操作步骤", heading_text):
                section = "steps"
                continue
            elif re.search(r"预期结果", heading_text):
                section = "expect"
                continue
            elif re.search(r"用例依赖", heading_text):
                section = "dep"
                if current_case:
                    dep_match = re.search(r"用例依赖[:：]?\s*(.+)", heading_text)
                    if dep_match and dep_match.group(1).strip():
                        current_case["case_dependencies"].append(dep_match.group(1).strip())
                continue
            elif re.search(r"资源定义", heading_text, re.IGNORECASE) or re.search(r"^resources", heading_text, re.IGNORECASE):
                # 支持 "资源定义"、"Resources"、"资源定义 (Resources)" 等格式
                # 注意：使用 ^resources 确保匹配以 resources 开头的标题（避免误匹配其他包含 resources 的标题）
                if current_case:
                    section = "resources"
                    resources_lines = []  # 重置资源定义行（开始收集新用例的资源定义）
                    logger.debug(f"检测到资源定义标题: {heading_text}")
                continue
        
        # 处理非标题行：根据当前 section 添加到对应字段
        if current_case:
            if section == "pre":
                _append_list_item(current_case["preconditions"], raw)
            elif section == "steps":
                _append_list_item(current_case["steps"], raw)
            elif section == "expect":
                _append_list_item(current_case["expectations"], raw)
            elif section == "dep":
                _append_list_item(current_case["case_dependencies"], raw)
            elif section == "resources":
                # 收集资源定义的 YAML 内容
                resources_lines.append(raw)
                logger.debug(f"收集资源定义行: {raw[:100]}...")
    
    # 保存最后一个用例（需要在保存前处理 resources）
    if current_case:
        # 处理最后一个用例的资源定义（如果有）
        if resources_lines:
            logger.debug(f"用例 {current_case.get('case_id', 'unknown')} 的资源定义行数: {len(resources_lines)}")
            try:
                resources = _parse_resources_yaml(resources_lines)
                current_case["resources"] = resources
                logger.debug(f"成功解析资源定义: {list(resources.keys())}")
            except Exception as e:
                logger.warning(f"用例 {current_case.get('case_id', 'unknown')} 的资源定义解析失败: {e}")
                logger.debug(f"失败的资源定义原始内容: {resources_lines}")
                current_case["notes"].append(f"资源定义解析失败: {str(e)}")
        cases.append(current_case)
    
    # 验证并添加备注
    for case in cases:
        missing = []
        if not case.get("case_id"):
            missing.append("case_id")
        if not case.get("priority"):
            missing.append("priority")
        if not case.get("steps"):
            missing.append("steps")
        if not case.get("expectations"):
            missing.append("expectations")
        if missing:
            case["notes"].append(f"未解析字段: {', '.join(missing)}")
        
        # 如果没有 feature_titles，使用文件名（标记为回退，导航时应跳过）
        if not case.get("feature_titles") and file_name:
            case["feature_titles"] = [Path(file_name).stem]
            case["_feature_titles_fallback"] = True
    
    return cases


def parse_markdown_file(file_path: str) -> List[Dict[str, Any]]:
    """解析 Markdown 文件，返回用例列表"""
    # 解析文件路径（支持相对路径和绝对路径）
    file_path_obj = Path(file_path)
    if not file_path_obj.is_absolute():
        # 如果是相对路径，尝试从项目根目录解析
        # 获取项目根目录（假设 test_parser.py 在 src/ui/parser/ 下）
        project_root = Path(__file__).resolve().parents[3]
        file_path_obj = project_root / file_path
    
    # 检查文件是否存在
    if not file_path_obj.exists():
        # 提供更友好的错误提示
        raise FileNotFoundError(
            f"测试用例文件不存在: {file_path_obj}\n"
            f"请检查文件路径是否正确，或使用绝对路径。"
        )
    
    md_text = file_path_obj.read_text(encoding="utf-8")
    return parse_functional_testcase_md(md_text, file_name=file_path_obj.name)


def parse_testcase(file_path: str) -> List[Dict[str, Any]]:
    """
    解析测试用例文件，返回用例列表。
    
    每个用例包含：
    - case_id: 用例ID
    - priority: 优先级
    - preconditions: 前置条件列表
    - steps: 操作步骤列表
    - expectations: 预期结果列表
    - case_dependencies: 用例依赖列表（可选）
    - feature_titles: 模块链路 [一级, 二级, 三级]
    - notes: 解析备注
    """
    if file_path.endswith(".md"):
        return parse_markdown_file(file_path)
    raise ValueError("仅支持 .md 测试用例")


def _is_garbage_list_line(text: str) -> bool:
    """无实质语义的一行（如单独全角/半角冒号），不记入列表。"""
    t = (text or "").strip()
    if not t:
        return True
    return bool(re.fullmatch(r"[\s：:；;，,。.、·\-]+", t))


def _append_list_item(bucket: List[str], raw: str) -> None:
    if re.match(r"^[-*\d\.]", raw):
        cleaned = re.sub(r"^[-*\d\.\s]+", "", raw).strip()
        if cleaned and not _is_garbage_list_line(cleaned):
            bucket.append(cleaned)
    else:
        c = raw.strip()
        if c and not _is_garbage_list_line(c):
            bucket.append(c)


def _parse_resources_yaml(resources_lines: List[str]) -> Dict[str, Dict[str, str]]:
    """
    解析资源定义的 YAML 内容
    
    Args:
        resources_lines: 资源定义的 YAML 行列表
    
    Returns:
        资源字典，格式：{"resource_name": {"source": "...", "file_name": "...", "path": "..."}}
        
    Raises:
        ValueError: 如果 YAML 格式错误或缺少必需字段
    """
    if not resources_lines:
        return {}
    
    # 合并所有行
    yaml_content = "\n".join(resources_lines)
    
    # 清理空行、注释和代码块标记
    yaml_lines = []
    for line in yaml_content.splitlines():
        stripped = line.strip()
        # 跳过空行、注释和代码块标记（```yaml, ```, ```等）
        if stripped and not stripped.startswith("#"):
            # 跳过 Markdown 代码块标记
            if stripped.startswith("```"):
                continue
            yaml_lines.append(line)
    
    if not yaml_lines:
        return {}
    
    yaml_content = "\n".join(yaml_lines)
    
    # 调试：记录实际解析的 YAML 内容（使用 INFO 级别，确保能看到）
    logger.info(f"准备解析的资源定义 YAML 内容 (共 {len(yaml_lines)} 行):\n{yaml_content}")
    
    try:
        # 解析 YAML
        resources_data = yaml.safe_load(yaml_content)
        
        logger.info(f"YAML 解析结果: {resources_data} (类型: {type(resources_data).__name__})")
        
        if not resources_data:
            logger.warning("YAML 解析结果为空")
            return {}
        
        if not isinstance(resources_data, dict):
            raise ValueError(f"资源定义必须是字典格式，当前类型: {type(resources_data).__name__}")
        
        # 验证并转换资源格式
        validated_resources = {}
        valid_sources = {"assets", "upload", "local"}
        
        for ref, resource_def in resources_data.items():
            logger.info(f"处理资源: {ref} = {resource_def} (类型: {type(resource_def).__name__})")
            if not isinstance(resource_def, dict):
                raise ValueError(f"资源 '{ref}' 的定义必须是字典格式，当前类型: {type(resource_def).__name__}")
            
            # 检查必需字段
            if "source" not in resource_def:
                raise ValueError(f"资源 '{ref}' 缺少必需字段 'source'")
            
            if "file_name" not in resource_def:
                raise ValueError(f"资源 '{ref}' 缺少必需字段 'file_name'")
            
            source = resource_def["source"].lower().strip()
            file_name = resource_def["file_name"].strip()
            
            # 验证 source
            if source not in valid_sources:
                raise ValueError(
                    f"资源 '{ref}' 的 source 值无效: '{source}'，必须是 {', '.join(valid_sources)} 之一"
                )
            
            # 验证 file_name（不能是绝对路径）
            if Path(file_name).is_absolute():
                raise ValueError(
                    f"资源 '{ref}' 的 file_name 不能是绝对路径，只能使用文件名: '{file_name}'"
                )
            
            # 检查路径分隔符（防止使用相对路径）
            if "/" in file_name or "\\" in file_name:
                # 允许文件名包含路径分隔符，但需要警告
                logger.warning(
                    f"资源 '{ref}' 的 file_name 包含路径分隔符: '{file_name}'，"
                    f"建议只使用文件名（不包含路径）"
                )
            
            # 构建符合 ResourceManager 格式的资源定义
            # ResourceManager 使用 path 字段存储文件路径
            # 对于 assets 和 upload，path 就是 file_name（相对路径）
            # 对于 local，需要在 ResourceManager 中从配置读取绝对路径
            validated_resources[ref] = {
                "source": source,
                "file_name": file_name,  # 保留原始 file_name
                "path": file_name,  # 对于 assets/upload，path = file_name；对于 local，ResourceManager 会重新解析
            }
        
        logger.debug(f"成功解析 {len(validated_resources)} 个资源定义")
        return validated_resources
        
    except yaml.YAMLError as e:
        raise ValueError(f"资源定义 YAML 格式错误: {str(e)}")
    except Exception as e:
        if isinstance(e, ValueError):
            raise
        raise ValueError(f"解析资源定义时发生错误: {str(e)}")

