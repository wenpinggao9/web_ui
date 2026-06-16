"""执行器抽象基类"""

from abc import ABC, abstractmethod
from typing import Any, Dict


class UIExecutionBackend(ABC):
    """UI 执行后端抽象基类"""
    
    @abstractmethod
    def submit_task(self, task_payload: Dict[str, Any]) -> Dict[str, Any]:
        """
        提交任务执行
        
        Args:
            task_payload: 任务负载，包含：
                - task_id: 任务ID
                - test_file: 测试文件路径
                - config: 配置覆盖字典
        
        Returns:
            执行结果字典
        """
        pass

