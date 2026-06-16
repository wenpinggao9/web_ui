"""元素定位长期记忆库

记录经过验证的成功 selector 模式，跨批次、跨天持续生效，
减少 LLM 调用和 DOM 提取次数。

三级查找链：
    cache（短期，30min TTL）→ memory（长期，无 TTL）→ LLM 全量解析

生命周期规则：
- 无 TTL：条目不过期
- 成功 +1：每次 lookup 命中且验证可用，或 put 写入时
- 失败 -1：post_verify 失败时 record_failure
- 删除：success_count 降到 0 立即删除
- 压缩：每次 save_to_file 时，删除 success_count <= 1 且 created_at 超过 14 天的条目
- 冲突处理：LLM 产生新 selector 与记忆不同 → 覆盖旧 selector，success_count 重置为 1
"""

from __future__ import annotations

import json
import logging
import re
import time
from pathlib import Path
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)

# 记忆库文件存储目录
_MEMORY_DIR_NAME = "selector_memory"

# intent 松弛归一化最大长度
_INTENT_RELAXED_MAX_LEN = 60

# 压缩阈值：success_count <= 1 且 created_at 超过此秒数则删除
_COMPRESS_STALE_SECONDS = 14 * 24 * 3600  # 14 天


def _normalize_intent_relaxed(intent: str) -> str:
    """松弛归一化 intent：小写 + 去空格 + 去中文引号 + 去末尾标点 + 截断"""
    s = re.sub(r"\s+", "", intent.lower())
    s = re.sub(r"[「」『』\u201c\u201d\u2018\u2019]", "", s)
    s = re.sub(r"[。，、；：！？.,;:!?]+$", "", s)
    return s[:_INTENT_RELAXED_MAX_LEN]


def _build_memory_key(page_url: str, action_type: str, intent: str) -> str:
    """构建记忆库 key: normalized_route|action_type|relaxed_intent"""
    from src.ui.runtime.url_normalizer import normalize_page_url

    relaxed = _normalize_intent_relaxed(intent)
    url_path = normalize_page_url(page_url)
    return f"{url_path}|{action_type}|{relaxed}"


def _build_node_signature(node: Optional[Dict[str, Any]]) -> Dict[str, str]:
    """从 semantic_dom 节点提取特征签名"""
    if not node:
        return {}
    tag = str(node.get("tag") or "").lower()
    text = str(node.get("text") or "").strip()[:80]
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


def _url_path(url: str) -> str:
    """提取 URL 的归一化路由"""
    from src.ui.runtime.url_normalizer import normalize_page_url

    return normalize_page_url(url)


