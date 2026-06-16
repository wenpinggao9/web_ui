"""元素定位缓存 + 自愈机制

缓存 (page_url, intent, action_type) → selector 的映射，
避免重复 DOM 提取 + LLM 解析，加速元素定位。

流程：
1. 缓存命中 → 验证 selector 可用性 → 可用则直接返回
2. 缓存失效 → 自愈（文本微调 / 祖先搜索 / XPath 降级）
3. 自愈失败 → 清除缓存条目，走完整 LLM 重新解析
4. LLM 解析成功后 → 回填缓存
"""

from __future__ import annotations

import json
import logging
import re
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

# 缓存过期时间（秒）：同一 key 超过 30 分钟未命中自动清除
_CACHE_TTL_SECONDS = 30 * 60

# 缓存文件存储目录
_CACHE_DIR_NAME = "selector_cache"

# intent 归一化：小写 + 去空格 + 截断前 60 字符
_INTENT_NORMALIZE_MAX_LEN = 60


def _normalize_intent(intent: str) -> str:
    """归一化 intent：小写 + 合并连续空格为单空格 + 截断（保留空格分隔词边界）"""
    return re.sub(r"\s+", " ", intent.lower()).strip()[:_INTENT_NORMALIZE_MAX_LEN]


def _build_cache_key(page_url: str, action_type: str, intent: str) -> str:
    """构建缓存 key: normalized_route|action_type|intent_normalized"""
    from src.ui.runtime.url_normalizer import normalize_page_url

    normalized = _normalize_intent(intent)
    url_path = normalize_page_url(page_url)
    return f"{url_path}|{action_type}|{normalized}"


def _build_node_signature(node: Dict[str, Any]) -> Dict[str, str]:
    """从 semantic_dom 节点提取特征签名，用于自愈时定位相似元素"""
    tag = str(node.get("tag") or "").lower()
    text = str(node.get("text") or "").strip()[:80]

    # 取前 2 个有语义的 class
    raw_class = str(node.get("class") or "")
    class_parts = [c for c in raw_class.split() if c and not c.startswith("_") and len(c) > 1]
    class_pattern = " ".join(class_parts[:2]) if class_parts else ""

    role = str(node.get("role") or "").strip()

    return {
        "tag": tag,
        "text": text,
        "role": role,
        "class_pattern": class_pattern,
    }


