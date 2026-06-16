"""Runtime Worker 配置"""

from typing import Optional


class AgentConfig:
    """Agent 配置"""
    
    def __init__(
        self,
        agent_name: str,
        server_url: str,
        token: str,
        agent_url: Optional[str] = None,
        heartbeat_interval: int = 5,
    ):
        """
        初始化配置
        
        Args:
            agent_name: Agent 名称
            server_url: Server API URL
            token: 认证 Token
            agent_url: Agent 的 URL（用于 Server 回调，如果为 None 则自动检测）
            heartbeat_interval: 心跳间隔（秒）
        """
        self.agent_name = agent_name
        self.server_url = server_url.rstrip("/")
        self.token = token
        self.agent_url = agent_url
        self.heartbeat_interval = heartbeat_interval

