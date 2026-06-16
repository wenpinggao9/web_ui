"""Server 端 Agent 注册表：维护 Agent 状态和心跳"""

import logging
import threading
import time
from typing import Dict, List, Optional

logger = logging.getLogger(__name__)


class ServerAgentRegistry:
    """Server 端 Agent 注册表，维护所有已注册的 Runtime Worker"""
    
    _agents: Dict[str, Dict] = {}  # agent_name -> agent_info
    _lock = threading.Lock()
    HEARTBEAT_TIMEOUT = 15  # 心跳超时时间（秒）
    
    @classmethod
    def upsert_agent(cls, agent_name: str, agent_url: Optional[str], status: str = "idle") -> None:
        """
        注册或更新 Agent 信息
        
        Args:
            agent_name: Agent 名称
            agent_url: Agent 的 URL
            status: Agent 状态（idle/busy）
        """
        with cls._lock:
            cls._agents[agent_name] = {
                "name": agent_name,
                "url": agent_url,
                "status": status,
                "last_heartbeat": time.time(),
            }
        logger.info("Agent 已注册/更新 | name=%s, url=%s, status=%s", agent_name, agent_url, status)
    
    @classmethod
    def mark_busy(cls, agent_name: str) -> None:
        """
        标记 Agent 为 busy 状态
        
        Args:
            agent_name: Agent 名称
        """
        with cls._lock:
            if agent_name in cls._agents:
                cls._agents[agent_name]["status"] = "busy"
                logger.info("Agent 状态已更新为 busy | name=%s", agent_name)
    
    @classmethod
    def mark_idle(cls, agent_name: str) -> None:
        """
        标记 Agent 为 idle 状态
        
        Args:
            agent_name: Agent 名称
        """
        with cls._lock:
            if agent_name in cls._agents:
                cls._agents[agent_name]["status"] = "idle"
                logger.info("Agent 状态已更新为 idle | name=%s", agent_name)
    
    @classmethod
    def remove_expired_agents(cls) -> List[str]:
        """
        移除心跳超时的 Agent
        
        Returns:
            被移除的 Agent 名称列表
        """
        now = time.time()
        expired_names = []
        
        with cls._lock:
            expired = [
                name for name, agent in cls._agents.items()
                if now - agent["last_heartbeat"] > cls.HEARTBEAT_TIMEOUT
            ]
            for name in expired:
                cls._agents.pop(name, None)
                expired_names.append(name)
        
        if expired_names:
            logger.warning("移除心跳超时的 Agent | names=%s", expired_names)
        
        return expired_names
    
    @classmethod
    def select_idle_agent(cls) -> Optional[Dict]:
        """
        选择一个空闲的 Agent
        
        Returns:
            Agent 信息字典（包含 name, url, status），如果没有可用 Agent 则返回 None
        """
        # 先清理超时的 Agent
        cls.remove_expired_agents()
        
        with cls._lock:
            for agent in cls._agents.values():
                if agent["status"] == "idle":
                    return agent.copy()
        return None
    
    @classmethod
    def select_and_mark_busy(cls) -> Optional[Dict]:
        """
        原子操作：选择一个空闲的 Agent 并立即标记为 busy
        
        这个操作是原子的，避免并发场景下同一个 Agent 被多个任务选中
        
        Returns:
            Agent 信息字典（包含 name, url, status），如果没有可用 Agent 则返回 None
        """
        # 先清理超时的 Agent
        cls.remove_expired_agents()
        
        with cls._lock:
            for agent in cls._agents.values():
                if agent["status"] == "idle":
                    # 原子操作：选择并立即标记为 busy
                    agent["status"] = "busy"
                    logger.info("原子操作：选择并标记 Agent 为 busy | name=%s", agent["name"])
                    return agent.copy()
        return None
    
    @classmethod
    def get_agent(cls, agent_name: str) -> Optional[Dict]:
        """
        获取指定 Agent 的信息
        
        Args:
            agent_name: Agent 名称
        
        Returns:
            Agent 信息字典，如果不存在则返回 None
        """
        with cls._lock:
            if agent_name in cls._agents:
                return cls._agents[agent_name].copy()
        return None
    
    @classmethod
    def list_agents(cls) -> List[Dict]:
        """
        列出所有已注册的 Agent
        
        Returns:
            Agent 列表
        """
        cls.remove_expired_agents()
        with cls._lock:
            return [agent.copy() for agent in cls._agents.values()]

