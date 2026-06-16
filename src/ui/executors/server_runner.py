"""Server Runner 执行器：在服务器端执行（无头浏览器）"""

import logging
from typing import Any, Dict

from src.agents.ui_test_agent import UITestAgent
from .base import UIExecutionBackend

logger = logging.getLogger(__name__)


def _close_agent_sync(agent: UITestAgent, task_id: str | None = None) -> None:
    """在当前线程同步关闭 agent。Playwright 必须在创建它的同一线程中关闭，否则会报 Cannot switch to a different thread。"""
    try:
        agent.close()
    except Exception as e:
        logger.debug("关闭 agent 时异常 | task_id=%s | err=%s", task_id, e)


class ServerRunner(UIExecutionBackend):
    """服务器端执行器，在 Docker/CI/K8s 环境中运行（无头浏览器）"""
    
    def submit_task(self, task_payload: Dict[str, Any]) -> Dict[str, Any]:
        """
        在服务器端执行任务
        
        Args:
            task_payload: 任务负载，包含：
                - task_id: 任务ID
                - test_file: 测试文件路径
                - config: 配置覆盖字典（可选）
        
        Returns:
            执行结果
        """
        task_id = task_payload.get("task_id")
        test_file = task_payload.get("test_file")
        config_override = dict(task_payload.get("config") or {})
        upload_files = task_payload.get("upload_files", {})
        local_file_config = task_payload.get("local_file_config", {})
        on_result_ready = task_payload.pop("_on_result_ready", None)

        if not test_file:
            raise ValueError("test_file 不能为空")
        
        logger.info("Server Runner 开始执行任务 | task_id=%s, test_file=%s, upload_files=%d, local_files=%d", 
                   task_id, test_file, len(upload_files), len(local_file_config))
        
        # 确保使用无头模式（Server Runner 默认）
        browser_config = config_override.get("browser", {})
        if "headless" not in browser_config:
            browser_config["headless"] = True
        config_override["browser"] = browser_config
        
        # 显式传入 execution_mode（Server Runner 使用 server 模式）
        config_override["execution_mode"] = "server"
        
        # 创建 Agent 并执行（传递资源参数）
        agent = UITestAgent(
            config_override=config_override,
            task_id=task_id,
            upload_files=upload_files,
            local_file_config=local_file_config,
        )
        
        try:
            result = agent.run_test(test_file)
            logger.info("Server Runner 任务执行完成 | task_id=%s", task_id)
            if on_result_ready:
                on_result_ready(result)
            return result
        finally:
            _close_agent_sync(agent, task_id=task_id)

