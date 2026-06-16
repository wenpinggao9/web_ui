"""UI 动作类型：基础动作 + 工作流画布（Flow Canvas）独立集合。"""

# 工作流画布专项（与 click/fill 等隔离，由 ActionDispatcher 旁路分发）
WORKFLOW_CANVAS_ACTIONS = frozenset(
    {
        "analyze_flow_canvas",
        "find_flow_node",
        "drag_flow_node",
        "nudge_flow_node",
        "connect_flow_nodes",
        "verify_flow_connection",
    }
)

_BASE_ALLOWED = {
    "click",
    "hover",
    "fill",
    "press",
    "goto",
    "wait",
    "upload",
    "assets",
    "assert_text",
    "assert_table",
    "assert_count",
}

ALLOWED_ACTIONS = _BASE_ALLOWED | WORKFLOW_CANVAS_ACTIONS

# 可选扩展（默认不在 ALLOWED_ACTIONS 中；enable_api_call=true 时并入）
API_CALL_ACTIONS = frozenset({"api_call"})


def get_allowed_actions(*, enable_api_call: bool = False) -> frozenset:
    """运行时允许的动作类型；api_call 仅扩展开关打开时加入。"""
    allowed = set(ALLOWED_ACTIONS)
    if enable_api_call:
        allowed |= API_CALL_ACTIONS
    return frozenset(allowed)


__all__ = [
    "ALLOWED_ACTIONS",
    "API_CALL_ACTIONS",
    "WORKFLOW_CANVAS_ACTIONS",
    "get_allowed_actions",
]
