"""IntentRuleEngine 集成测试"""

from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.ui.runtime.intent_rule_engine import (
    IntentRule,
    IntentRuleEngine,
    _extract_click_target,
    _extract_dropdown_option_text,
    _extract_dropdown_trigger_label,
    _extract_fill_label,
    _extract_quoted_text,
    _extract_switch_anchor,
    _extract_tree_node_click_text,
    _extract_tree_target_text,
)


# ═══════════════════════════════════════════════════════════════════
#  Fixtures
# ═══════════════════════════════════════════════════════════════════


@pytest.fixture
def engine():
    return IntentRuleEngine()


@pytest.fixture
def fake_page():
    """模拟 Playwright Page，所有 selector 均可见"""
    page = MagicMock()
    page.url = "http://localhost:3000/admin/user"
    loc = MagicMock()
    loc.count.return_value = 1
    loc.first.is_visible.return_value = True
    page.locator.return_value = loc
    return page


@pytest.fixture
def fake_page_not_found():
    """模拟 Playwright Page，所有 selector 均不可见"""
    page = MagicMock()
    page.url = "http://localhost:3000/admin/user"
    loc = MagicMock()
    loc.count.return_value = 0
    page.locator.return_value = loc
    return page


@pytest.fixture
def semantic_dom():
    """最小化语义 DOM"""
    return [{"tag": "div", "class": "el-form-item", "text": "省份", "role": ""}]


# ═══════════════════════════════════════════════════════════════════
#  1. 提取函数测试
# ═══════════════════════════════════════════════════════════════════


class TestExtractFunctions:
    def test_extract_quoted_text_double(self):
        assert _extract_quoted_text('点击"保存设置"按钮') == "保存设置"

    def test_extract_quoted_text_chinese(self):
        assert _extract_quoted_text("点击\u300c保存设置\u300d按钮") == "保存设置"

    def test_extract_quoted_text_single(self):
        assert _extract_quoted_text("点击'保存设置'按钮") == "保存设置"

    def test_extract_quoted_text_none(self):
        assert _extract_quoted_text("点击保存按钮") is None

    def test_extract_click_target_button(self):
        assert _extract_click_target("点击'保存设置'按钮") == "保存设置"

    def test_extract_click_target_option(self):
        assert _extract_click_target("点击'高级筛选'选项") == "高级筛选"

    def test_extract_dropdown_option_simple(self):
        assert _extract_dropdown_option_text("选择'广东省'") == "广东省"

    def test_extract_dropdown_option_complex(self):
        assert _extract_dropdown_option_text("点击'省份'下拉栏中的'深圳市'选项") == "深圳市"

    def test_extract_dropdown_trigger_label(self):
        assert _extract_dropdown_trigger_label("点击'省份'下拉框") == "省份"

    def test_extract_dropdown_trigger_menu(self):
        assert _extract_dropdown_trigger_label("点击'分类'下拉菜单") == "分类"

    def test_extract_fill_label(self):
        assert _extract_fill_label("在'收件人'输入框输入'测试用户'") == "收件人"

    def test_extract_fill_label_textarea(self):
        assert _extract_fill_label("在'备注信息'文本框中填写'示例文本A'") == "备注信息"

    def test_extract_tree_target_text(self):
        assert _extract_tree_target_text("勾选'组织架构'树节点") == "组织架构"

    def test_extract_tree_node_click_text(self):
        assert _extract_tree_node_click_text("展开'部门管理'树节点") == "部门管理"

    def test_extract_switch_anchor(self):
        assert _extract_switch_anchor("启用'自动审批'开关") == "自动审批"


# ═══════════════════════════════════════════════════════════════════
#  2. 规则引擎核心逻辑
# ═══════════════════════════════════════════════════════════════════


class TestRuleEngineResolve:
    def test_dropdown_option_hit(self, engine, fake_page, semantic_dom):
        result = engine.resolve(
            fake_page, "选择'广东省'", "click", semantic_dom
        )
        assert result is not None
        assert engine.last_matched_rule() == "dropdown_option"

    def test_button_click_hit(self, engine, fake_page, semantic_dom):
        result = engine.resolve(
            fake_page, "点击'保存设置'按钮", "click", semantic_dom
        )
        assert result is not None
        assert engine.last_matched_rule() == "button_click"

    def test_fill_by_label_hit(self, engine, fake_page, semantic_dom):
        result = engine.resolve(
            fake_page, "在'收件人'输入框输入'测试用户'", "fill", semantic_dom
        )
        assert result is not None
        assert engine.last_matched_rule() == "fill_by_label"

    def test_hover_hit(self, engine, fake_page, semantic_dom):
        result = engine.resolve(
            fake_page, "鼠标悬浮在'13800000000'上", "hover", semantic_dom
        )
        assert result is not None
        assert engine.last_matched_rule() == "hover"

    def test_no_match_returns_none(self, engine, fake_page, semantic_dom):
        result = engine.resolve(
            fake_page, "验证页面出现设置页列表页特征文本", "assert_text", semantic_dom
        )
        assert result is None

    def test_wrong_action_type_returns_none(self, engine, fake_page, semantic_dom):
        result = engine.resolve(
            fake_page, "点击'保存'按钮", "fill", semantic_dom
        )
        assert result is None

    def test_no_match_falls_through(self, engine, fake_page_not_found, semantic_dom):
        """验证全部候选失败时返回 None"""
        result = engine.resolve(
            fake_page_not_found, "点击'不存在的按钮'按钮", "click", semantic_dom
        )
        assert result is None

    def test_priority_more_specific_wins(self, engine, fake_page, semantic_dom):
        """dropdown_option (priority 0) 应先于 generic_text_click (priority 90)"""
        result = engine.resolve(
            fake_page, "选择'广东省'", "click", semantic_dom
        )
        assert result is not None
        assert engine.last_matched_rule() == "dropdown_option"

    def test_hit_stats_tracked(self, engine, fake_page, semantic_dom):
        engine.resolve(fake_page, "点击'保存'按钮", "click", semantic_dom)
        engine.resolve(fake_page, "点击'提交'按钮", "click", semantic_dom)
        assert engine.hit_stats.get("button_click", 0) == 2

    def test_empty_intent_returns_none(self, engine, fake_page, semantic_dom):
        assert engine.resolve(fake_page, "", "click", semantic_dom) is None
        assert engine.resolve(fake_page, "点击", "", semantic_dom) is None
        assert engine.resolve(fake_page, "点击", "click", []) is None


