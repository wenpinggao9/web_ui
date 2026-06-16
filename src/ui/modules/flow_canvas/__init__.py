"""Flow Canvas：只读结构采集 + 运行时统一门禁 + 能力分析。"""

from .analyzer import ConfidenceLevel, FlowCanvasAnalysis, analyze_flow_canvas
from .connector import FLOW_CANVAS_EXPERIMENTAL, connect_flow_nodes
from .executor import WorkflowCanvasExecutor, inspector_config_from_extra
from .verifier import (
    DEFAULT_WAIT_MS,
    L3Status,
    VerificationLevelCode,
    VerificationResult,
    verify_flow_connection,
)
from .connection_primitives import (
    EdgeBaseline,
    HandleDiscoveryResult,
    NodeEdgeAnchors,
    capture_edge_baseline,
    edge_baseline_from_inspection,
    compute_node_edge_anchors,
    discover_handles_for_node_text,
    discover_handles_on_node,
)
from .guard import (
    GuardFailureReason,
    GuardReason,
    GuardResult,
    ProbeResult,
    build_flow_canvas_unavailable_message,
    check_flow_canvas_prerequisites,
    probe_flow_canvas,
)
from .inspector import (
    FlowCanvasInspector,
    InspectorConfig,
    detect_canvas_root,
    inspect_flow_canvas,
    inspect_flow_canvas_structure,
    resolve_canvas_content_frame,
)
from .mover import DEFAULT_MOVE_THRESHOLD_PX, drag_flow_node, nudge_flow_node
from .node_resolver import (
    NodeResolutionResult,
    resolve_flow_node,
)
from .root_resolver import CanvasRootResolution, resolve_canvas_root

__all__ = [
    "WorkflowCanvasExecutor",
    "inspector_config_from_extra",
    "FLOW_CANVAS_EXPERIMENTAL",
    "connect_flow_nodes",
    "verify_flow_connection",
    "DEFAULT_WAIT_MS",
    "L3Status",
    "VerificationLevelCode",
    "VerificationResult",
    "EdgeBaseline",
    "capture_edge_baseline",
    "edge_baseline_from_inspection",
    "compute_node_edge_anchors",
    "discover_handles_for_node_text",
    "discover_handles_on_node",
    "HandleDiscoveryResult",
    "NodeEdgeAnchors",
    "analyze_flow_canvas",
    "FlowCanvasAnalysis",
    "ConfidenceLevel",
    "InspectorConfig",
    "FlowCanvasInspector",
    "inspect_flow_canvas",
    "inspect_flow_canvas_structure",
    "resolve_canvas_content_frame",
    "detect_canvas_root",
    "CanvasRootResolution",
    "resolve_canvas_root",
    "GuardFailureReason",
    "GuardReason",
    "GuardResult",
    "ProbeResult",
    "build_flow_canvas_unavailable_message",
    "check_flow_canvas_prerequisites",
    "probe_flow_canvas",
    "NodeResolutionResult",
    "resolve_flow_node",
    "DEFAULT_MOVE_THRESHOLD_PX",
    "drag_flow_node",
    "nudge_flow_node",
]

