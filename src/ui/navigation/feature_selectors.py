"""
Feature selectors mapping — 业务模块名 → 菜单/子菜单 Playwright 选择器。

默认空映射；接入新项目时请：
  1. 在本文件填写 FEATURE_SELECTORS，或
  2. 复制 config/feature_selectors.example.py 为自定义模块，并在 settings.yaml 中设置
     ui_automation.feature_mapping_file 指向该文件。

格式：
    "模块名": {
        "menu": "侧栏一级菜单 selector",
        "submenus": {
            "子模块名": "子菜单 selector",
        },
    }

登录后 navigator 会合并「页面扫描缓存」与这里的静态映射（静态优先）。
"""

FEATURE_SELECTORS: dict = {
    "首页": {
        "menu": "a:has-text('首页'), [role='menuitem']:has-text('首页')",
        "submenus": {},
    },
}

__all__ = ["FEATURE_SELECTORS"]
