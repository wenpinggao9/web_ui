"""find_switch_in_row — 表格行内开关定位（2A）。见 SKILL.md。"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from ui_dom_helpers import find_switch_in_row  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser(description="在表格行内定位 switch/toggle 节点")
    parser.add_argument("--input", required=True)
    parser.add_argument("--output", required=True)
    args = parser.parse_args()

    payload = json.loads(Path(args.input).read_text(encoding="utf-8"))
    semantic_dom = payload.get("semantic_dom", [])
    intent = payload.get("intent", "")

    result = find_switch_in_row(semantic_dom, intent)

    Path(args.output).write_text(
        json.dumps({"result": result}, ensure_ascii=False),
        encoding="utf-8",
    )


if __name__ == "__main__":
    main()
