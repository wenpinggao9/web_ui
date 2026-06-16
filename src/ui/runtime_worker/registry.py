"""Agent 注册与心跳管理"""

import logging
import threading
import time
from urllib.parse import urlparse, urlunparse
from typing import Dict, List, Optional

import requests

logger = logging.getLogger(__name__)


def _replace_localhost_with_loopback(url: str) -> str:
    """将 URL 中的 localhost 统一替换为 127.0.0.1。"""
    parsed = urlparse(url)
    if parsed.hostname != "localhost":
        return url

    # 兼容包含用户名、密码、端口的 netloc
    auth = ""
    if parsed.username:
        auth = parsed.username
        if parsed.password:
            auth = f"{auth}:{parsed.password}"
        auth = f"{auth}@"
    port = f":{parsed.port}" if parsed.port else ""
    new_netloc = f"{auth}127.0.0.1{port}"
    return urlunparse(parsed._replace(netloc=new_netloc))


class AgentRegistry:
    """Agent 注册表，管理 Agent 注册和心跳"""
    
    _agents: Dict[str, Dict] = {}  # agent_name -> agent_info
    _lock = threading.Lock()
    _config = None
    _heartbeat_thread: Optional[threading.Thread] = None
    
    @classmethod
    def register(cls, agent_name: str, server_url: str, token: str, agent_url: Optional[str] = None) -> None:
        """
        注册 Agent 到 Server
        
        Args:
            agent_name: Agent 名称
            server_url: Server API URL
            token: 认证 Token
            agent_url: Agent 的 URL（用于 Server 回调，如果为 None 则自动检测）
        """
        from .config import AgentConfig
        
        cls._config = AgentConfig(
            agent_name=agent_name,
            server_url=server_url,
            token=token,
            agent_url=agent_url,
        )
        
        with cls._lock:
            cls._agents[agent_name] = {
                "name": agent_name,
                "server_url": server_url,
                "agent_url": agent_url,
                "status": "idle",
                "last_heartbeat": time.time(),
            }
        
        # 启动心跳线程
        if cls._heartbeat_thread is None or not cls._heartbeat_thread.is_alive():
            cls._heartbeat_thread = threading.Thread(target=cls._heartbeat_loop, daemon=True)
            cls._heartbeat_thread.start()
            logger.info("心跳线程已启动")
        
        logger.info("Agent 已注册: %s", agent_name)
    
    @classmethod
    def _heartbeat_loop(cls) -> None:
        """心跳循环"""
        while True:
            try:
                if cls._config:
                    cls._send_heartbeat()
                time.sleep(cls._config.heartbeat_interval if cls._config else 5)
            except Exception as e:
                logger.warning("心跳发送失败: %s", e)
                time.sleep(5)
    
    @classmethod
    def _send_heartbeat(cls) -> None:
        """发送心跳到 Server"""
        if not cls._config:
            return
        
        # 获取当前 Agent 状态（从 TaskExecutor）
        from .executor import TaskExecutor
        current_status = TaskExecutor.get_status()
        
        heartbeat_url = f"{cls._config.server_url}/api/v1/agent/heartbeat"
        try:
            response = requests.post(
                heartbeat_url,
                json={
                    "agent_name": cls._config.agent_name,
                    "agent_url": cls._config.agent_url,
                    "status": current_status,  # 上报当前实际状态
                },
                headers={"Authorization": f"Bearer {cls._config.token}"},
                timeout=5,
            )
            response.raise_for_status()
            
            with cls._lock:
                if cls._config.agent_name in cls._agents:
                    cls._agents[cls._config.agent_name]["last_heartbeat"] = time.time()
            
            logger.debug("心跳发送成功: %s, status=%s", cls._config.agent_name, current_status)
        except requests.exceptions.RequestException as e:
            # 某些环境下 localhost 可能无法解析，自动降级到 127.0.0.1 重试一次
            fallback_server_url = _replace_localhost_with_loopback(cls._config.server_url)
            if fallback_server_url != cls._config.server_url:
                fallback_heartbeat_url = f"{fallback_server_url}/api/v1/agent/heartbeat"
                try:
                    response = requests.post(
                        fallback_heartbeat_url,
                        json={
                            "agent_name": cls._config.agent_name,
                            "agent_url": cls._config.agent_url,
                            "status": current_status,
                        },
                        headers={"Authorization": f"Bearer {cls._config.token}"},
                        timeout=5,
                    )
                    response.raise_for_status()

                    cls._config.server_url = fallback_server_url
                    with cls._lock:
                        if cls._config.agent_name in cls._agents:
                            cls._agents[cls._config.agent_name]["server_url"] = fallback_server_url
                            cls._agents[cls._config.agent_name]["last_heartbeat"] = time.time()
                    logger.warning(
                        "检测到 localhost 解析异常，已自动切换心跳地址到 %s",
                        fallback_server_url,
                    )
                    return
                except requests.exceptions.RequestException:
                    pass
            logger.warning("心跳发送失败: %s", e)
    
    @classmethod
    def select_idle_agent(cls) -> Optional[str]:
        """
        选择一个空闲的 Agent
        
        Returns:
            Agent URL，如果没有可用 Agent 则返回 None
        """
        with cls._lock:
            for agent_info in cls._agents.values():
                if agent_info["status"] == "idle":
                    return agent_info.get("agent_url")
        return None
    
    @classmethod
    def get_agent_url(cls, agent_name: str) -> Optional[str]:
        """
        获取指定 Agent 的 URL
        
        Args:
            agent_name: Agent 名称
        
        Returns:
            Agent URL，如果不存在则返回 None
        """
        with cls._lock:
            if agent_name in cls._agents:
                return cls._agents[agent_name].get("agent_url")
        return None
    
    @classmethod
    def list_agents(cls) -> List[Dict]:
        """
        列出所有已注册的 Agent
        
        Returns:
            Agent 列表
        """
        with cls._lock:
            return list(cls._agents.values())

