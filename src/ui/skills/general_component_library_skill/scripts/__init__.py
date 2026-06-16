"""
技能可执行脚本目录（general_component_library_skill/scripts）。

【何时触发】
  用例步骤 fill/click → dom_capture → element_resolver 调 LLM
  → LLM 返回 use_skill 或 intent 关键词命中组件类型时进入技能分发。

【两类脚本】
  2A（节点选择）：choose_best_* / find_switch_in_row
    - 运行时子进程执行，返回 int node_index
  2B（Selector 构建）：build_*_selector
    - 运行时主路径不执行 .py，由 SKILL.md 结构 + LLM 出 XPath
    - .py 仅供调试：python build_*.py --input in.json --output out.json

【最终交给 Playwright】
  - 2A：{node_index, reason, confidence}
  - 2B：{node_index, recommended_selector, component_library, reason, confidence}
  - action_dispatcher 优先 locator(recommended_selector)，否则按 node_index 定位

【完整链路例子】新建条目 — 选分类标签「选项A」
  步骤1 click "点击分类标签下拉框"     → build_el_select_trigger_selector (2B) → click(wrapper XPath)
  步骤2 click "选择「选项A」选项"        → build_dropdown_option_selector (2B)  → click(option XPath)
  步骤3 fill  "在条目名称输入框填测试条目" → choose_best_input_target (2A)        → fill(node_index)
"""
