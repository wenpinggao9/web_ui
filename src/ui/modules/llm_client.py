"""LLM 客户端封装：独立调用模型"""

from __future__ import annotations

import json
import logging
import re
from typing import Any, Dict, List, Optional

from src.ui.actions.action_types import ALLOWED_ACTIONS
from src.utils.llm_adapter import LLMAdapter

logger = logging.getLogger(__name__)


class LLMClient:
    """LLM 客户端，封装模型调用逻辑"""

    def __init__(
        self,
        api_key: Optional[str],
        base_url: Optional[str],
        model: Optional[str],
        temperature: float = 0.2,
        max_tokens: int = 1024,
        timeout: float = 300.0,
        max_retries: int = 3,
        retry_delay: float = 2.0,
        thinking: Optional[Dict[str, Any]] = None,
        observability: Optional[Any] = None,
    ):
        """
        初始化 LLM 客户端

        Args:
            api_key: API Key
            base_url: 模型服务地址
            model: 模型名称
            temperature: 温度参数
            max_tokens: 最大 token 数
            timeout: 请求超时（秒）
            max_retries: 最大重试次数
            retry_delay: 重试延迟（秒）
            thinking: 可选；写入 chat/completions 的 thinking 字段（通常由 settings 解析后传入）
            observability: 可选；可观测性收集器，用于追踪 LLM 调用
        """
        _thinking = thinking if isinstance(thinking, dict) and thinking else None
        _obs_cb = observability.on_llm_call if observability and hasattr(observability, "on_llm_call") else None
        self.llm = LLMAdapter(
            api_key=api_key,
            base_url=base_url,
            model=model,
            temperature=temperature,
            max_tokens=max_tokens,
            timeout=timeout,
            max_retries=max_retries,
            retry_delay=retry_delay,
            thinking=_thinking,
            observability_callback=_obs_cb,
        )
    
    def generate_actions(
        self,
        user_prompt: str,
        system_prompt: str,
        max_retries: int = 2,
        allowed_actions: Optional[frozenset] = None,
    ) -> tuple[List[Dict[str, Any]], str, str]:
        """
        调用 LLM 生成动作列表
        
        Args:
            user_prompt: 用户 prompt
            system_prompt: 系统 prompt
            max_retries: 最大重试次数
        
        Returns:
            (actions, prompt_used, raw_response) 元组
            - actions: 解析后的动作列表
            - prompt_used: 实际使用的 prompt
            - raw_response: 模型原始响应
        """
        prompt_used = user_prompt
        raw_response = ""
        
        for attempt in range(max_retries):
            try:
                if attempt > 0:
                    # 重试时强调只输出 JSON
                    prompt_used = user_prompt + "\n\n仅输出 JSON，不要任何解释、思考或额外文本。"
                
                raw_response = self.llm.chat(prompt=prompt_used, system_prompt=system_prompt)
                logger.info("LLM 动作生成结果原文 (尝试 %d/%d): %s", attempt + 1, max_retries, raw_response[:200])
                
                parsed = self._extract_json(raw_response)
                actions = parsed.get("actions", [])
                
                if not isinstance(actions, list):
                    raise ValueError("LLM 返回中缺少 actions 列表")
                
                normalized_actions = [
                    self._normalize_action(act, allowed_actions=allowed_actions) for act in actions
                ]
                return normalized_actions, prompt_used, raw_response
                
            except (ValueError, json.JSONDecodeError) as e:
                logger.warning("LLM 响应解析失败 (尝试 %d/%d): %s", attempt + 1, max_retries, e)
                if attempt == max_retries - 1:
                    raise ValueError(f"LLM 响应解析失败，已重试 {max_retries} 次: {e}") from e
                continue

    def _extract_json(self, text: str) -> Dict[str, Any]:
        """从模型返回中提取 JSON，容忍各种思考片段和标记。
        字符串感知的括号计数：跳过字符串字面量内的花括号，避免误解析。
        """
        cleaned = text.strip()
        
        # 移除各种思考片段标签（使用更严格的匹配，包括多行和嵌套情况）
        # 先移除最外层的思考标签
        cleaned = re.sub(r"✳.*?✳", "", cleaned, flags=re.DOTALL | re.IGNORECASE)
        cleaned = re.sub(r"<thinking>.*?</thinking>", "", cleaned, flags=re.DOTALL | re.IGNORECASE)
        cleaned = re.sub(r"<reasoning>.*?</reasoning>", "", cleaned, flags=re.DOTALL | re.IGNORECASE)
        cleaned = re.sub(r"<!--.*?-->", "", cleaned, flags=re.DOTALL)
        # 再次移除，确保没有遗漏
        cleaned = re.sub(r"✳.*?✳", "", cleaned, flags=re.DOTALL | re.IGNORECASE)
        
        # 移除代码块标记
        cleaned = cleaned.replace("```json", "").replace("```", "").strip()
        
        # 字符串感知的括号计数：跳过字符串字面量内的花括号
        brace_count = 0
        start_idx = -1
        in_string = False
        i = 0
        while i < len(cleaned):
            char = cleaned[i]
            if in_string:
                if char == '\\':
                    i += 2  # 跳过转义字符
                    if i >= len(cleaned):
                        break  # 尾部反斜号：截断并退出
                    continue
                if char == '"':
                    in_string = False
            else:
                if char == '"':
                    in_string = True
                elif char == '{':
                    if start_idx == -1:
                        start_idx = i
                    brace_count += 1
                elif char == '}':
                    brace_count -= 1
                    if brace_count == 0 and start_idx != -1:
                        json_str = cleaned[start_idx:i + 1]
                        try:
                            return json.loads(json_str)
                        except json.JSONDecodeError:
                            start_idx = -1
                            brace_count = 0
            i += 1
        
        # 如果上面的方法失败，尝试简单的正则匹配
        match = re.search(r"\{.*?\}", cleaned, re.S)
        if match:
            json_str = match.group(0)
            try:
                return json.loads(json_str)
            except json.JSONDecodeError:
                pass
        
        # 如果都失败了，尝试直接解析整个文本
        try:
            return json.loads(cleaned)
        except json.JSONDecodeError as exc:
            raise ValueError(f"LLM 返回内容非合法 JSON。前200字符: {cleaned[:200]}") from exc
    
    def _normalize_action(
        self,
        act: Dict[str, Any],
        allowed_actions: Optional[frozenset] = None,
    ) -> Dict[str, Any]:
        """
        校验并填充动作字段
        
        支持新的 intent-based 结构：
        - intent: 动作意图描述（可选，用于执行阶段元素选择）
        - selector: 选择器（可选，用于向后兼容旧逻辑）
        - value: 输入值或期望文本（可选）
        - extra: 扩展字段（可选）
        
        如果 selector 不存在，不会自动填充 "body"，保持为 None。
        如果 intent 不存在，保持为 None（后续可在调用时从 steps 兜底）。
        """
        if not isinstance(act, dict):
            raise ValueError(f"动作必须是对象: {act}")
        
        action_type = str(act.get("type") or "").lower()
        allowed = allowed_actions if allowed_actions is not None else ALLOWED_ACTIONS
        if action_type not in allowed:
            raise ValueError(f"不支持的动作类型: {action_type}")
        
        # selector 变为可选，不再自动填充 "body"（保持向后兼容：如果存在则保留）
        selector = act.get("selector")  # 可能是 None
        # intent 字段支持（可选）
        intent = act.get("intent")
        value = act.get("value")
        extra = act.get("extra") or {}
        if not isinstance(extra, dict):
            extra = {}
        
        # 对于 upload 动作，如果顶层有 inputs 字段，将其合并到 extra 中
        # 这样可以支持两种格式：
        # 1. {"type": "upload", "inputs": {...}} (顶层 inputs)
        # 2. {"type": "upload", "extra": {"inputs": {...}}} (extra 中的 inputs)
        if action_type == "upload" and "inputs" in act:
            if "inputs" not in extra:
                extra["inputs"] = act["inputs"]
        
        # 构建返回的动作对象，只包含非 None 的字段（保持向后兼容）
        normalized = {
            "type": action_type,
            "value": value,
            "extra": extra,
        }
        
        # 如果 selector 存在，保留它（向后兼容）
        if selector is not None:
            normalized["selector"] = selector
        
        # 如果 intent 存在，添加它
        if intent is not None:
            normalized["intent"] = intent

        return normalized


__all__ = ["LLMClient"]

