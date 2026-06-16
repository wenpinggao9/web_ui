"""
PRD 预审 Agent 的轻量级 LLM 适配器。

当前对接 OpenAI / Qwen 兼容的 chat/completions 接口，使用 httpx 直接调用，
避免第三方 SDK 在代理参数上的兼容问题。
"""

from __future__ import annotations

import base64
import logging
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

import httpx

from src.utils.config import load_settings, resolve_config_value, resolve_env_or_value

logger = logging.getLogger(__name__)


def resolve_thinking_payload(
    *cfg_blocks: Optional[Dict[str, Any]],
) -> Optional[Dict[str, Any]]:
    """
    从若干配置块中解析 chat/completions 请求体中的 thinking 字段（如部分网关要求关闭思考链）。
    优先级：靠前传入的配置块优先（通常先传场景专用 llm 段，再传 format）。
    """
    for cfg in cfg_blocks:
        if not cfg:
            continue
        raw = cfg.get("thinking")
        if isinstance(raw, dict) and raw:
            return dict(raw)
    return None


class LLMAdapter:
    """HTTP 方式的聊天式文本生成封装。"""

    def __init__(
        self,
        api_key: Optional[str],
        base_url: Optional[str],
        model: Optional[str],
        temperature: float = 0.2,
        max_tokens: int = 4096,
        timeout: float = 300.0,
        max_retries: int = 3,
        retry_delay: float = 2.0,
        thinking: Optional[Dict[str, Any]] = None,
        observability_callback: Optional[Callable] = None,
    ) -> None:
        """
        初始化 LLM 适配器
        :param api_key: 模型 API Key
        :param base_url: 模型服务地址（OpenAI / Qwen 兼容）
        :param model: 模型名称
        :param temperature: 生成文本随机性
        :param max_tokens: 最大生成长度
        :param timeout: 请求超时（秒）
        :param max_retries: 最大重试次数
        :param retry_delay: 重试延迟（秒）
        :param thinking: 可选；非空时写入请求 JSON 的 thinking 字段（由 settings 配置）
        :param observability_callback: 可选；每次 chat 返回前调用 callback(prompt, system_prompt, result, model, latency_ms)
        """
        if not api_key or not base_url or not model:
            raise ValueError("LLMAdapter: 缺少必需的 LLM 配置 (api_key/base_url/model)")
        self.api_key = api_key
        self.base_url = base_url
        self.model = model
        self.temperature = temperature
        self.max_tokens = max_tokens
        self.timeout = timeout
        self.max_retries = max_retries
        self.retry_delay = retry_delay
        self.thinking = thinking if isinstance(thinking, dict) and thinking else None
        self._obs_cb = observability_callback

    def chat(self, prompt: str, system_prompt: Optional[str] = None) -> str:
        """
        发送用户 prompt，并返回模型生成的文本内容。
        支持自动重试机制，处理连接超时等网络错误。

        :param prompt: 用户输入文本
        :param system_prompt: 系统级提示（可选）
        :return: 模型生成的文本
        """
        logger.info("LLMAdapter: 调用模型 %s (base_url=%s)", self.model, self.base_url)
        headers = {"Authorization": f"Bearer {self.api_key}"}
        payload = {
            "model": self.model,
            "messages": [{"role": "system", "content": system_prompt or ""}, {"role": "user", "content": prompt}],
            "temperature": self.temperature,
            "max_tokens": self.max_tokens,
        }
        if self.thinking is not None:
            payload["thinking"] = self.thinking

        # 使用 httpx.Timeout 分别设置连接超时和读取超时
        # connect: 连接超时，read: 读取超时，write: 写入超时，pool: 连接池超时
        timeout_config = httpx.Timeout(
            connect=30.0,  # 连接超时 30 秒
            read=self.timeout,  # 读取超时使用配置值
            write=30.0,  # 写入超时 30 秒
            pool=30.0,  # 连接池超时 30 秒
        )

        last_exception = None
        t0 = time.monotonic()
        for attempt in range(self.max_retries):
            try:
                if attempt > 0:
                    wait_time = self.retry_delay * attempt  # 指数退避
                    logger.warning(
                        "LLMAdapter: 重试连接 (尝试 %d/%d)，等待 %.1f 秒后重试...",
                        attempt + 1,
                        self.max_retries,
                        wait_time,
                    )
                    time.sleep(wait_time)

                resp = httpx.post(self.base_url, json=payload, headers=headers, timeout=timeout_config)
                resp.raise_for_status()
                data = resp.json()
                choices = data.get("choices") or []
                if not choices:
                    raise ValueError(f"LLMAdapter: 模型返回为空或无 choices，resp={data}")

                # OpenAI / Qwen 兼容格式
                message = choices[0].get("message") or {}
                content = message.get("content") or ""
                if isinstance(content, list):
                    # 某些实现会返回分块列表
                    content = "".join(part.get("text", "") if isinstance(part, dict) else str(part) for part in content)
                result = str(content).strip()
                logger.info("LLMAdapter: 响应长度 %d", len(result))
                if not result:
                    raise ValueError("LLMAdapter: 模型返回空内容")

                # 可观测性回调
                latency_ms = (time.monotonic() - t0) * 1000
                if self._obs_cb:
                    try:
                        self._obs_cb(prompt, system_prompt or "", result, self.model, latency_ms)
                    except Exception as cb_err:
                        logger.warning("observability_callback 异常: %s", cb_err)

                return result

            except (
                httpx.ConnectTimeout,
                httpx.ConnectError,
                httpx.ReadTimeout,
                httpx.RemoteProtocolError,
                httpx.ReadError,
            ) as e:
                last_exception = e
                error_type = type(e).__name__
                logger.warning(
                    "LLMAdapter: %s (尝试 %d/%d): %s",
                    error_type,
                    attempt + 1,
                    self.max_retries,
                    str(e),
                )
                if attempt == self.max_retries - 1:
                    logger.error(
                        "LLMAdapter: 连接失败，已重试 %d 次。base_url=%s, error=%s",
                        self.max_retries,
                        self.base_url,
                        str(e),
                    )
                    raise ConnectionError(
                        f"LLMAdapter: 无法连接到模型服务 (base_url={self.base_url})，"
                        f"已重试 {self.max_retries} 次: {str(e)}"
                    ) from e
                continue

            except httpx.HTTPStatusError as e:
                # HTTP 状态错误不重试
                logger.error("LLMAdapter: HTTP 错误 %d: %s", e.response.status_code, str(e))
                raise ValueError(f"LLMAdapter: HTTP 错误 {e.response.status_code}: {str(e)}") from e

            except Exception as e:
                # 其他错误不重试
                logger.error("LLMAdapter: 未知错误: %s", str(e))
                raise

        # 如果所有重试都失败了
        if last_exception:
            raise ConnectionError(
                f"LLMAdapter: 连接失败，已重试 {self.max_retries} 次: {str(last_exception)}"
            ) from last_exception
        raise RuntimeError("LLMAdapter: 未知错误，重试失败")

    def chat_with_images(
        self,
        user_text: str,
        images: List[Tuple[bytes, str]],
        system_prompt: Optional[str] = None,
    ) -> str:
        """
        多模态对话：在 user 消息中携带若干张图片（OpenAI/Qwen 兼容格式）。

        images: (raw_bytes, mime_type)，mime 如 image/png、image/jpeg。
        """
        if not images:
            return self.chat(user_text, system_prompt=system_prompt)

        logger.info(
            "LLMAdapter: 多模态调用 model=%s images=%d base_url=%s",
            self.model,
            len(images),
            self.base_url,
        )
        content: List[dict] = [{"type": "text", "text": user_text}]
        for raw, mime in images:
            if not raw or not mime:
                continue
            b64 = base64.b64encode(raw).decode("ascii")
            url = f"data:{mime};base64,{b64}"
            content.append({"type": "image_url", "image_url": {"url": url}})

        headers = {"Authorization": f"Bearer {self.api_key}"}
        payload = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system_prompt or ""},
                {"role": "user", "content": content},
            ],
            "temperature": self.temperature,
            "max_tokens": self.max_tokens,
        }
        if self.thinking is not None:
            payload["thinking"] = self.thinking

        timeout_config = httpx.Timeout(
            connect=30.0,
            read=self.timeout,
            write=120.0,
            pool=30.0,
        )

        last_exception = None
        t0 = time.monotonic()
        for attempt in range(self.max_retries):
            try:
                if attempt > 0:
                    wait_time = self.retry_delay * attempt
                    logger.warning(
                        "LLMAdapter: 多模态重试 (尝试 %d/%d)，等待 %.1f 秒...",
                        attempt + 1,
                        self.max_retries,
                        wait_time,
                    )
                    time.sleep(wait_time)

                resp = httpx.post(self.base_url, json=payload, headers=headers, timeout=timeout_config)
                resp.raise_for_status()
                data = resp.json()
                choices = data.get("choices") or []
                if not choices:
                    raise ValueError(f"LLMAdapter: 多模态返回为空或无 choices，resp={data}")

                message = choices[0].get("message") or {}
                out = message.get("content") or ""
                if isinstance(out, list):
                    out = "".join(
                        part.get("text", "") if isinstance(part, dict) else str(part) for part in out
                    )
                result = str(out).strip()
                logger.info("LLMAdapter: 多模态响应长度 %d", len(result))
                if not result:
                    raise ValueError("LLMAdapter: 多模态返回空内容")

                # 可观测性回调
                latency_ms = (time.monotonic() - t0) * 1000
                if self._obs_cb:
                    try:
                        self._obs_cb(user_text, system_prompt or "", result, self.model, latency_ms)
                    except Exception as cb_err:
                        logger.warning("observability_callback (多模态) 异常: %s", cb_err)

                return result

            except (
                httpx.ConnectTimeout,
                httpx.ConnectError,
                httpx.ReadTimeout,
                httpx.RemoteProtocolError,
                httpx.ReadError,
            ) as e:
                last_exception = e
                if attempt == self.max_retries - 1:
                    raise ConnectionError(
                        f"LLMAdapter 多模态: 连接失败，已重试 {self.max_retries} 次: {str(e)}"
                    ) from e
                continue

            except httpx.HTTPStatusError as e:
                logger.error("LLMAdapter 多模态: HTTP %d: %s", e.response.status_code, str(e))
                raise ValueError(
                    f"LLMAdapter 多模态: HTTP {e.response.status_code}: {str(e)}"
                ) from e

            except Exception as e:
                logger.error("LLMAdapter 多模态: %s", str(e))
                raise

        if last_exception:
            raise ConnectionError(
                f"LLMAdapter 多模态: 连接失败，已重试 {self.max_retries} 次: {str(last_exception)}"
            ) from last_exception
        raise RuntimeError("LLMAdapter 多模态: 未知错误")


