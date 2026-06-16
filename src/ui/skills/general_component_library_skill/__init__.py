"""
general_component_library_skill — 通用组件库 DOM 技能包。

【何时启用】
- 被测页面使用 Ant Design / Element UI(Plus) / Naive UI 等组件库
- 用例步骤涉及下拉、树、复选框、行内开关等 LLM 难以一次选对节点的交互
- element_resolver 已注入 run_script_executor 且 SKILL.md entrypoints 已配置

【不负责】简单 click/fill（唯一按钮、单一输入框）—— 由 LLM 格式一直接返回 node_index。
"""
