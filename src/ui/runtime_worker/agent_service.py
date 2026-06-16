"""Agent 服务：HTTP/WebSocket 服务，接收 Server 下发的任务"""

import logging
from typing import Any, Dict

from flask import Flask, jsonify, request

from .executor import TaskExecutor

logger = logging.getLogger(__name__)


class AgentService:
    """Agent 服务，提供 HTTP 接口接收任务"""
    
    def __init__(self, host: str = "0.0.0.0", port: int = 5000):
        """
        初始化 Agent 服务
        
        Args:
            host: 监听地址
            port: 监听端口
        """
        self.app = Flask(__name__)
        self.host = host
        self.port = port
        self._setup_routes()
    
    def _setup_routes(self) -> None:
        """设置路由"""
        
        @self.app.route("/health", methods=["GET"])
        def health():
            """健康检查"""
            return jsonify({"status": "ok"})
        
        @self.app.route("/run_task", methods=["POST"])
        def run_task():
            """执行任务"""
            try:
                task_payload = request.json
                if not task_payload:
                    return jsonify({"error": "任务负载不能为空"}), 400
                
                logger.info("收到任务请求 | task_id=%s", task_payload.get("task_id"))
                
                result = TaskExecutor.submit_task(task_payload)
                
                logger.info("任务执行完成 | task_id=%s", task_payload.get("task_id"))
                return jsonify(result)
            except Exception as e:
                logger.error("任务执行失败: %s", e, exc_info=True)
                return jsonify({"error": str(e)}), 500
    
    def start(self) -> None:
        """启动服务"""
        logger.info("启动 Runtime Worker 服务 | host=%s, port=%d", self.host, self.port)
        self.app.run(host=self.host, port=self.port, debug=False)

