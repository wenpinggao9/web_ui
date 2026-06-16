"""UI 测试任务管理器：管理异步任务状态和执行"""

from __future__ import annotations

import logging
import threading
import time
import uuid
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import Any, Dict, Optional

from src.agents.ui_test_agent import UITestAgent

logger = logging.getLogger(__name__)


class TaskStatus(str, Enum):
    """任务状态枚举"""
    SUBMITTED = "submitted"  # 已提交
    RUNNING = "running"  # 运行中
    COMPLETED = "completed"  # 已完成
    FAILED = "failed"  # 失败


class UITestTaskManager:
    """UI 测试任务管理器"""
    
    def __init__(self):
        """初始化任务管理器"""
        self._tasks: Dict[str, Dict[str, Any]] = {}
        self._lock = threading.Lock()
    
    def create_task(
        self,
        test_file_path: str,
        config_override: Optional[Dict[str, Any]] = None,
        execution_mode: Optional[str] = None,
        upload_files: Optional[Dict[str, Any]] = None,
        local_file_config: Optional[Dict[str, str]] = None,
    ) -> str:
        """
        创建新的测试任务
        
        Args:
            test_file_path: 测试用例文件路径
            config_override: 可选的配置覆盖字典，支持覆盖以下配置：
                - llm: LLM相关配置（api_key, base_url, model, temperature, max_tokens, timeout, max_retries, retry_delay）
                - browser: 浏览器配置（headless, browser_type, launch_args）
                - ui_automation: UI自动化配置（base_url, login_username, login_password）
            execution_mode: 执行模式，可选值：
                - "server": 服务器端执行（默认，无头浏览器）
                - "local_worker": 本地 Runtime Worker 执行（有头浏览器，可视化调试）
            upload_files: 上传文件映射，格式：{"file_name": Path/str(实际文件路径)}（用于 source="upload" 的资源）
            local_file_config: 本地文件配置映射，格式：{"file_name": "绝对路径"}（用于 source="local" 的资源）

        Returns:
            任务ID
        """
        # 使用精确到秒的时间戳 + 随机后缀，避免在同一秒内创建多个任务时发生 task_id 冲突
        now_str = datetime.now().strftime('%Y%m%d_%H%M%S')
        unique_suffix = uuid.uuid4().hex[:8]
        task_id = f"task_{now_str}_{unique_suffix}"
        
        with self._lock:
            self._tasks[task_id] = {
                "task_id": task_id,
                "status": TaskStatus.SUBMITTED,
                "test_file_path": test_file_path,
                "config_override": config_override or {},
                "execution_mode": execution_mode or "server",  # 默认使用 server 模式
                "upload_files": upload_files or {},
                "local_file_config": local_file_config or {},
                "created_at": datetime.now().isoformat(),
                "started_at": None,
                "completed_at": None,
                "progress": {
                    "total_cases": 0,
                    "completed_cases": 0,
                    "current_case": None,
                },
                "result": None,
                "error": None,
                "thread": None,
            }
        
        logger.info(
            "创建任务: %s | file=%s, execution_mode=%s, upload_files=%d, local_files=%d",
            task_id,
            test_file_path,
            execution_mode or "server",
            len(upload_files or {}),
            len(local_file_config or {}),
        )
        return task_id
    
    def _apply_result(self, task_id: str, result: Dict[str, Any]) -> None:
        """在 run_test 返回后立即更新任务为已完成（供执行器回调，避免被 close 阻塞）"""
        with self._lock:
            if task_id not in self._tasks:
                return
            task = self._tasks[task_id]
            task["status"] = TaskStatus.COMPLETED
            task["completed_at"] = datetime.now().isoformat()
            task["result"] = result
            task["progress"]["total_cases"] = result.get("total_cases", 0)
            task["progress"]["completed_cases"] = result.get("total_cases", 0)
            task["progress"]["current_case"] = None
        logger.info("任务执行完成: %s", task_id)

    def _cleanup_task_temp_files(
        self,
        task_id: str,
        test_file_path: Optional[str],
        upload_files: Dict[str, Any],
    ) -> None:
        """
        清理任务运行过程中产生的临时文件。

        清理策略（保守）：
        - 测试用例临时文件：仅删除文件名以 `ui_test_` 开头的文件；
        - 上传文件临时文件：仅删除位于 `upload_files_*` 目录下的文件；
        - 尝试删除空的 `upload_files_*` 临时目录。
        """
        deleted_files = 0
        deleted_dirs = 0

        # 1) 清理测试用例临时文件（run 接口创建的 ui_test_{ts}_{name}）
        if test_file_path:
            try:
                test_path = Path(test_file_path)
                if test_path.exists() and test_path.is_file() and test_path.name.startswith("ui_test_"):
                    test_path.unlink()
                    deleted_files += 1
            except Exception as e:
                logger.warning("清理测试用例临时文件失败 | task_id=%s | path=%s | err=%s", task_id, test_file_path, e)

        # 2) 清理 upload_files 临时文件（run 接口保存的 upload_files_{ts}/xxx）
        upload_parent_dirs = set()
        for _, file_path in (upload_files or {}).items():
            try:
                p = Path(file_path) if not isinstance(file_path, Path) else file_path
                if p.exists() and p.is_file() and p.parent.name.startswith("upload_files_"):
                    p.unlink()
                    deleted_files += 1
                    upload_parent_dirs.add(p.parent)
            except Exception as e:
                logger.warning("清理上传临时文件失败 | task_id=%s | path=%s | err=%s", task_id, file_path, e)

        # 3) 删除空的 upload_files_* 目录
        for d in upload_parent_dirs:
            try:
                if d.exists() and d.is_dir() and not any(d.iterdir()):
                    d.rmdir()
                    deleted_dirs += 1
            except Exception as e:
                logger.warning("清理上传临时目录失败 | task_id=%s | dir=%s | err=%s", task_id, d, e)

        with self._lock:
            if task_id in self._tasks:
                self._tasks[task_id]["temp_files_cleaned"] = True
                self._tasks[task_id]["test_file_path"] = None
                self._tasks[task_id]["upload_files"] = {}

        logger.info(
            "任务临时文件清理完成 | task_id=%s | deleted_files=%d | deleted_dirs=%d",
            task_id,
            deleted_files,
            deleted_dirs,
        )

    def report_complete(self, task_id: str, result: Dict[str, Any], agent_name: Optional[str] = None) -> bool:
        """
        由 Agent 主动回调上报任务完成（用于 Agent 在集群外、Server 在集群内时响应返程不可达的场景）。
        幂等：任务不存在或已完成时直接返回。
        """
        with self._lock:
            if task_id not in self._tasks:
                return False
        self._apply_result(task_id, result)
        if agent_name:
            from src.ui.agents.server_agent_registry import ServerAgentRegistry
            ServerAgentRegistry.mark_idle(agent_name)
            logger.info("任务完成回调已处理并已将 Agent 标记为 idle | task_id=%s, agent_name=%s", task_id, agent_name)
        else:
            logger.info("任务完成回调已处理 | task_id=%s", task_id)
        return True

    def start_task(self, task_id: str) -> None:
        """
        在后台线程中启动任务
        
        Args:
            task_id: 任务ID
        """
        with self._lock:
            if task_id not in self._tasks:
                raise ValueError(f"任务不存在: {task_id}")
            
            task = self._tasks[task_id]
            if task["status"] != TaskStatus.SUBMITTED:
                raise ValueError(f"任务状态不正确: {task['status']}")
            
            task["status"] = TaskStatus.RUNNING
            task["started_at"] = datetime.now().isoformat()
            
            # 创建后台线程执行任务
            thread = threading.Thread(
                target=self._execute_task,
                args=(task_id,),
                daemon=True
            )
            thread.start()
            task["thread"] = thread
        
        logger.info("任务已启动: %s", task_id)
    
    def _execute_task(self, task_id: str) -> None:
        """
        在后台线程中执行测试任务
        
        Args:
            task_id: 任务ID
        """
        test_file_path: Optional[str] = None
        upload_files: Dict[str, Any] = {}
        try:
            with self._lock:
                task = self._tasks[task_id]
                test_file_path = task["test_file_path"]
                config_override = task["config_override"]
                execution_mode = task.get("execution_mode", "server")  # 默认使用 server 模式
                upload_files = task.get("upload_files", {})
                local_file_config = task.get("local_file_config", {})

            logger.info(
                "开始执行任务: %s | execution_mode=%s, upload_files=%d, local_files=%d",
                task_id,
                execution_mode,
                len(upload_files),
                len(local_file_config),
            )
            
            # 使用执行路由选择执行器
            from src.ui.executors.execution_router import ExecutionRouter
            
            # 构建任务对象（包含 execution_mode 和资源参数）
            payload = {
                "task_id": task_id,
                "test_file": test_file_path,
                "config": config_override,
                "upload_files": upload_files,
                "local_file_config": local_file_config,
            }
            # 回调：run_test 返回后立即更新状态，避免被 close 阻塞导致状态一直是 running
            payload["_on_result_ready"] = lambda r: self._apply_result(task_id, r)
            task_obj = {"execution_mode": execution_mode, "payload": payload}

            # 选择执行器并执行。正常情况下，执行器内部会通过回调立即更新状态；
            # 这里增加一个兜底：如果提交完成后状态仍然是 running，则在此处主动更新。
            executor = ExecutionRouter.select(task_obj)
            result = executor.submit_task(payload)

            # 兜底：如果回调因为任何原因没有被触发，确保任务不会永远停在 running
            with self._lock:
                if task_id in self._tasks and self._tasks[task_id]["status"] == TaskStatus.RUNNING:
                    self._apply_result(task_id, result)
            
        except Exception as e:
            logger.error("任务执行失败: %s | error=%s", task_id, e, exc_info=True)
            
            with self._lock:
                if task_id in self._tasks:
                    task = self._tasks[task_id]
                    task["status"] = TaskStatus.FAILED
                    task["completed_at"] = datetime.now().isoformat()
                    task["error"] = str(e)
        finally:
            # 无论成功或失败，都尝试清理本次任务创建的临时文件
            self._cleanup_task_temp_files(task_id, test_file_path, upload_files)
    
    def get_task_status(self, task_id: str) -> Optional[Dict[str, Any]]:
        """
        获取任务状态
        
        Args:
            task_id: 任务ID
        
        Returns:
            任务状态信息，如果任务不存在返回 None
        """
        with self._lock:
            if task_id not in self._tasks:
                return None
            
            task = self._tasks[task_id].copy()
            task.pop("thread", None)
            # 深拷贝嵌套可变对象，防止外部修改内部状态
            for key in ("progress", "result", "config_override", "upload_files", "local_file_config"):
                if key in task and isinstance(task[key], dict):
                    task[key] = task[key].copy()
                elif key in task and isinstance(task[key], list):
                    task[key] = list(task[key])
            return task
    
    def get_task_result(self, task_id: str) -> Optional[Dict[str, Any]]:
        """
        获取任务结果
        
        Args:
            task_id: 任务ID
        
        Returns:
            任务结果，如果任务不存在或未完成返回 None
        """
        with self._lock:
            if task_id not in self._tasks:
                return None
            
            task = self._tasks[task_id]
            if task["status"] not in [TaskStatus.COMPLETED, TaskStatus.FAILED]:
                return None
            
            return {
                "task_id": task_id,
                "status": task["status"],
                "result": task["result"],
                "error": task.get("error"),
                "created_at": task["created_at"],
                "started_at": task["started_at"],
                "completed_at": task["completed_at"],
                "temp_files_cleaned": task.get("temp_files_cleaned", False),
            }
    
    def update_progress(self, task_id: str, total_cases: int, completed_cases: int, current_case: Optional[str] = None) -> None:
        """
        更新任务进度（由 Agent 调用）
        
        Args:
            task_id: 任务ID
            total_cases: 总用例数
            completed_cases: 已完成用例数
            current_case: 当前执行的用例
        """
        with self._lock:
            if task_id in self._tasks:
                task = self._tasks[task_id]
                task["progress"]["total_cases"] = total_cases
                task["progress"]["completed_cases"] = completed_cases
                task["progress"]["current_case"] = current_case
    
    def list_tasks(self, status: Optional[TaskStatus] = None) -> list[Dict[str, Any]]:
        """
        列出所有任务
        
        Args:
            status: 可选的状态过滤
        
        Returns:
            任务列表
        """
        with self._lock:
            tasks = []
            for task in self._tasks.values():
                if status is None or task["status"] == status:
                    task_copy = task.copy()
                    task_copy.pop("thread", None)
                    tasks.append(task_copy)
            return tasks


# 全局任务管理器实例（每进程一个，状态不跨进程共享）
_task_manager: Optional[UITestTaskManager] = None
_manager_lock = threading.Lock()


def get_task_manager() -> UITestTaskManager:
    """
    获取全局任务管理器实例。
    注意：状态保存在当前进程内存中。多副本/多 worker 部署时，创建任务与查询任务、
    Agent 心跳可能落在不同实例，导致状态不一致；local_worker 模式建议 replicaCount=1 或使用共享存储。
    详见 docs/ui_test_run_local_worker_flow.md。
    """
    global _task_manager
    if _task_manager is None:
        with _manager_lock:
            if _task_manager is None:
                _task_manager = UITestTaskManager()
    return _task_manager

