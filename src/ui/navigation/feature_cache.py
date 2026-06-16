"""Feature selector 缓存：按域名隔离，7 天过期自动刷新。"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, Optional

logger = logging.getLogger(__name__)

_CACHE_VERSION = 1
_CACHE_EXPIRE_DAYS = 7


def cache_dir() -> Path:
    """返回缓存目录 output/ui_test/feature_mapping/，自动创建。"""
    d = Path("output/ui_test/feature_mapping")
    d.mkdir(parents=True, exist_ok=True)
    return d


def cache_path(domain: str) -> Path:
    """返回缓存文件路径。domain 中特殊字符替换为 _。"""
    return cache_dir() / f"{domain}.json"


def load_cache(domain: str) -> Optional[Dict[str, Dict]]:
    """
    加载缓存映射。

    返回 None 的情况：
    - 缓存文件不存在
    - version 或 domain 不匹配
    - 缓存超过 7 天
    - JSON 解析失败
    """
    path = cache_path(domain)
    if not path.exists():
        return None

    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as e:
        logger.warning("feature_cache: JSON 解析失败 | path=%s | err=%s", path, e)
        return None

    meta = data.get("_meta", {})
    if meta.get("version") != _CACHE_VERSION or meta.get("domain") != domain:
        return None

    created_str = meta.get("created_at")
    if not created_str:
        return None
    try:
        created = datetime.fromisoformat(created_str)
        if datetime.now(timezone.utc) - created > timedelta(days=_CACHE_EXPIRE_DAYS):
            logger.info("feature_cache: 缓存已过期 | domain=%s | created=%s", domain, created_str)
            return None
    except Exception:
        return None

    # 去掉 _meta，返回纯映射
    mapping = {k: v for k, v in data.items() if k != "_meta"}
    return mapping


def save_cache(domain: str, mapping: Dict[str, Dict]) -> None:
    """将映射写入缓存文件。"""
    path = cache_path(domain)
    payload = {
        "_meta": {
            "version": _CACHE_VERSION,
            "domain": domain,
            "created_at": datetime.now(timezone.utc).isoformat(),
        },
        **mapping,
    }
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    logger.debug("feature_cache: 已写入缓存 | path=%s | 模块数=%d", path, len(mapping))