def create_llm_adapter_for_code_generation(
    api_key: Optional[str] = None,
    base_url: Optional[str] = None,
    model: Optional[str] = None,
    temperature: Optional[float] = None,
    max_tokens: Optional[int] = None,
    timeout: Optional[float] = None,
) -> LLMAdapter:
    """
    创建用于代码生成的LLMAdapter实例
    
    从 settings.yaml 的 qwen 段读取配置
    
    Args:
        api_key: API密钥（可选，从配置中读取）
        base_url: 基础URL（可选，从配置中读取）
        model: 模型名称（可选，从配置中读取）
        temperature: 温度参数（可选，从配置中读取）
        max_tokens: 最大token数（可选，从配置中读取）
        timeout: 超时时间（可选，从配置中读取）
        
    Returns:
        LLMAdapter实例
    """
    # 从 settings 显式读取 qwen 段
    settings = load_settings()
    llm_config = settings.get("qwen", {}) or {}
    
    # 若 qwen 段无 max_retries/retry_delay，从 ui_test.llm 补全
    if "max_retries" not in llm_config:
        ui_test_llm_config = settings.get("ui_test", {}).get("llm", {}) or {}
        if "max_retries" in ui_test_llm_config:
            llm_config["max_retries"] = ui_test_llm_config["max_retries"]
    if "retry_delay" not in llm_config:
        ui_test_llm_config = settings.get("ui_test", {}).get("llm", {}) or {}
        if "retry_delay" in ui_test_llm_config:
            llm_config["retry_delay"] = ui_test_llm_config["retry_delay"]
    
    # 解析配置值（支持环境变量）
    resolved_api_key = api_key or resolve_config_value(llm_config.get("api_key_env"), llm_config.get("api_key"))
    resolved_base_url = base_url or resolve_config_value(llm_config.get("base_url_env"), llm_config.get("base_url"))
    resolved_model = model or resolve_config_value(llm_config.get("model_env"), llm_config.get("model"))
    resolved_temperature = temperature if temperature is not None else llm_config.get("temperature", 0.2)
    resolved_max_tokens = max_tokens if max_tokens is not None else llm_config.get("max_tokens", 4096)
    resolved_timeout = timeout if timeout is not None else llm_config.get("timeout", 600.0)
    resolved_max_retries = llm_config.get("max_retries", 3)
    resolved_retry_delay = llm_config.get("retry_delay", 2.0)
    fmt_cfg = settings.get("format", {}) or {}
    thinking = resolve_thinking_payload(llm_config, fmt_cfg)

    return LLMAdapter(
        api_key=resolved_api_key,
        base_url=resolved_base_url,
        model=resolved_model,
        temperature=resolved_temperature,
        max_tokens=resolved_max_tokens,
        timeout=resolved_timeout,
        max_retries=resolved_max_retries,
        retry_delay=resolved_retry_delay,
        thinking=thinking,
    )


__all__ = ["LLMAdapter", "create_llm_adapter_for_code_generation", "resolve_thinking_payload"]