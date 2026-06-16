"""报告水印：从 ui_automation.watermark 配置生成 HTML/JSON 标记。"""

from __future__ import annotations

from html import escape
from typing import Any, Dict, Mapping, MutableMapping, Optional

DEFAULT_WATERMARK: Dict[str, Any] = {
    "enabled": True,
    "banner": "安大叔",
    "footer": "安大叔",
    "overlay": "安大叔",
    "show_in_json": True,
}


def load_watermark_config(ui_automation_cfg: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
    """合并 ui_automation.watermark 与默认值。"""
    raw = {}
    if ui_automation_cfg:
        wm = ui_automation_cfg.get("watermark")
        if isinstance(wm, dict):
            raw = wm
    cfg = dict(DEFAULT_WATERMARK)
    cfg.update(raw)
    cfg["enabled"] = bool(cfg.get("enabled", True))
    cfg["show_in_json"] = bool(cfg.get("show_in_json", True))
    for key in ("banner", "footer", "overlay"):
        if cfg.get(key) is not None:
            cfg[key] = str(cfg[key]).strip()
    return cfg


def watermark_json_meta(cfg: Mapping[str, Any]) -> Dict[str, Any]:
    if not cfg.get("enabled") or not cfg.get("show_in_json"):
        return {}
    return {
        "_watermark": {
            "banner": cfg.get("banner") or "",
            "footer": cfg.get("footer") or "",
            "overlay": cfg.get("overlay") or cfg.get("banner") or "",
            "generator": "ui-automation-v3",
        }
    }


def apply_watermark_to_report(
    report_data: MutableMapping[str, Any],
    cfg: Mapping[str, Any],
) -> None:
    """就地写入 JSON 报告中的 _watermark 字段。"""
    meta = watermark_json_meta(cfg)
    if meta:
        report_data.update(meta)


def watermark_html_banner(cfg: Mapping[str, Any]) -> str:
    if not cfg.get("enabled"):
        return ""
    text = (cfg.get("banner") or "").strip()
    if not text:
        return ""
    return (
        f'<div class="mb-4 rounded-lg border border-indigo-100 bg-indigo-50 px-4 py-2 '
        f'text-center text-sm font-medium text-indigo-700">{escape(text)}</div>'
    )


def watermark_html_footer(cfg: Mapping[str, Any]) -> str:
    if not cfg.get("enabled"):
        return ""
    text = (cfg.get("footer") or "ui-automation-v3").strip()
    return f'<footer class="text-center text-gray-500 text-xs mt-10">{escape(text)}</footer>'


def watermark_html_overlay(cfg: Mapping[str, Any]) -> str:
    """可选：页面中央半透明斜向大字水印（不影响点击）。"""
    if not cfg.get("enabled"):
        return ""
    text = (cfg.get("overlay") or cfg.get("banner") or "").strip()
    if not text:
        return ""
    return f"""
<div class="ui-watermark-overlay" aria-hidden="true">{escape(text)}</div>
<style>
.ui-watermark-overlay {{
  position: fixed; inset: 0; pointer-events: none; z-index: 9999;
  display: flex; align-items: center; justify-content: center;
  font-size: clamp(2rem, 8vw, 4.5rem); font-weight: 700;
  color: rgba(15, 23, 42, 0.05); transform: rotate(-24deg); user-select: none;
}}
</style>
"""


def watermark_html_extras(cfg: Mapping[str, Any]) -> str:
    """banner + overlay，用于插入 body 顶部。"""
    return watermark_html_banner(cfg) + watermark_html_overlay(cfg)


__all__ = [
    "DEFAULT_WATERMARK",
    "load_watermark_config",
    "watermark_json_meta",
    "apply_watermark_to_report",
    "watermark_html_banner",
    "watermark_html_footer",
    "watermark_html_overlay",
    "watermark_html_extras",
]
