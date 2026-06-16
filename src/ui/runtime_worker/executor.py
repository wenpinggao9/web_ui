"""任务执行器：调用 UITestAgent 执行任务"""

import logging
import os
import tempfile
import threading
from pathlib import Path
from typing import Any, Dict

from src.agents.ui_test_agent import UITestAgent

logger = logging.getLogger(__name__)

def _close_agent_sync(agent: UITestAgent, task_id: str | None = None) -> None:
    """在当前线程同步关闭 agent。Playwright 必须在创建它的同一线程中关闭，否则会报 Cannot switch to a different thread。"""
    try:
        agent.close()
    except Exception as e:
        logger.debug("关闭 agent 时异常 | task_id=%s | err=%s", task_id, e)


class TaskExecutor:
    """任务执行器，调用 UITestAgent 执行任务（有头浏览器模式）"""
    
    _current_status = "idle"  # Agent 当前状态（idle/busy）
    _status_lock = threading.Lock()
    
    @classmethod
    def get_status(cls) -> str:
        """获取当前状态"""
        with cls._status_lock:
            return cls._current_status
    
    @classmethod
    def set_status(cls, status: str) -> None:
        """设置当前状态"""
        with cls._status_lock:
            cls._current_status = status
            logger.info("Agent 状态已更新 | status=%s", status)
    
    @staticmethod
    def submit_task(task_payload: Dict[str, Any]) -> Dict[str, Any]:
        """
        执行任务
        
        Args:
            task_payload: 任务负载，包含：
                - task_id: 任务ID
                - test_file_content: 测试文件内容（如果提供，优先使用）
                - test_file: 测试文件路径（如果 test_file_content 未提供）
                - test_file_name: 测试文件名（用于临时文件命名）
                - config: 配置覆盖字典
        
        Returns:
            执行结果
        """
        task_id = task_payload.get("task_id")
        test_file_content = task_payload.get("test_file_content")
        test_file = task_payload.get("test_file")
        test_file_name = task_payload.get("test_file_name", "test_case.md")
        config_override = dict(task_payload.get("config") or {})
        upload_files_data = task_payload.get("upload_files", {})  # base64 编码的文件内容
        local_file_config = task_payload.get("local_file_config", {})
        
        # 解码上传的文件（从 base64 还原为文件）
        upload_files = {}
        if upload_files_data:
            import base64
            for file_name, file_base64 in upload_files_data.items():
                try:
                    file_content = base64.b64decode(file_base64)
                    # 将文件写入临时目录
                    temp_dir = tempfile.gettempdir()
                    upload_temp_dir = os.path.join(temp_dir, f"upload_files_{task_id}")
                    os.makedirs(upload_temp_dir, exist_ok=True)
                    temp_file_path = os.path.join(upload_temp_dir, file_name)
                    with open(temp_file_path, "wb") as f:
                        f.write(file_content)
                    upload_files[file_name] = Path(temp_file_path)
                    logger.info("已解码上传文件: %s -> %s (大小: %d 字节)", file_name, temp_file_path, len(file_content))
                except Exception as e:
                    logger.error(f"解码上传文件失败: {file_name} | 错误: {e}")
                    # 继续处理其他文件
        
        # 优先使用文件内容，如果没有则使用文件路径
        if test_file_content:
            # 将文件内容写入临时文件
            temp_dir = tempfile.gettempdir()
            temp_file_path = os.path.join(temp_dir, f"ui_test_{task_id}_{test_file_name}")
            
            try:
                with open(temp_file_path, "w", encoding="utf-8") as f:
                    f.write(test_file_content)
                logger.info("已将测试文件内容写入临时文件 | temp_file=%s", temp_file_path)
                test_file = temp_file_path
            except Exception as e:
                raise RuntimeError(f"写入临时文件失败: {e}") from e
        elif not test_file:
            raise ValueError("test_file 或 test_file_content 必须提供其一")
        
        # 切换状态为 busy
        TaskExecutor.set_status("busy")
        
        try:
            logger.info("Runtime Worker 开始执行任务 | task_id=%s, test_file=%s, upload_files=%d, local_files=%d", 
                       task_id, test_file, len(upload_files), len(local_file_config))
            
            # 确保使用有头模式（Runtime Worker 默认）
            browser_config = config_override.get("browser", {})
            browser_config["headless"] = False
            config_override["browser"] = browser_config
            
            # 显式传入 execution_mode（Runtime Worker 使用 local_worker 模式）
            config_override["execution_mode"] = "local_worker"
            
            # 创建 Agent 并执行（传递资源参数）
            agent = UITestAgent(
                config_override=config_override,
                task_id=task_id,
                upload_files=upload_files,
                local_file_config=local_file_config,
            )
            
            try:
                result = agent.run_test(test_file)
                logger.info("Runtime Worker 任务执行完成 | task_id=%s", task_id)
                return result
            finally:
                _close_agent_sync(agent, task_id=task_id)
        finally:
            # 清理临时文件（如果使用了文件内容）
            if test_file_content and os.path.exists(test_file):
                try:
                    os.unlink(test_file)
                    logger.debug("已清理临时文件 | temp_file=%s", test_file)
                except Exception as e:
                    logger.warning("清理临时文件失败: %s", e)
            
            # 任务完成（成功或失败）后切换回 idle
            TaskExecutor.set_status("idle")

