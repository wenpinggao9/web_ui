"""Resource Manager：管理测试资源（文件）的统一抽象"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)


class ResourceError(Exception):
    """资源相关错误的基类"""
    pass


class ResourceNotFoundError(ResourceError):
    """资源引用不存在错误（用例数据问题）"""
    pass


class ResourceSourceNotAllowedError(ResourceError):
    """资源 source 类型在当前 execution_mode 不允许（环境/配置问题）"""
    pass


class ResourceFileMissingError(ResourceError):
    """资源文件路径不存在错误（文件未放置问题）"""
    pass


class ResourceManager:
    """
    资源管理器：负责 Resource → 真实文件路径的解析
    
    职责（严格限定）：
    - Resource → 真实文件路径（ref → path）
    - 执行模式验证（Server Runner 不允许 local 资源）
    - 不关心 Playwright、LLM、Step 语义
    
    重要说明：
    - Resource 选择是测试数据建模问题，不是语言理解问题，因此不交给 LLM 决策。
    - LLM 生成的 upload 动作只包含 ref，不包含路径或 selector。
    
    行为规范：
    - source == "assets" → <task_dir>/assets/<file_name>
    - source == "upload" → 从 upload_files 映射中匹配 file_name，返回实际文件路径
    - source == "local" → 仅允许 local_worker，从配置/环境变量读取本地绝对路径
    """
    
    def __init__(
        self,
        task_dir: Path,
        execution_mode: str = "server",
        upload_files: Optional[Dict[str, Path]] = None,
        local_file_config: Optional[Dict[str, str]] = None,
        batch_dir: Optional[Path] = None,
        base_output_dir: Optional[Path] = None,
        asset_library_dirs: Optional[List[Path]] = None,
    ):
        """
        初始化资源管理器
        
        Args:
            task_dir: 任务目录（case_dir，用于构建 assets 和 upload 路径）
            execution_mode: 执行模式（"server" 或 "local_worker"）
            upload_files: 上传文件映射，格式：{"file_name": Path(实际文件路径)}（用于 source="upload"）
            local_file_config: 本地文件配置映射，格式：{"file_name": "绝对路径"}（用于 source="local"）
            batch_dir: 批次目录（可选，用于 assets 资源的查找路径）
            base_output_dir: 基础输出目录（可选，用于 assets 资源的查找路径）
            asset_library_dirs: 额外资源库目录（如项目根下 test_assets/），在 batch 之后、base_output 之前参与查找
        """
        self.task_dir = Path(task_dir)
        self.execution_mode = execution_mode
        self.upload_files = upload_files or {}  # API 上传的文件映射
        self.local_file_config = local_file_config or {}  # 本地文件配置映射
        self.batch_dir = Path(batch_dir) if batch_dir else None
        self.base_output_dir = Path(base_output_dir) if base_output_dir else None
        self.asset_library_dirs: List[Path] = []
        for p in asset_library_dirs or []:
            try:
                rp = Path(p).resolve()
                if rp.is_dir() and rp not in self.asset_library_dirs:
                    self.asset_library_dirs.append(rp)
            except (OSError, ValueError):
                continue
        
        # 定义资源目录（case_dir 级别）
        self.assets_dir = self.task_dir / "assets"
        self.uploads_dir = self.task_dir / "uploads"
    
    def resolve_resource(self, resources: Dict[str, Dict[str, str]], ref: str) -> Path:
        """
        解析资源引用为真实文件路径
        
        Args:
            resources: 资源字典，格式：{"resource_name": {"source": "assets|upload|local", "file_name": "...", "path": "..."}}
            ref: 资源引用名称
        
        Returns:
            真实文件路径
        
        Raises:
            ResourceNotFoundError: 如果 ref 不存在（用例数据问题）
            ResourceSourceNotAllowedError: 如果 source 类型在当前 execution_mode 不允许（环境/配置问题）
            ResourceFileMissingError: 如果文件路径不存在（文件未放置问题）
            ResourceError: 其他资源相关错误
        
        路径解析规则：
        - source="assets": <task_dir>/assets/<file_name>
        - source="upload": 从 upload_files 映射中匹配 file_name
        - source="local": 从 local_file_config 或环境变量中读取绝对路径（仅 local_worker 模式）
        """
        if not resources:
            logger.error(f"资源字典为空，无法解析引用: {ref}（请检查用例数据中的 resources 定义是否正确解析）")
            raise ResourceNotFoundError(f"资源字典为空，无法解析引用: {ref}")
        
        logger.debug(f"解析资源引用: ref={ref}, resources keys: {list(resources.keys())}")
        
        if ref not in resources:
            raise ResourceNotFoundError(
                f"资源引用不存在: {ref} (可用资源: {list(resources.keys())})"
            )
        
        resource = resources[ref]
        source = resource.get("source", "").lower()
        
        # 支持 file_name 和 path 字段（向后兼容）
        # file_name 是新的标准字段（仅包含文件名），path 是旧字段
        file_name = resource.get("file_name") or resource.get("path", "")
        
        if not source:
            raise ResourceError(f"资源 '{ref}' 缺少 source 字段")
        
        if not file_name:
            raise ResourceError(f"资源 '{ref}' 缺少 file_name 或 path 字段")
        
        # 根据 source 解析路径
        if source == "assets":
            # assets: 支持多级查找路径（优先级从高到低）
            # 1. <case_dir>/assets/<file_name> (最具体，每个用例独享)
            # 2. <batch_dir>/assets/<file_name> (批次级别，同批次用例共享)
            # 3. 资源库目录（如项目根/test_assets）
            # 4. <base_output_dir>/assets/<file_name> (项目级别，所有用例共享，最方便)
            search_paths = [self.assets_dir]  # case_dir/assets
            
            if self.batch_dir:
                batch_assets = self.batch_dir / "assets"
                if batch_assets not in search_paths:
                    search_paths.append(batch_assets)
            
            for lib in self.asset_library_dirs:
                if lib not in search_paths:
                    search_paths.append(lib)
            
            if self.base_output_dir:
                base_assets = self.base_output_dir / "assets"
                if base_assets not in search_paths:
                    search_paths.append(base_assets)
            
            # 按优先级查找文件
            for assets_dir in search_paths:
                file_path = assets_dir / file_name
                if file_path.exists():
                    logger.debug(f"解析资源: {ref} → {file_path} (source: assets, file_name: {file_name}, 查找路径: {assets_dir})")
                    return file_path
            
            # 如果所有路径都找不到，列出所有尝试过的路径
            attempted_paths = [str(assets_dir / file_name) for assets_dir in search_paths]
            raise ResourceFileMissingError(
                f"资源文件不存在: {file_name} (资源: {ref}, source: assets)\n"
                f"已尝试以下路径:\n  - " + "\n  - ".join(attempted_paths) + "\n"
                f"请将文件放到以上任一目录中。"
            )
        
        elif source == "upload":
            # upload: 从 upload_files 映射中匹配 file_name
            # upload_files 格式: {"file_name": Path(实际文件路径)}
            if file_name not in self.upload_files:
                # 如果不在映射中，尝试在 uploads_dir 中查找（向后兼容）
                file_path = self.uploads_dir / file_name
                if file_path.exists():
                    logger.warning(
                        f"资源 '{ref}' 的 file_name '{file_name}' 不在 upload_files 映射中，"
                        f"但找到文件: {file_path}（向后兼容模式）"
                    )
                    return file_path
                
                raise ResourceFileMissingError(
                    f"上传文件未找到: file_name='{file_name}' (资源: {ref}, source: upload)。"
                    f"请确保在 API 调用时上传了名为 '{file_name}' 的文件，"
                    f"或在 upload_files 映射中提供该文件的路径。"
                )
            
            # 从映射中获取实际文件路径
            file_path = self.upload_files[file_name]
            if not isinstance(file_path, Path):
                file_path = Path(file_path)
            
            if not file_path.exists():
                raise ResourceFileMissingError(
                    f"上传文件不存在: {file_path} (资源: {ref}, source: upload, file_name: {file_name})"
                )
            logger.debug(f"解析资源: {ref} → {file_path} (source: upload, file_name: {file_name})")
            return file_path
        
        elif source == "local":
            # local: 仅允许 local_worker 模式，从配置或环境变量读取绝对路径
            if self.execution_mode != "local_worker":
                raise ResourceSourceNotAllowedError(
                    f"资源 '{ref}' 的 source 为 'local'，但当前执行模式为 '{self.execution_mode}'。"
                    f"local 资源仅允许在 'local_worker' 模式下使用（Server Runner 无法访问员工本地文件）。"
                )
            
            # 优先从 local_file_config 读取
            if file_name in self.local_file_config:
                file_path_str = self.local_file_config[file_name]
                file_path = Path(file_path_str)
            else:
                # 尝试从环境变量读取（格式：RESOURCE_LOCAL_{file_name}）
                import os
                env_var_name = f"RESOURCE_LOCAL_{file_name.upper().replace('.', '_').replace('-', '_')}"
                file_path_str = os.getenv(env_var_name)
                
                if file_path_str:
                    file_path = Path(file_path_str)
                else:
                    raise ResourceFileMissingError(
                        f"本地文件配置未找到: file_name='{file_name}' (资源: {ref}, source: local)。"
                        f"请通过 local_file_config 或环境变量 {env_var_name} 提供本地文件的绝对路径。"
                    )
            
            if not file_path.exists():
                raise ResourceFileMissingError(
                    f"本地文件不存在: {file_path} (资源: {ref}, source: local, file_name: {file_name})"
                )
            logger.debug(f"解析资源: {ref} → {file_path} (source: local, file_name: {file_name})")
            return file_path
        
        else:
            raise ResourceError(f"无效的资源 source: {source} (资源: {ref})，必须是 assets、upload 或 local")
    
    def ensure_resource_dirs(self) -> None:
        """确保资源目录存在"""
        self.assets_dir.mkdir(parents=True, exist_ok=True)
        self.uploads_dir.mkdir(parents=True, exist_ok=True)


__all__ = [
    "ResourceManager",
    "ResourceError",
    "ResourceNotFoundError",
    "ResourceSourceNotAllowedError",
    "ResourceFileMissingError",
]