class SelectorCache:
    """元素定位缓存 + 自愈机制"""

    def __init__(self) -> None:
        self._store: Dict[str, Dict[str, Any]] = {}
        self._visited_page_urls: set = set()  # 追踪所有已访问 URL path
        self._current_page_url: str = ""
        self._stats_lookups: int = 0
        self._stats_hits: int = 0
        self._stats_self_heals: int = 0

    # ── 缓存查询 ──────────────────────────────────────────────

    def lookup(
        self,
        page: Any,
        page_url: str,
        action_type: str,
        intent: str,
    ) -> Optional[str]:
        """
        查询缓存，若命中且 selector 仍可用则返回 selector；否则返回 None。

        副作用：
        - 命中但失效时尝试自愈
        - 页面 URL 变化时清除旧 URL 下所有缓存
        - 过期缓存条目自动清除
        """
        self._maybe_invalidate_on_url_change(page_url)
        self._evict_expired()
        self._stats_lookups += 1

        key = _build_cache_key(page_url, action_type, intent)
        entry = self._store.get(key)
        if entry is None:
            logger.debug("selector_cache MISS | key=%s", key[:120])
            return None

        selector = entry["selector"]
        self._stats_hits += 1
        logger.info(
            "selector_cache HIT | key=%s | selector=%s | hit_count=%d",
            key[:120], selector[:120], entry.get("hit_count", 0),
        )

        # 验证 selector 在当前页面是否仍可用
        if self._validate_selector(page, selector):
            entry["hit_count"] = entry.get("hit_count", 0) + 1
            entry["timestamp"] = time.time()
            logger.info("selector_cache VALID | selector=%s", selector[:120])
            return selector

        # 缓存失效，尝试自愈
        logger.info("selector_cache INVALID | 尝试自愈 | selector=%s", selector[:120])
        healed = self._try_self_heal(page, entry)
        if healed:
            self._stats_self_heals += 1
            # 更新缓存条目
            entry["selector"] = healed
            entry["timestamp"] = time.time()
            entry["hit_count"] = entry.get("hit_count", 0) + 1
            logger.info("selector_cache HEALED | new_selector=%s", healed[:120])
            return healed

        # 自愈失败，清除缓存条目
        self._store.pop(key, None)
        logger.info("selector_cache HEAL_FAILED | key=%s | 已清除缓存条目", key[:120])
        return None

    # ── 缓存写入 ──────────────────────────────────────────────

    def put(
        self,
        page_url: str,
        action_type: str,
        intent: str,
        selector: str,
        node: Optional[Dict[str, Any]] = None,
    ) -> None:
        """写入缓存条目"""
        if not selector or selector in ("body", "TOAST_SEARCH", "NEGATIVE_ASSERT", "__SKIP_MENU_NAVIGATION__"):
            return

        key = _build_cache_key(page_url, action_type, intent)
        node_signature = _build_node_signature(node) if node else {}

        self._store[key] = {
            "selector": selector,
            "node_signature": node_signature,
            "page_url": page_url,
            "timestamp": time.time(),
            "hit_count": 0,
        }
        # 追踪当前页面 URL 上下文
        self._current_page_url = _url_path(page_url)
        logger.debug(
            "selector_cache PUT | key=%s | selector=%s",
            key[:120], selector[:120],
        )

    # ── 缓存失效 ──────────────────────────────────────────────

    def invalidate(
        self,
        page_url: str,
        action_type: str,
        intent: str,
    ) -> None:
        """主动清除指定缓存条目（post_verify 判定点击错误元素时调用）"""
        key = _build_cache_key(page_url, action_type, intent)
        removed = self._store.pop(key, None)
        if removed:
            logger.info(
                "selector_cache INVALIDATE | key=%s | selector=%s",
                key[:120], removed.get("selector", "")[:120],
            )

    # ── 自愈策略 ──────────────────────────────────────────────

    def _try_self_heal(self, page: Any, entry: Dict[str, Any]) -> Optional[str]:
        """按优先级尝试自愈策略"""
        selector = entry.get("selector", "")
        sig = entry.get("node_signature") or {}

        # 策略 1：selector 文本微调（:has-text 内容相近匹配）
        healed = self._heal_by_text_fuzzy(page, selector, sig)
        if healed:
            return healed

        # 策略 2：基于 node_signature 在 DOM 中搜索相似元素
        healed = self._heal_by_signature_search(page, sig)
        if healed:
            return healed

        # 策略 3：CSS selector → XPath 降级
        healed = self._heal_by_xpath_fallback(page, selector, sig)
        if healed:
            return healed

        return None

    def _heal_by_text_fuzzy(self, page: Any, selector: str, sig: Dict[str, str]) -> Optional[str]:
        """策略 1：:has-text 内容相近匹配"""
        text = sig.get("text", "")
        tag = sig.get("tag", "")
        if not text or len(text) < 2:
            return None

        # 尝试 tag + 包含文本子串
        truncated_texts = []
        # 尝试完整文本
        truncated_texts.append(text)
        # 尝试截短（去掉末尾2字符、4字符）
        if len(text) > 4:
            truncated_texts.append(text[:-2])
        if len(text) > 6:
            truncated_texts.append(text[:-4])

        for t in truncated_texts:
            if not t.strip():
                continue
            # CSS :has-text 方式
            if tag:
                candidate = f'{tag}:has-text("{t}")'
            else:
                candidate = f':has-text("{t}")'
            if self._validate_selector(page, candidate):
                logger.info(
                    "selector_cache heal_by_text_fuzzy | original=%s | healed=%s",
                    selector[:80], candidate[:80],
                )
                return candidate

        return None

    def _heal_by_signature_search(self, page: Any, sig: Dict[str, str]) -> Optional[str]:
        """策略 2：基于 node_signature 在 DOM 中搜索相似元素"""
        tag = sig.get("tag", "")
        text = sig.get("text", "")
        class_pattern = sig.get("class_pattern", "")

        if not tag and not text:
            return None

        # 尝试通过 class_pattern + tag 定位
        if class_pattern and tag:
            for cls in class_pattern.split():
                if not cls or len(cls) < 2:
                    continue
                candidate = f"{tag}.{cls}"
                if self._validate_selector(page, candidate):
                    logger.info(
                        "selector_cache heal_by_signature | class+tag | selector=%s",
                        candidate[:80],
                    )
                    return candidate

        # 尝试 XPath：tag + contains text
        if tag and text and len(text) >= 2:
            # 用前半段文本做 contains 匹配
            short_text = text[:max(len(text) // 2, 4)]
            escaped = self._escape_xpath_string(short_text)
            candidate = f"//{tag}[contains(normalize-space(.), {escaped})]"
            if self._validate_selector(page, candidate):
                logger.info(
                    "selector_cache heal_by_signature | xpath+text | selector=%s",
                    candidate[:80],
                )
                return candidate

        return None

    def _heal_by_xpath_fallback(self, page: Any, selector: str, sig: Dict[str, str]) -> Optional[str]:
        """策略 3：CSS selector → XPath 降级"""
        if not selector or selector.startswith("/") or selector.startswith("("):
            # 已经是 XPath，无需降级
            return None

        text = sig.get("text", "")
        tag = sig.get("tag", "")
        if not text or not tag:
            return None

        escaped = self._escape_xpath_string(text)
        candidate = f"//{tag}[normalize-space(.)={escaped}]"
        if self._validate_selector(page, candidate):
            logger.info(
                "selector_cache heal_by_xpath_fallback | selector=%s",
                candidate[:80],
            )
            return candidate

        # 包含匹配
        candidate = f"//{tag}[contains(normalize-space(.), {escaped})]"
        if self._validate_selector(page, candidate):
            logger.info(
                "selector_cache heal_by_xpath_fallback (contains) | selector=%s",
                candidate[:80],
            )
            return candidate

        return None

    # ── 验证 ──────────────────────────────────────────────────

    @staticmethod
    def _validate_selector(page: Any, selector: str) -> bool:
        """验证 selector 在当前页面是否匹配到至少 1 个可见元素"""
        if not page or not selector:
            return False
        try:
            count = page.locator(selector).count()
            if count >= 1:
                # 额外检查至少有一个可见
                visible = page.locator(selector).first.is_visible()
                return bool(visible)
            return False
        except Exception:
            return False

    # ── URL 变化失效 ──────────────────────────────────────────

    def _maybe_invalidate_on_url_change(self, current_url: str) -> None:
        """页面 URL 变化时，只清除旧 URL 下已确认失效的缓存；保留其它页面的缓存以便回退时复用"""
        if not current_url:
            return

        # 获取当前 URL 的归一化路由
        current_path = _url_path(current_url)

        if self._current_page_url and self._current_page_url != current_path:
            # URL path 变了，只清除已经过期的旧 URL 条目
            # 不再一次性清除所有非当前路径的条目，以便用户回退时能命中
            old_path = self._current_page_url
            now = time.time()
            keys_to_remove = [
                k for k, v in self._store.items()
                if v.get("page_url", "") and _url_path(v["page_url"]) == old_path
                and (now - v.get("timestamp", 0) > _CACHE_TTL_SECONDS)
            ]
            for k in keys_to_remove:
                self._store.pop(k, None)
            if keys_to_remove:
                logger.info(
                    "selector_cache URL_CHANGE | old_path=%s | current_path=%s | evicted=%d expired entries",
                    old_path, current_path, len(keys_to_remove),
                )

        self._current_page_url = current_path

    # ── 过期清理 ──────────────────────────────────────────────

    def _evict_expired(self) -> None:
        """清除超过 TTL 的缓存条目"""
        now = time.time()
        expired_keys = [
            k for k, v in self._store.items()
            if now - v.get("timestamp", 0) > _CACHE_TTL_SECONDS
        ]
        for k in expired_keys:
            self._store.pop(k, None)
        if expired_keys:
            logger.debug("selector_cache EVICT_EXPIRED | count=%d", len(expired_keys))

    # ── 持久化 ────────────────────────────────────────────────

    def save_to_file(self, output_dir: Path) -> None:
        """将缓存持久化到 JSON 文件"""
        cache_dir = output_dir / _CACHE_DIR_NAME
        try:
            cache_dir.mkdir(parents=True, exist_ok=True)
            cache_file = cache_dir / "selector_cache.json"
            data = {
                "version": 1,
                "saved_at": time.time(),
                "entries": self._store,
            }
            cache_file.write_text(
                json.dumps(data, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            logger.info("selector_cache SAVED | file=%s | entries=%d", cache_file, len(self._store))
        except Exception as e:
            logger.warning("selector_cache 保存失败: %s", e)

    def load_from_file(self, output_dir: Path) -> None:
        """从 JSON 文件加载历史缓存"""
        cache_file = output_dir / _CACHE_DIR_NAME / "selector_cache.json"
        if not cache_file.exists():
            logger.debug("selector_cache 无历史缓存文件: %s", cache_file)
            return

        try:
            raw = cache_file.read_text(encoding="utf-8")
            data = json.loads(raw)
            entries = data.get("entries") or {}
            # 过滤掉已过期的条目
            now = time.time()
            loaded = 0
            for k, v in entries.items():
                if now - v.get("timestamp", 0) <= _CACHE_TTL_SECONDS:
                    self._store[k] = v
                    loaded += 1
            logger.info("selector_cache LOADED | file=%s | valid_entries=%d/%d", cache_file, loaded, len(entries))
        except Exception as e:
            logger.warning("selector_cache 加载失败: %s", e)

    # ── 统计 ──────────────────────────────────────────────────

    @property
    def size(self) -> int:
        return len(self._store)

    @property
    def stats(self) -> Dict[str, Any]:
        """缓存命中率统计。"""
        lookups = self._stats_lookups or 1
        return {
            "lookups": self._stats_lookups,
            "hits": self._stats_hits,
            "misses": self._stats_lookups - self._stats_hits,
            "hit_rate": round(self._stats_hits / lookups * 100, 1),
            "self_heals": self._stats_self_heals,
            "self_heal_rate": round(self._stats_self_heals / lookups * 100, 1),
            "entries": len(self._store),
        }

    # ── 工具方法 ──────────────────────────────────────────────

    @staticmethod
    def _escape_xpath_string(s: str) -> str:
        """转义 XPath 字符串中的特殊字符"""
        if '"' not in s:
            return f'"{s}"'
        if "'" not in s:
            return f"'{s}'"
        # 包含两种引号，使用 concat
        parts = s.split('"')
        return "concat(" + ", '\"', ".join(f'"{p}"' for p in parts) + ")"


def _url_path(url: str) -> str:
    """提取 URL 的归一化路由"""
    from src.ui.runtime.url_normalizer import normalize_page_url

    return normalize_page_url(url)