"""
choose_best_input_target — fill 输入框纠偏（2A）。输入/输出见 SKILL.md entrypoints。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from ui_dom_helpers import choose_best_input_target  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser(description="将语义节点纠偏为最佳输入控件")
    parser.add_argument("--input", required=True)
    parser.add_argument("--output", required=True)
    args = parser.parse_args()

    payload = json.loads(Path(args.input).read_text(encoding="utf-8"))
    semantic_dom = payload.get("semantic_dom", [])
    base_node_index = payload.get("base_node_index", 0)
    intent = payload.get("intent", "")
    expected_text = payload.get("expected_text", "")

    result = choose_best_input_target(
        semantic_dom, base_node_index, intent, expected_text
    )

    Path(args.output).write_text(
        json.dumps({"result": result}, ensure_ascii=False),
        encoding="utf-8",
    )


if __name__ == "__main__":
    main()