class SelectorMemory:
    """元素定位长期记忆库"""

    def __init__(self) -> None:
        # 页面级条目，key = url_path|action_type|relaxed_intent
        self._store: Dict[str, Dict[str, Any]] = {}
        # 组件级模式，key = component_library|component_type
        self._generic_store: Dict[str, Dict[str, Any]] = {}
        # 命中率统计
        self._stats_lookups: int = 0
        self._stats_hits: int = 0

    # ── 页面级查找 ──────────────────────────────────────────

    def lookup(
        self,
        page: Any,
        page_url: str,
        action_type: str,
        intent: str,
    ) -> Optional[str]:
        """
        页面级查找 → 验证可用性 → 命中且可用则返回 selector；
        命中但不可用则 record_failure 内部处理，返回 None。
        """
        key = _build_memory_key(page_url, action_type, intent)
        self._stats_lookups += 1
        entry = self._store.get(key)
        if entry is None:
            logger.debug(
                "selector_memory MISS | key=%s",
                key[:120],
            )
            return None

        selector = entry["selector"]
        success_count = entry.get("success_count", 0)
        logger.info(
            "selector_memory HIT | key=%s | selector=%s | success_count=%d",
            key[:120], selector[:120], success_count,
        )
        self._stats_hits += 1

        # 验证 selector 在当前页面是否仍可用
        if self._validate_selector(page, selector):
            entry["success_count"] = success_count + 1
            entry["updated_at"] = time.time()
            logger.info(
                "selector_memory VALID | selector=%s | success_count=%d",
                selector[:120], entry["success_count"],
            )
            return selector

        # 命中但不可用，视为失败：只做 -1 而非调用 record_failure
        # （record_failure 内部再查一次 key 并 -1，加上本次未 increment，等于 -2）
        entry["success_count"] = max(entry.get("success_count", 1) - 1, 0)
        entry["updated_at"] = time.time()
        if entry["success_count"] <= 0:
            logger.info(
                "selector_memory EVICT | key=%s | selector=%s | success_count 降为 0",
                key[:120], selector[:120],
            )
            self._store.pop(key, None)
        else:
            logger.info(
                "selector_memory INVALID | selector=%s | success_count=%d (验证失败 -1)",
                selector[:120], entry["success_count"],
            )
        return None

    # ── 页面级写入 ──────────────────────────────────────────

    def put(
        self,
        page_url: str,
        action_type: str,
        intent: str,
        selector: str,
        node: Optional[Dict[str, Any]] = None,
        selector_type: str = "css",
        component_library: str = "unknown",
    ) -> None:
        """写入或更新页面级条目"""
        if not selector or selector in ("body", "TOAST_SEARCH", "NEGATIVE_ASSERT", "__SKIP_MENU_NAVIGATION__"):
            return

        key = _build_memory_key(page_url, action_type, intent)
        entry = self._store.get(key)
        now = time.time()

        if entry and entry["selector"] == selector:
            # lookup 已在验证成功时 +1，此处仅更新时间戳
            entry["updated_at"] = now
            logger.debug(
                "selector_memory PUT (same selector, lookup already counted) | key=%s | success_count=%d",
                key[:120], entry.get("success_count", 0),
            )
        else:
            # 新条目或 selector 不同 → 覆盖并重置
            self._store[key] = {
                "selector": selector,
                "selector_type": selector_type,
                "component_library": component_library,
                "node_signature": _build_node_signature(node),
                "page_url": page_url,
                "success_count": 1,
                "created_at": now,
                "updated_at": now,
            }
            logger.debug(
                "selector_memory PUT (new/overwrite) | key=%s | selector=%s",
                key[:120], selector[:120],
            )

    # ── 组件级写入 ──────────────────────────────────────────

    def put_generic(
        self,
        component_library: str,
        component_type: str,
        selector_template: str,
        selector_type: str = "css",
    ) -> None:
        """写入组件级通用模式"""
        if not selector_template or not component_library or not component_type:
            return

        key = f"{component_library}|{component_type}"
        entry = self._generic_store.get(key)
        now = time.time()

        if entry and entry["selector_template"] == selector_template:
            entry["success_count"] = entry.get("success_count", 0) + 1
            entry["updated_at"] = now
        else:
            self._generic_store[key] = {
                "selector_template": selector_template,
                "selector_type": selector_type,
                "component_library": component_library,
                "component_type": component_type,
                "success_count": 1,
                "created_at": now,
                "updated_at": now,
            }
        logger.debug(
            "selector_memory PUT_GENERIC | key=%s | selector_template=%s",
            key[:120], selector_template[:120],
        )

    # ── 失败记录 ────────────────────────────────────────────

    def record_failure(
        self,
        page_url: str,
        action_type: str,
        intent: str,
    ) -> None:
        """success_count -1；降到 0 则删除条目"""
        key = _build_memory_key(page_url, action_type, intent)
        entry = self._store.get(key)
        if entry is None:
            return

        entry["success_count"] = entry.get("success_count", 0) - 1
        entry["updated_at"] = time.time()

        if entry["success_count"] <= 0:
            self._store.pop(key, None)
            logger.info(
                "selector_memory REMOVED | key=%s | reason=success_count<=0",
                key[:120],
            )
        else:
            logger.debug(
                "selector_memory DECREMENT | key=%s | success_count=%d",
                key[:120], entry["success_count"],
            )

    # ── 验证 ────────────────────────────────────────────────

    @staticmethod
    def _validate_selector(page: Any, selector: str) -> bool:
        """验证 selector 在当前页面是否匹配到至少 1 个可见元素"""
        if not page or not selector:
            return False
        try:
            count = page.locator(selector).count()
            if count >= 1:
                visible = page.locator(selector).first.is_visible()
                return bool(visible)
            return False
        except Exception:
            return False

    # ── 压缩 ────────────────────────────────────────────────

    def _compress(self) -> None:
        """删除 success_count <= 1 且 created_at 超过 14 天的条目"""
        now = time.time()
        stale_threshold = now - _COMPRESS_STALE_SECONDS

        # 页面级压缩
        stale_keys = [
            k for k, v in self._store.items()
            if v.get("success_count", 0) <= 1
            and v.get("created_at", 0) < stale_threshold
        ]
        for k in stale_keys:
            self._store.pop(k, None)

        # 组件级压缩
        stale_generic_keys = [
            k for k, v in self._generic_store.items()
            if v.get("success_count", 0) <= 1
            and v.get("created_at", 0) < stale_threshold
        ]
        for k in stale_generic_keys:
            self._generic_store.pop(k, None)

        total_removed = len(stale_keys) + len(stale_generic_keys)
        if total_removed:
            logger.info(
                "selector_memory COMPRESS | removed=%d (page=%d, generic=%d)",
                total_removed, len(stale_keys), len(stale_generic_keys),
            )

    # ── 持久化 ──────────────────────────────────────────────

    def save_to_file(self, output_dir: Path) -> None:
        """持久化到 JSON 文件，保存前压缩"""
        self._compress()

        memory_dir = output_dir / _MEMORY_DIR_NAME
        try:
            memory_dir.mkdir(parents=True, exist_ok=True)
            memory_file = memory_dir / "selector_memory.json"
            data = {
                "version": 1,
                "saved_at": time.time(),
                "page_entries": self._store,
                "generic_entries": self._generic_store,
            }
            memory_file.write_text(
                json.dumps(data, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            logger.info(
                "selector_memory SAVED | file=%s | page_entries=%d | generic_entries=%d",
                memory_file, len(self._store), len(self._generic_store),
            )
        except Exception as e:
            logger.warning("selector_memory 保存失败: %s", e)

    def load_from_file(self, output_dir: Path) -> None:
        """从 JSON 文件加载，过滤掉 success_count <= 0 的条目"""
        memory_file = output_dir / _MEMORY_DIR_NAME / "selector_memory.json"
        if not memory_file.exists():
            logger.debug("selector_memory 无历史记忆文件: %s", memory_file)
            return

        try:
            raw = memory_file.read_text(encoding="utf-8")
            data = json.loads(raw)

            # 加载页面级条目
            page_entries = data.get("page_entries") or {}
            page_loaded = 0
            for k, v in page_entries.items():
                if v.get("success_count", 0) > 0:
                    self._store[k] = v
                    page_loaded += 1

            # 加载组件级条目
            generic_entries = data.get("generic_entries") or {}
            generic_loaded = 0
            for k, v in generic_entries.items():
                if v.get("success_count", 0) > 0:
                    self._generic_store[k] = v
                    generic_loaded += 1

            logger.info(
                "selector_memory LOADED | file=%s | page_valid=%d/%d | generic_valid=%d/%d",
                memory_file, page_loaded, len(page_entries),
                generic_loaded, len(generic_entries),
            )
        except Exception as e:
            logger.warning("selector_memory 加载失败: %s", e)

    # ── 统计 ────────────────────────────────────────────────

    @property
    def size(self) -> int:
        return len(self._store) + len(self._generic_store)

    @property
    def stats(self) -> Dict[str, Any]:
        """记忆库命中率统计。"""
        lookups = self._stats_lookups or 1
        return {
            "lookups": self._stats_lookups,
            "hits": self._stats_hits,
            "misses": self._stats_lookups - self._stats_hits,
            "hit_rate": round(self._stats_hits / lookups * 100, 1),
            "entries": len(self._store),
            "generic_entries": len(self._generic_store),
        }

    @property
    def page_size(self) -> int:
        return len(self._store)

    @property
    def generic_size(self) -> int:
        return len(self._generic_store)
