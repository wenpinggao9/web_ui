"""
示例：自定义功能模块导航映射。

用法：
  cp config/feature_selectors.example.py config/my_feature_selectors.py
  # 编辑 my_feature_selectors.py 后，在 settings.yaml 设置：
  #   ui_automation.feature_mapping_file: "config/my_feature_selectors.py"
"""

FEATURE_SELECTORS = {
    "示例模块": {
        "menu": "a:has-text('示例模块'), [role='menuitem']:has-text('示例模块')",
        "submenus": {
            "子页面": "a:has-text('子页面')",
        },
    },
}

__all__ = ["FEATURE_SELECTORS"]
