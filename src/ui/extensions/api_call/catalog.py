"""api_call 扩展：接口目录加载与 URL 解析。"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Dict, Optional
from urllib.parse import urlparse

logger = logging.getLogger(__name__)


def resolve_api_base_url(ui_auto_cfg: Dict[str, Any], page_base_url: str) -> str:
    """解析 API 根地址：优先 api_base_url，否则取页面 base_url 的 origin。"""
    raw = str(ui_auto_cfg.get("api_base_url") or "").strip()
    if raw:
        return raw.rstrip("/")
    if not page_base_url:
        return ""
    parsed = urlparse(page_base_url)
    if not parsed.scheme or not parsed.netloc:
        return page_base_url.rstrip("/")
    return f"{parsed.scheme}://{parsed.netloc}"


def load_api_catalog(catalog_file: Optional[str], repo_root: Path) -> Dict[str, Dict[str, Any]]:
    """
    加载 config/api_catalog.yaml（或 settings 指定路径）。
    返回 { ref_key: { method, path, default_body?, ... } }。
    """
    if not catalog_file or not str(catalog_file).strip():
        return {}
    path = Path(str(catalog_file).strip())
    if not path.is_absolute():
        path = repo_root / path
    if not path.is_file():
        logger.warning("api_catalog 文件不存在，跳过 | path=%s", path)
        return {}
    try:
        import yaml
    except ImportError:
        logger.warning("未安装 PyYAML，无法加载 api_catalog")
        return {}
    try:
        with open(path, encoding="utf-8") as f:
            data = yaml.safe_load(f)
        if not isinstance(data, dict):
            logger.warning("api_catalog 根节点必须是对象 | path=%s", path)
            return {}
        out: Dict[str, Dict[str, Any]] = {}
        for key, val in data.items():
            if isinstance(val, dict):
                out[str(key)] = val
        logger.info("已加载 api_catalog | entries=%d | path=%s", len(out), path)
        return out
    except Exception as exc:
        logger.warning("加载 api_catalog 失败 | path=%s | err=%s", path, exc)
        return {}


def format_api_catalog_for_prompt(catalog: Dict[str, Dict[str, Any]]) -> str:
    """生成 user prompt 中的接口定义段落。"""
    if not catalog:
        return ""
    lines = [
        "",
        "接口定义（api_catalog，用于 api_call 的 extra.ref）：",
    ]
    for ref_key, entry in catalog.items():
        method = str(entry.get("method") or "GET").upper()
        path = str(entry.get("path") or entry.get("url") or "")
        lines.append(f"  - {ref_key}: {method} {path}")
    lines.append("")
    lines.append("**重要**：步骤涉及接口调用时使用 api_call，extra.ref 与上表 key 一致。")
    return "\n".join(lines)
