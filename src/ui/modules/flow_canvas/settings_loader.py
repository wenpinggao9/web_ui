"""从 settings.yaml 加载 Flow Canvas Inspector 配置。"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Sequence

from src.ui.modules.flow_canvas.inspector import InspectorConfig


def load_flow_canvas_inspector_config(ui_auto_cfg: Dict[str, Any]) -> InspectorConfig:
    """
    读取 ui_automation.flow_canvas 段，未配置字段使用 InspectorConfig 通用默认值。

    示例 settings.yaml:
      ui_automation:
        enable_flow_canvas: true
        flow_canvas:
          iframe_name: "canvas-iframe"
          canvas_root_selectors:
            - ".vue-flow"
            - "#flow-canvas-root"
    """
    raw = ui_auto_cfg.get("flow_canvas") or {}
    if not isinstance(raw, dict):
        return InspectorConfig()

    kwargs: Dict[str, Any] = {}
    if raw.get("iframe_name"):
        kwargs["iframe_name"] = str(raw["iframe_name"]).strip()
    selectors_raw = raw.get("canvas_root_selectors")
    if selectors_raw and isinstance(selectors_raw, (list, tuple)):
        kwargs["canvas_root_selectors"] = tuple(
            str(s).strip() for s in selectors_raw if str(s).strip()
        )
    for key in (
        "node_title_selector",
        "node_func_name_selector",
        "node_selector",
        "handle_selector",
        "edge_selector",
        "svg_path_selector",
    ):
        if raw.get(key):
            kwargs[key] = str(raw[key]).strip()
    if raw.get("sample_limit") is not None:
        kwargs["sample_limit"] = int(raw["sample_limit"])
    if raw.get("html_truncate") is not None:
        kwargs["html_truncate"] = int(raw["html_truncate"])

    return InspectorConfig(**kwargs) if kwargs else InspectorConfig()


__all__ = ["load_flow_canvas_inspector_config"]
