"""执行路由：根据任务配置选择执行器"""

import logging
from typing import Any, Dict

from .base import UIExecutionBackend
from .remote_agent_runner import RemoteAgentRunner
from .server_runner import ServerRunner

logger = logging.getLogger(__name__)


class ExecutionRouter:
    """执行路由，根据任务配置选择执行器"""
    
    @staticmethod
    def select(task: Any) -> UIExecutionBackend:
        """
        根据任务配置选择执行器
        
        Args:
            task: 任务对象或字典，需要包含 execution_mode 属性或键
        
        Returns:
            执行器实例
        """
        # 支持任务对象或字典
        if isinstance(task, dict):
            execution_mode = task.get("execution_mode")
            payload = task
        else:
            execution_mode = getattr(task, "execution_mode", None)
            payload = getattr(task, "payload", task) if hasattr(task, "payload") else task
        
        # 如果明确指定了 local_worker 模式，使用 Remote Agent Runner
        if execution_mode == "local_worker":
            logger.info("选择 Remote Agent Runner（local_worker 模式）")
            # 检查是否有指定的 agent_url
            agent_url = None
            if isinstance(payload, dict):
                agent_url = payload.get("agent_url")
            return RemoteAgentRunner(agent_url=agent_url)
        
        # 默认使用 Server Runner
        logger.info("选择 Server Runner（默认模式）")
        return ServerRunner()

