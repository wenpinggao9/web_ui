"""choose_best_checkbox_target — 复选框纠偏（2A）。见 SKILL.md。"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from ui_dom_helpers import build_checkbox_selector, find_nodes_by_text  # noqa: E402,F401


def main() -> None:
    parser = argparse.ArgumentParser(description="就近纠偏到 checkbox 节点")
    parser.add_argument("--input", required=True)
    parser.add_argument("--output", required=True)
    args = parser.parse_args()

    payload = json.loads(Path(args.input).read_text(encoding="utf-8"))
    semantic_dom = payload.get("semantic_dom", [])
    base_node_index = payload.get("base_node_index", 0)
    intent = payload.get("intent", "")

    result = base_node_index

    for idx, node in enumerate(semantic_dom):
        cls = (node.get("class") or "").lower()
        role = (node.get("role") or "").lower()
        if "checkbox" in cls or role == "checkbox":
            if (
                abs(idx - base_node_index) < abs(result - base_node_index)
                or result == base_node_index
            ):
                result = idx

    Path(args.output).write_text(
        json.dumps({"result": result}, ensure_ascii=False),
        encoding="utf-8",
    )


if __name__ == "__main__":
    main()
