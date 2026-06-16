"""build_tree_checkbox_selector — 树内勾选 XPath（2B）。见 SKILL.md。"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from ui_dom_helpers import build_tree_checkbox_selector  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser(description="树勾选场景 selector 候选生成")
    parser.add_argument("--input", required=True)
    parser.add_argument("--output", required=True)
    args = parser.parse_args()

    payload = json.loads(Path(args.input).read_text(encoding="utf-8"))
    semantic_dom = payload.get("semantic_dom", [])
    intent = payload.get("intent", "")
    target_text = payload.get("target_text", "")

    result = build_tree_checkbox_selector(semantic_dom, intent, target_text)

    Path(args.output).write_text(
        json.dumps({"result": result}, ensure_ascii=False),
        encoding="utf-8",
    )


if __name__ == "__main__":
    main()
