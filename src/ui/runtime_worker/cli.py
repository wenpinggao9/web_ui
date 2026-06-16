"""Runtime Worker 命令行入口"""

import argparse
import logging
import sys
from pathlib import Path
from urllib.parse import urlparse

# 添加项目根目录到路径
project_root = Path(__file__).parent.parent.parent.parent
sys.path.insert(0, str(project_root))

from src.ui.runtime_worker.agent_service import AgentService
from src.ui.runtime_worker.registry import AgentRegistry

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s - %(message)s"
)
logger = logging.getLogger(__name__)


def _find_available_port(start_port: int, host: str = "0.0.0.0", max_tries: int = 50) -> int:
    """
    从 start_port 开始查找可用端口。
    """
    import socket

    for port in range(start_port, start_port + max_tries):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                sock.bind((host, port))
                return port
            except OSError:
                continue
    raise RuntimeError(f"无法找到可用端口，起始端口: {start_port}，尝试次数: {max_tries}")


def main():
    """主函数"""
    parser = argparse.ArgumentParser(description="Runtime Worker - 本地可视化调试 Agent")
    parser.add_argument(
        "--server",
        required=True,
        help="Server API URL（例如: http://server:8000）"
    )
    parser.add_argument(
        "--token",
        required=True,
        help="认证 Token"
    )
    parser.add_argument(
        "--name",
        required=True,
        help="Agent 名称（例如: my-macbook）"
    )
    parser.add_argument(
        "--agent-url",
        help="Agent 的 URL（用于 Server 回调，如果为 None 则自动检测）"
    )
    parser.add_argument(
        "--host",
        default="0.0.0.0",
        help="监听地址（默认: 0.0.0.0）"
    )
    parser.add_argument(
        "--port",
        type=int,
        default=5000,
        help="监听端口（默认: 5000）"
    )
    
    args = parser.parse_args()
    
    requested_port = args.port
    actual_port = _find_available_port(requested_port, host=args.host)
    if actual_port != requested_port:
        logger.warning(
            "端口 %d 已被占用，自动切换到可用端口 %d",
            requested_port,
            actual_port,
        )

    # 如果没有指定 agent_url，尝试自动检测
    agent_url = args.agent_url
    if not agent_url:
        server_host = (urlparse(args.server).hostname or "").lower()
        # 当 Server 就在本机时，优先注册 127.0.0.1，避免走内网 IP 导致回环超时。
        if server_host in {"localhost", "127.0.0.1", "::1"}:
            agent_url = f"http://127.0.0.1:{actual_port}"
            logger.info("检测到本地 Server，使用本机 Agent URL: %s", agent_url)
        else:
            # 自动检测：获取本机的非 localhost IP 地址
            try:
                import socket
                # 创建一个 UDP socket 来获取本机 IP（不实际连接）
                s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                # 连接到外部地址（不实际发送数据）
                s.connect(("8.8.8.8", 80))
                local_ip = s.getsockname()[0]
                s.close()
                agent_url = f"http://{local_ip}:{actual_port}"
                logger.info("自动检测 Agent URL: %s", agent_url)
            except Exception as e:
                # 如果自动检测失败，使用 localhost（可能无法被 Server 访问）
                logger.warning("自动检测 IP 失败: %s，使用 localhost（可能无法被 Server 访问）", e)
                agent_url = f"http://localhost:{actual_port}"
                logger.warning("⚠️  建议使用 --agent-url 手动指定 Agent URL，例如: --agent-url http://192.168.1.100:5000")
    
    # 注册 Agent
    AgentRegistry.register(
        agent_name=args.name,
        server_url=args.server,
        token=args.token,
        agent_url=agent_url,
    )
    
    # 启动服务
    service = AgentService(host=args.host, port=actual_port)
    try:
        service.start()
    except KeyboardInterrupt:
        logger.info("服务已停止")


if __name__ == "__main__":
    main()