# ═══════════════════════════════════════════════════════════════════
#  3. 规则优先级冲突测试
# ═══════════════════════════════════════════════════════════════════


class TestRulePriority:
    def test_dropdown_trigger_before_generic_click(self, engine, fake_page, semantic_dom):
        """下拉触发器 (priority 10) 应先于通用点击 (priority 90)"""
        result = engine.resolve(
            fake_page, "点击'省份'下拉框", "click", semantic_dom
        )
        assert result is not None
        assert engine.last_matched_rule() == "dropdown_trigger"

    def test_tree_checkbox_before_checkbox(self, engine, fake_page, semantic_dom):
        """树复选框 (priority 40) 应先于普通复选框 (priority 50)"""
        result = engine.resolve(
            fake_page, "勾选'组织架构'树节点", "click", semantic_dom
        )
        assert result is not None
        assert engine.last_matched_rule() == "tree_checkbox"


# ═══════════════════════════════════════════════════════════════════
#  4. ActionDispatcher 集成测试
# ═══════════════════════════════════════════════════════════════════


class TestActionDispatcherRuleEngineIntegration:
    def test_rule_engine_param_passed(self, fake_page):
        """验证 rule_engine 参数传递到 ActionDispatcher"""
        from src.ui.modules.action_dispatcher import ActionDispatcher
        engine = IntentRuleEngine()
        dispatcher = ActionDispatcher(page=fake_page, rule_engine=engine)
        assert dispatcher.rule_engine is engine

    def test_rule_engine_none_no_error(self, fake_page):
        """rule_engine 为 None 时不报错"""
        from src.ui.modules.action_dispatcher import ActionDispatcher
        dispatcher = ActionDispatcher(page=fake_page, rule_engine=None)
        assert dispatcher.rule_engine is None

    def test_maybe_write_cache_rule_type(self, fake_page):
        """规则引擎来源时 selector_type 为 rule"""
        from src.ui.modules.action_dispatcher import ActionDispatcher
        from src.ui.runtime.selector_memory import SelectorMemory

        memory = SelectorMemory()
        engine = IntentRuleEngine()
        dispatcher = ActionDispatcher(
            page=fake_page, selector_memory=memory, rule_engine=engine,
        )
        action = {
            "type": "click",
            "intent": "保存设置",
            "_selector_from_rule_engine": True,
        }
        dispatcher._maybe_write_cache(action, ".save-btn")
        key = "/admin/user|click|保存设置"
        assert memory._store[key]["selector_type"] == "rule"


# ═══════════════════════════════════════════════════════════════════
#  5. 端到端模拟：规则引擎命中 → 回退到 LLM
# ═══════════════════════════════════════════════════════════════════


class TestEndToEnd:
    def test_rule_engine_hit_skips_llm_candidates(self, fake_page, semantic_dom):
        """规则引擎命中时返回确定性 selector，无需 LLM"""
        engine = IntentRuleEngine()
        result = engine.resolve(fake_page, "选择'广东省'", "click", semantic_dom)
        assert result is not None
        # 验证返回的是 role=option 类 selector
        assert "option" in result.lower() or "option" in result

    def test_rule_engine_miss_returns_none(self, fake_page_not_found, semantic_dom):
        """规则引擎未命中时返回 None，由调用方回退到 LLM"""
        engine = IntentRuleEngine()
        result = engine.resolve(
            fake_page_not_found, "验证页面出现特征文本", "assert_text", semantic_dom
        )
        assert result is None

    def test_full_lifecycle_rule_then_memory(self, fake_page, semantic_dom):
        """规则引擎命中 → 写记忆库 → 下次记忆库命中"""
        from src.ui.runtime.selector_memory import SelectorMemory
        from src.ui.runtime.selector_cache import SelectorCache

        engine = IntentRuleEngine()
        memory = SelectorMemory()
        cache = SelectorCache()

        # 步骤 1：规则引擎命中
        selector = engine.resolve(
            fake_page, "选择'广东省'", "click", semantic_dom
        )
        assert selector is not None

        # 步骤 2：写 cache + memory
        action = {"type": "click", "intent": "选择'广东省'", "_selector_from_rule_engine": True}
        cache.put("http://localhost:3000/admin/user", "click", "选择'广东省'", selector)
        memory.put("/admin/user", "click", "选择'广东省'", selector,
                   selector_type="rule", component_library="unknown")

        # 步骤 3：下次 cache 命中
        cached = cache.lookup(fake_page, "http://localhost:3000/admin/user", "click", "选择'广东省'")
        assert cached == selector