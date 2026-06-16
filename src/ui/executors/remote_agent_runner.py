"""Remote Agent Runner 执行器：将任务分发给远程 Runtime Worker"""

import logging
import os
import base64
from pathlib import Path
from typing import Any, Dict, Optional

import requests

from .base import UIExecutionBackend

logger = logging.getLogger(__name__)


class RemoteAgentRunner(UIExecutionBackend):
    """远程 Agent 执行器，将任务分发给已注册的 Runtime Worker"""
    
    def __init__(self, agent_url: Optional[str] = None):
        """
        初始化远程 Agent 执行器
        
        Args:
            agent_url: Runtime Worker 的 URL（如果为 None，则从 ServerAgentRegistry 选择）
        """
        self.agent_url = agent_url
    
    def submit_task(self, task_payload: Dict[str, Any]) -> Dict[str, Any]:
        """
        将任务分发给远程 Runtime Worker
        
        Args:
            task_payload: 任务负载，包含：
                - task_id: 任务ID
                - test_file: 测试文件路径（Server 端路径）
                - config: 配置覆盖字典
        
        Returns:
            执行结果
        """
        task_id = task_payload.get("task_id")
        test_file = task_payload.get("test_file")
        on_result_ready = task_payload.pop("_on_result_ready", None)

        if not test_file:
            raise ValueError("test_file 不能为空")
        
        # 读取文件内容（因为 Agent 在远程，无法访问 Server 的文件系统）
        import os
        if not os.path.exists(test_file):
            raise FileNotFoundError(f"测试文件不存在: {test_file}")
        
        try:
            with open(test_file, "r", encoding="utf-8") as f:
                test_file_content = f.read()
        except Exception as e:
            raise RuntimeError(f"读取测试文件失败: {e}") from e
        
        # 处理上传的文件（将文件内容编码为 base64）
        import base64
        upload_files_data = {}
        upload_files = task_payload.get("upload_files", {})
        if upload_files:
            for file_name, file_path in upload_files.items():
                file_path_obj = Path(file_path) if not isinstance(file_path, Path) else file_path
                if file_path_obj.exists():
                    try:
                        file_content = file_path_obj.read_bytes()
                        file_base64 = base64.b64encode(file_content).decode('utf-8')
                        upload_files_data[file_name] = file_base64
                        logger.debug(f"已编码上传文件: {file_name} (大小: {len(file_content)} 字节)")
                    except Exception as e:
                        logger.warning(f"读取上传文件失败: {file_name} | 错误: {e}")
                        # 继续处理其他文件
                else:
                    logger.warning(f"上传文件不存在: {file_name} | 路径: {file_path_obj}")
        
        # 构建新的任务负载（包含文件内容而不是路径）
        remote_task_payload = {
            "task_id": task_id,
            "test_file_content": test_file_content,  # 发送文件内容
            "test_file_name": os.path.basename(test_file),  # 保留文件名用于日志
            "config": task_payload.get("config", {}),
            "upload_files": upload_files_data,  # 发送 base64 编码的文件内容
            "local_file_config": task_payload.get("local_file_config", {}),  # local_file_config 在 Runtime Worker 模式下保留（文件路径在 Agent 端）
        }
        
        # 如果没有指定 agent_url，从 Server 端注册表中选择
        if not self.agent_url:
            from src.ui.agents.server_agent_registry import ServerAgentRegistry
            # 使用原子操作：选择并立即标记为 busy（避免并发场景下的 race condition）
            agent = ServerAgentRegistry.select_and_mark_busy()
            if not agent:
                raise RuntimeError("没有可用的 Runtime Worker")
            agent_url = agent["url"]
            agent_name = agent["name"]
            logger.info("已选择 Agent 并标记为 busy | agent_name=%s, agent_url=%s", agent_name, agent_url)
        else:
            agent_url = self.agent_url
            agent_name = None
        
        logger.info("Remote Agent Runner 分发任务 | task_id=%s, agent_url=%s", task_id, agent_url)

        # 请求可能耗时数分钟（用例执行+关浏览器），若线上卡住多为中间代理读超时，需调大代理侧超时或直连
        request_timeout = int(os.environ.get("UI_TEST_REQUEST_TIMEOUT", "3600"))
        try:
            logger.info("正在请求 Agent /run_task（timeout=%ss，执行期间请勿关闭连接）| task_id=%s", request_timeout, task_id)
            response = requests.post(
                f"{agent_url}/run_task",
                json=remote_task_payload,
                timeout=request_timeout,
            )
            response.raise_for_status()
            result = response.json()
            logger.info("Remote Agent Runner 任务执行完成 | task_id=%s", task_id)
            # 任务成功完成后，立即将 Agent 状态标记为 idle，避免长时间依赖心跳回滚
            if agent_name:
                from src.ui.agents.server_agent_registry import ServerAgentRegistry
                ServerAgentRegistry.mark_idle(agent_name)
                logger.info("已将 Agent 状态更新为 idle | agent_name=%s", agent_name)
            if on_result_ready:
                on_result_ready(result)
            return result
        except requests.exceptions.RequestException as e:
            logger.error("Remote Agent Runner 任务执行失败 | task_id=%s, error=%s", task_id, e)
            # 任务下发失败时，回滚 Agent 状态为 idle（避免 Agent 永久 busy）
            if agent_name:
                from src.ui.agents.server_agent_registry import ServerAgentRegistry
                ServerAgentRegistry.mark_idle(agent_name)
                logger.info("已回滚 Agent 状态为 idle | agent_name=%s", agent_name)
            raise RuntimeError(f"远程 Agent 执行失败: {e}") from e

