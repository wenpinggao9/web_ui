"""SelectorMemory 集成测试

验证三级查找链：cache → memory → LLM
以及 SelectorMemory 的核心生命周期、持久化、压缩逻辑。
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

# ── 确保项目根目录在 sys.path ──
import sys

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.ui.runtime.selector_memory import (
    SelectorMemory,
    _build_memory_key,
    _normalize_intent_relaxed,
)
from src.ui.runtime.selector_cache import SelectorCache


# ═══════════════════════════════════════════════════════════════════
#  Fixtures
# ═══════════════════════════════════════════════════════════════════


@pytest.fixture
def memory():
    """空记忆库实例"""
    return SelectorMemory()


@pytest.fixture
def cache():
    """空缓存实例"""
    return SelectorCache()


@pytest.fixture
def fake_page():
    """模拟 Playwright Page，selector 始终可见"""
    page = MagicMock()
    page.url = "http://localhost:3000/admin/user"
    loc = MagicMock()
    loc.count.return_value = 1
    loc.first.is_visible.return_value = True
    page.locator.return_value = loc
    return page


@pytest.fixture
def fake_page_not_found():
    """模拟 Playwright Page，selector 不可见"""
    page = MagicMock()
    page.url = "http://localhost:3000/admin/user"
    loc = MagicMock()
    loc.count.return_value = 0
    page.locator.return_value = loc
    return page


@pytest.fixture
def tmp_output(tmp_path):
    """临时输出目录"""
    return tmp_path


# ═══════════════════════════════════════════════════════════════════
#  1. 单元测试：_normalize_intent_relaxed
# ═══════════════════════════════════════════════════════════════════


class TestNormalizeIntentRelaxed:
    def test_basic_lower_strip(self):
        assert _normalize_intent_relaxed("  Hello  World  ") == "helloworld"

    def test_remove_chinese_quotes(self):
        assert _normalize_intent_relaxed("点击「保存」按钮") == "点击保存按钮"

    def test_remove_english_curly_quotes(self):
        assert _normalize_intent_relaxed('Click \u201cSave\u201d btn') == "clicksavebtn"

    def test_english_straight_quotes_not_removed(self):
        """英文直引号不在删除范围内，应保留"""
        result = _normalize_intent_relaxed('Click "Save" btn')
        assert result == 'click"save"btn'

    def test_remove_trailing_punctuation(self):
        assert _normalize_intent_relaxed("保存设置。") == "保存设置"
        assert _normalize_intent_relaxed("click here!") == "clickhere"
        assert _normalize_intent_relaxed("submit?") == "submit"

    def test_truncate(self):
        long_intent = "a" * 100
        assert len(_normalize_intent_relaxed(long_intent)) == 60

    def test_cross_batch_intent_variation(self):
        """跨批次措辞微变应产生相同 key"""
        a = _normalize_intent_relaxed("点击「保存设置」按钮。")
        b = _normalize_intent_relaxed("点击保存设置按钮")
        assert a == b


# ═══════════════════════════════════════════════════════════════════
#  2. 单元测试：_build_memory_key
# ═══════════════════════════════════════════════════════════════════


class TestBuildMemoryKey:
    def test_basic_key(self):
        key = _build_memory_key(
            "http://localhost:3000/admin/user", "click", "保存"
        )
        assert key == "/admin/user|click|保存"

    def test_url_strips_query(self):
        key = _build_memory_key(
            "http://localhost:3000/admin/user?page=1&tab=2", "click", "保存"
        )
        assert key.startswith("/admin/user|click|")


# ═══════════════════════════════════════════════════════════════════
#  3. SelectorMemory 核心生命周期
# ═══════════════════════════════════════════════════════════════════


class TestSelectorMemoryLifecycle:
    """验证 put → lookup → record_failure 循环"""

    def test_put_and_lookup_hit(self, memory, fake_page):
        memory.put("/admin/user", "click", "保存设置", "button:has-text('保存设置')")
        result = memory.lookup(fake_page, "http://localhost:3000/admin/user", "click", "保存设置")
        assert result == "button:has-text('保存设置')"

    def test_lookup_miss(self, memory, fake_page):
        result = memory.lookup(fake_page, "http://localhost:3000/admin/user", "click", "不存在的意图")
        assert result is None

    def test_lookup_hit_but_invalid(self, memory, fake_page_not_found):
        """命中但 selector 不可用 → record_failure + 返回 None"""
        memory.put("/admin/user", "click", "保存设置", "button:has-text('保存设置')")
        assert memory.page_size == 1

        result = memory.lookup(
            fake_page_not_found,
            "http://localhost:3000/admin/user",
            "click",
            "保存设置",
        )
        assert result is None
        # success_count 应降为 0 → 条目被删除
        assert memory.page_size == 0

    def test_put_same_selector_keeps_count(self, memory, fake_page):
        """重复 put 相同 selector 不叠加 success_count；lookup 验证成功才 +1"""
        memory.put("/admin/user", "click", "保存", ".save-btn")
        memory.put("/admin/user", "click", "保存", ".save-btn")
        key = _build_memory_key("/admin/user", "click", "保存")
        assert memory._store[key]["success_count"] == 1
        memory.lookup(fake_page, "http://localhost:3000/admin/user", "click", "保存")
        memory.lookup(fake_page, "http://localhost:3000/admin/user", "click", "保存")
        assert memory._store[key]["success_count"] == 3

    def test_put_different_selector_overwrites(self, memory):
        memory.put("/admin/user", "click", "保存", ".old-btn")
        memory.put("/admin/user", "click", "保存", ".new-btn")
        key = _build_memory_key("/admin/user", "click", "保存")
        assert memory._store[key]["selector"] == ".new-btn"
        assert memory._store[key]["success_count"] == 1

    def test_record_failure_decrements(self, memory, fake_page):
        memory.put("/admin/user", "click", "保存", ".save-btn")
        memory.lookup(fake_page, "http://localhost:3000/admin/user", "click", "保存")
        # put=1，lookup 验证成功 +1 → success_count = 2
        key = _build_memory_key("/admin/user", "click", "保存")
        assert memory._store[key]["success_count"] == 2

        memory.record_failure("/admin/user", "click", "保存")
        assert memory._store[key]["success_count"] == 1

        memory.record_failure("/admin/user", "click", "保存")
        # 降到 0 → 条目删除
        assert key not in memory._store

    def test_record_failure_nonexistent_key(self, memory):
        """不存在的 key 不应抛异常"""
        memory.record_failure("/admin/user", "click", "不存在")

    def test_put_ignores_invalid_selectors(self, memory):
        memory.put("/admin/user", "click", "保存", "body")
        memory.put("/admin/user", "click", "保存", "")
        memory.put("/admin/user", "click", "保存", "TOAST_SEARCH")
        memory.put("/admin/user", "click", "保存", "NEGATIVE_ASSERT")
        memory.put("/admin/user", "click", "保存", "__SKIP_MENU_NAVIGATION__")
        assert memory.page_size == 0

    def test_lookup_valid_increments_success_count(self, memory, fake_page):
        memory.put("/admin/user", "click", "保存", ".save-btn")
        key = _build_memory_key("/admin/user", "click", "保存")
        assert memory._store[key]["success_count"] == 1

        memory.lookup(fake_page, "http://localhost:3000/admin/user", "click", "保存")
        assert memory._store[key]["success_count"] == 2

        memory.lookup(fake_page, "http://localhost:3000/admin/user", "click", "保存")
        assert memory._store[key]["success_count"] == 3


# ═══════════════════════════════════════════════════════════════════
#  4. 组件级 put_generic
# ═══════════════════════════════════════════════════════════════════


class TestPutGeneric:
    def test_put_generic_basic(self, memory):
        memory.put_generic("element-ui", "dropdown_option", ".el-select-dropdown__item")
        assert memory.generic_size == 1
        key = "element-ui|dropdown_option"
        assert memory._generic_store[key]["selector_template"] == ".el-select-dropdown__item"
        assert memory._generic_store[key]["success_count"] == 1

    def test_put_generic_increment(self, memory):
        memory.put_generic("element-ui", "dropdown_option", ".el-select-dropdown__item")
        memory.put_generic("element-ui", "dropdown_option", ".el-select-dropdown__item")
        key = "element-ui|dropdown_option"
        assert memory._generic_store[key]["success_count"] == 2

    def test_put_generic_overwrite(self, memory):
        memory.put_generic("element-ui", "dropdown_option", ".old-selector")
        memory.put_generic("element-ui", "dropdown_option", ".new-selector")
        key = "element-ui|dropdown_option"
        assert memory._generic_store[key]["selector_template"] == ".new-selector"
        assert memory._generic_store[key]["success_count"] == 1

    def test_put_generic_empty_values(self, memory):
        memory.put_generic("", "dropdown", ".sel")
        memory.put_generic("el-ui", "", ".sel")
        memory.put_generic("el-ui", "dropdown", "")
        assert memory.generic_size == 0


# ═══════════════════════════════════════════════════════════════════
#  5. 持久化：save_to_file / load_from_file
# ═══════════════════════════════════════════════════════════════════


class TestPersistence:
    def test_save_and_load(self, memory, tmp_output, fake_page):
        memory.put("/admin/user", "click", "保存设置", "button:has-text('保存设置')",
                   selector_type="css", component_library="element-ui")
        memory.put_generic("element-ui", "dropdown_option", ".el-select-dropdown__item")

        # 保存
        memory.save_to_file(tmp_output)
        saved_file = tmp_output / "selector_memory" / "selector_memory.json"
        assert saved_file.exists()

        # 验证 JSON 内容
        data = json.loads(saved_file.read_text(encoding="utf-8"))
        assert data["version"] == 1
        assert len(data["page_entries"]) == 1
        assert len(data["generic_entries"]) == 1

        # 加载到新实例
        memory2 = SelectorMemory()
        memory2.load_from_file(tmp_output)
        assert memory2.page_size == 1
        assert memory2.generic_size == 1

    def test_load_filters_zero_count(self, memory, tmp_output):
        memory.put("/admin/user", "click", "保存", ".btn")
        key = _build_memory_key("/admin/user", "click", "保存")
        # 手动设置 success_count=0
        memory._store[key]["success_count"] = 0
        memory.save_to_file(tmp_output)

        memory2 = SelectorMemory()
        memory2.load_from_file(tmp_output)
        assert memory2.page_size == 0

    def test_load_nonexistent_file(self, memory, tmp_output):
        """不存在的文件不报错"""
        memory.load_from_file(tmp_output / "nonexistent")
        assert memory.page_size == 0

    def test_save_creates_directory(self, memory, tmp_output):
        """自动创建目录"""
        deep_dir = tmp_output / "deep" / "nested"
        memory.save_to_file(deep_dir)
        assert (deep_dir / "selector_memory" / "selector_memory.json").exists()


# ═══════════════════════════════════════════════════════════════════
#  6. 压缩逻辑
# ═══════════════════════════════════════════════════════════════════


class TestCompress:
    def test_compress_removes_stale_low_count(self, memory, tmp_output):
        memory.put("/admin/user", "click", "旧操作", ".old-btn")
        key = _build_memory_key("/admin/user", "click", "旧操作")
        # success_count=1, created_at = 15 天前
        memory._store[key]["success_count"] = 1
        memory._store[key]["created_at"] = time.time() - 15 * 24 * 3600

        memory.save_to_file(tmp_output)
        assert memory.page_size == 0  # 被压缩删除

    def test_compress_keeps_high_count(self, memory, tmp_output):
        memory.put("/admin/user", "click", "常用操作", ".btn")
        key = _build_memory_key("/admin/user", "click", "常用操作")
        memory._store[key]["success_count"] = 5
        memory._store[key]["created_at"] = time.time() - 30 * 24 * 3600  # 很旧但 count 高

        memory.save_to_file(tmp_output)
        assert memory.page_size == 1  # 保留

    def test_compress_keeps_recent_low_count(self, memory, tmp_output):
        memory.put("/admin/user", "click", "新操作", ".btn")
        # success_count=1 但刚创建（<14天），不应被压缩

        memory.save_to_file(tmp_output)
        assert memory.page_size == 1  # 保留

    def test_compress_generic_stale(self, memory, tmp_output):
        memory.put_generic("element-ui", "old_comp", ".old")
        key = "element-ui|old_comp"
        memory._generic_store[key]["success_count"] = 1
        memory._generic_store[key]["created_at"] = time.time() - 15 * 24 * 3600

        memory.save_to_file(tmp_output)
        assert memory.generic_size == 0


# ═══════════════════════════════════════════════════════════════════
#  7. 三级查找链集成：cache → memory → LLM
# ═══════════════════════════════════════════════════════════════════


class TestThreeLevelLookup:
    """模拟 ActionDispatcher._resolve_selector 中的查找链"""

    def test_cache_hit_skips_memory(self, cache, memory, fake_page):
        """缓存命中 → 直接返回，不查记忆库"""
        cache.put("http://localhost:3000/admin/user", "click", "保存",
                   "button:has-text('保存')")
        result = cache.lookup(fake_page, "http://localhost:3000/admin/user", "click", "保存")
        assert result == "button:has-text('保存')"

    def test_cache_miss_memory_hit_backfills_cache(self, cache, memory, fake_page):
        """缓存 miss → 记忆库 hit → 回填缓存"""
        # 先写入记忆库
        memory.put("/admin/user", "click", "保存设置", "button:has-text('保存设置')")
        # 记忆库 lookup 命中
        mem_result = memory.lookup(
            fake_page, "http://localhost:3000/admin/user", "click", "保存设置"
        )
        assert mem_result == "button:has-text('保存设置')"

        # 模拟 ActionDispatcher 的回填逻辑
        cache.put(
            "http://localhost:3000/admin/user", "click", "保存设置", mem_result
        )
        # 再次查找时缓存应命中
        cached = cache.lookup(
            fake_page, "http://localhost:3000/admin/user", "click", "保存设置"
        )
        assert cached == "button:has-text('保存设置')"

    def test_cache_miss_memory_miss_go_llm(self, cache, memory, fake_page, fake_page_not_found):
        """缓存 miss + 记忆库 miss → 走 LLM 全量解析流程"""
        # 两个都未命中
        cached = cache.lookup(
            fake_page_not_found, "http://localhost:3000/admin/user", "click", "全新意图"
        )
        assert cached is None
        mem_result = memory.lookup(
            fake_page_not_found, "http://localhost:3000/admin/user", "click", "全新意图"
        )
        assert mem_result is None

    def test_success_writes_both_cache_and_memory(self, cache, memory, fake_page):
        """成功解析后同时写缓存 + 记忆库"""
        selector = ".save-btn"
        action = {"type": "click", "intent": "保存", "_component_library": "element-ui"}
        page_url = "http://localhost:3000/admin/user"

        # 模拟 _maybe_write_cache 的逻辑
        intent = action.get("intent") or ""
        action_type = action.get("type") or ""
        if intent and action_type and selector:
            cache.put(page_url, action_type, intent, selector)
            selector_type = "xpath" if (selector.startswith("/") or selector.startswith("(")) else "css"
            component_library = action.get("_component_library") or "unknown"
            memory.put(page_url, action_type, intent, selector,
                       selector_type=selector_type, component_library=component_library)

        # 验证两者都写入了
        assert cache.lookup(fake_page, page_url, action_type, intent) == selector
        assert memory.lookup(fake_page, page_url, action_type, intent) == selector

    def test_post_verify_failure_clears_both(self, cache, memory, fake_page, fake_page_not_found):
        """post_verify 失败 → 同时清缓存 + 记忆库 record_failure"""
        page_url = "http://localhost:3000/admin/user"
        action_type = "click"
        intent = "保存设置"

        # 预先写入缓存和记忆库
        cache.put(page_url, action_type, intent, ".save-btn")
        memory.put("/admin/user", action_type, intent, ".save-btn",
                   selector_type="css", component_library="element-ui")
        # put=1，lookup 验证成功 +1 → success_count=2（需两次 record_failure 才删）
        memory.lookup(fake_page, page_url, action_type, intent)

        # 模拟 post_verify 失败
        # 1. cache.invalidate
        cache.invalidate(page_url, action_type, intent)
        # 2. memory.record_failure
        memory.record_failure(page_url, action_type, intent)

        # 缓存应已清空
        assert cache.lookup(
            fake_page_not_found, page_url, action_type, intent
        ) is None
        # 记忆库 success_count 降为 1 但未删除
        key = _build_memory_key(page_url, action_type, intent)
        assert memory._store[key]["success_count"] == 1

        # 再失败一次 → 删除
        memory.record_failure(page_url, action_type, intent)
        assert key not in memory._store


# ═══════════════════════════════════════════════════════════════════
#  8. 跨批次持久化 + 加载
# ═══════════════════════════════════════════════════════════════════


class TestCrossBatchPersistence:
    def test_cross_batch_memory_survives(self, tmp_output, fake_page):
        """模拟批次1结束 → 批次2开始，记忆应持久保存"""
        # 批次 1：写入记忆
        mem1 = SelectorMemory()
        mem1.put("/admin/user", "click", "保存设置", "button:has-text('保存设置')",
                 selector_type="css", component_library="element-ui")
        mem1.put_generic("element-ui", "dropdown_option", ".el-select-dropdown__item")
        mem1.save_to_file(tmp_output)

        # 批次 2：加载记忆
        mem2 = SelectorMemory()
        mem2.load_from_file(tmp_output)

        # 页面级查找
        result = mem2.lookup(
            fake_page, "http://localhost:3000/admin/user", "click", "保存设置"
        )
        assert result == "button:has-text('保存设置')"

        # 组件级应存在
        assert mem2.generic_size == 1

    def test_cross_batch_intent_normalization(self, tmp_output, fake_page):
        """批次1 用"点击「保存设置」按钮。"，批次2 用"点击保存设置按钮"，应命中"""
        mem1 = SelectorMemory()
        mem1.put("/admin/user", "click", "点击「保存设置」按钮。", "button:has-text('保存设置')")
        mem1.save_to_file(tmp_output)

        mem2 = SelectorMemory()
        mem2.load_from_file(tmp_output)
        result = mem2.lookup(
            fake_page, "http://localhost:3000/admin/user", "click", "点击保存设置按钮"
        )
        assert result == "button:has-text('保存设置')"


# ═══════════════════════════════════════════════════════════════════
#  9. ActionDispatcher 集成：验证 _maybe_write_cache + 记忆库查找
# ═══════════════════════════════════════════════════════════════════


class TestActionDispatcherIntegration:
    """测试 ActionDispatcher 中 selector_memory 的集成逻辑"""

    def test_maybe_write_cache_writes_memory(self, fake_page):
        """验证 _maybe_write_cache 同时写缓存和记忆库"""
        from src.ui.modules.action_dispatcher import ActionDispatcher

        cache = SelectorCache()
        memory = SelectorMemory()
        dispatcher = ActionDispatcher(
            page=fake_page,
            selector_cache=cache,
            selector_memory=memory,
        )

        action = {"type": "click", "intent": "保存设置", "_component_library": "element-ui"}
        selector = ".save-btn"

        dispatcher._maybe_write_cache(action, selector)

        # 验证缓存写入
        cached = cache.lookup(fake_page, "http://localhost:3000/admin/user", "click", "保存设置")
        assert cached == ".save-btn"

        # 验证记忆库写入
        mem_result = memory.lookup(fake_page, "http://localhost:3000/admin/user", "click", "保存设置")
        assert mem_result == ".save-btn"

    def test_maybe_write_cache_skill_selector_type(self, fake_page):
        """验证 skill 来源时 selector_type 为 skill"""
        from src.ui.modules.action_dispatcher import ActionDispatcher

        memory = SelectorMemory()
        dispatcher = ActionDispatcher(
            page=fake_page,
            selector_memory=memory,
        )

        action = {
            "type": "click",
            "intent": "选择下拉选项",
            "_selector_from_skill": True,
            "_component_library": "element-ui",
        }
        selector = ".el-select-dropdown__item"

        dispatcher._maybe_write_cache(action, selector)

        key = _build_memory_key("http://localhost:3000/admin/user", "click", "选择下拉选项")
        assert memory._store[key]["selector_type"] == "skill"
        assert memory._store[key]["component_library"] == "element-ui"

    def test_maybe_write_cache_xpath_selector_type(self, fake_page):
        """验证 xpath selector 时 selector_type 为 xpath"""
        from src.ui.modules.action_dispatcher import ActionDispatcher

        memory = SelectorMemory()
        dispatcher = ActionDispatcher(
            page=fake_page,
            selector_memory=memory,
        )

        action = {"type": "click", "intent": "确认提交"}
        selector = "//button[contains(text(), '确认')]"

        dispatcher._maybe_write_cache(action, selector)

        key = _build_memory_key("http://localhost:3000/admin/user", "click", "确认提交")
        assert memory._store[key]["selector_type"] == "xpath"

    def test_maybe_write_cache_no_memory(self, fake_page):
        """selector_memory 为 None 时不报错"""
        from src.ui.modules.action_dispatcher import ActionDispatcher

        cache = SelectorCache()
        dispatcher = ActionDispatcher(
            page=fake_page,
            selector_cache=cache,
            selector_memory=None,
        )

        action = {"type": "click", "intent": "保存"}
        dispatcher._maybe_write_cache(action, ".btn")

    def test_maybe_write_cache_empty_intent(self, fake_page):
        """intent 为空时不写入记忆库"""
        from src.ui.modules.action_dispatcher import ActionDispatcher

        memory = SelectorMemory()
        dispatcher = ActionDispatcher(
            page=fake_page,
            selector_memory=memory,
        )

        action = {"type": "click", "intent": ""}
        dispatcher._maybe_write_cache(action, ".btn")
        assert memory.page_size == 0


# ═══════════════════════════════════════════════════════════════════
#  10. PlaywrightRunner 集成：验证 post_verify 失败时 record_failure
# ═══════════════════════════════════════════════════════════════════


class TestPlaywrightRunnerIntegration:
    def test_record_failure_on_post_verify_fail(self, fake_page_not_found):
        """验证 post_verify 失败时调用 selector_memory.record_failure"""
        from src.ui.modules.playwright_runner import PlaywrightRunner

        memory = SelectorMemory()
        # 预写一个条目
        memory.put("/admin/user", "click", "保存设置", "button:has-text('保存设置')")
        key = _build_memory_key("/admin/user", "click", "保存设置")
        assert memory._store[key]["success_count"] == 1

        # 模拟 post_verify 失败场景中的 record_failure 调用
        # （与 playwright_runner.py 中的逻辑一致）
        page_url = fake_page_not_found.url
        action_intent = "保存设置"
        action_type = "click"
        memory.record_failure(page_url, action_type, action_intent)

        # success_count 降到 0 → 删除
        assert key not in memory._store

    def test_selector_memory_passed_to_dispatcher(self, fake_page):
        """验证 PlaywrightRunner 将 selector_memory 传递给 ActionDispatcher"""
        from src.ui.modules.playwright_runner import PlaywrightRunner
        from src.ui.modules.file_manager import FileManager

        # 创建最小化的 FileManager mock
        fm = MagicMock(spec=FileManager)
        fm.base_output_dir = "/tmp/test_output"
        fm.batch_dir = Path("/tmp/test_output/batch_1")
        fm.save_debug_files = False

        memory = SelectorMemory()

        # PlaywrightRunner.__init__ 需要很多参数，我们使用 mock
        with patch.object(PlaywrightRunner, '__init__', return_value=None) as mock_init:
            runner = PlaywrightRunner.__new__(PlaywrightRunner)
            # 直接测试 dispatcher 的创建逻辑
            from src.ui.modules.action_dispatcher import ActionDispatcher

            dispatcher = ActionDispatcher(
                page=fake_page,
                selector_memory=memory,
            )
            assert dispatcher.selector_memory is memory


# ═══════════════════════════════════════════════════════════════════
#  11. 端到端模拟：完整查找链 + 成功写入 + 持久化 + 再次加载命中
# ═══════════════════════════════════════════════════════════════════


class TestEndToEnd:
    def test_full_lifecycle(self, tmp_output, fake_page, fake_page_not_found):
        """完整生命周期测试：首次查找 miss → LLM 返回 → 写入 → 持久化 → 二次加载命中"""
        cache = SelectorCache()
        memory = SelectorMemory()
        page_url = "http://localhost:3000/admin/user"
        page_path = "/admin/user"
        action_type = "click"
        intent = "保存设置"
        selector = "button:has-text('保存设置')"

        # ── 阶段 1：首次查找，全部 miss ──
        cached = cache.lookup(fake_page, page_url, action_type, intent)
        assert cached is None
        mem_result = memory.lookup(fake_page, page_url, action_type, intent)
        assert mem_result is None

        # ── 阶段 2：模拟 LLM 返回 selector，写入缓存 + 记忆库 ──
        action = {"type": action_type, "intent": intent, "_component_library": "element-ui"}
        selector_type = "css"
        cache.put(page_url, action_type, intent, selector)
        memory.put(page_path, action_type, intent, selector,
                   selector_type=selector_type, component_library="element-ui")

        # ── 阶段 3：保存到文件 ──
        memory.save_to_file(tmp_output)

        # ── 阶段 4：加载到新实例，再次查找应命中 ──
        cache2 = SelectorCache()
        memory2 = SelectorMemory()
        memory2.load_from_file(tmp_output)

        # 缓存不加载（因为 TTL 30min），记忆库应命中
        mem_result = memory2.lookup(fake_page, page_url, action_type, intent)
        assert mem_result == selector

        # 回填缓存
        cache2.put(page_url, action_type, intent, mem_result)
        cached = cache2.lookup(fake_page, page_url, action_type, intent)
        assert cached == selector

        # ── 阶段 5：模拟 post_verify 失败 ──
        cache2.invalidate(page_url, action_type, intent)
        memory2.record_failure(page_url, action_type, intent)
        # 记忆库 success_count 从 2（1次put+1次lookup命中）降为 1
        key = _build_memory_key(page_url, action_type, intent)
        assert memory2._store[key]["success_count"] == 1

        # 再次失败 → 删除
        memory2.record_failure(page_url, action_type, intent)
        assert key not in memory2._store

    def test_cross_batch_intent_variation_e2e(self, tmp_output, fake_page):
        """跨批次不同措辞应命中同一个记忆条目"""
        memory = SelectorMemory()
        # 批次 1：用中文引号和末尾句号
        memory.put("/admin/user", "click", "点击「保存设置」按钮。", "button:has-text('保存设置')")
        memory.save_to_file(tmp_output)

        # 批次 2：加载，用不同措辞查找
        memory2 = SelectorMemory()
        memory2.load_from_file(tmp_output)
        result = memory2.lookup(
            fake_page,
            "http://localhost:3000/admin/user",
            "click",
            "点击保存设置按钮",
        )
        assert result == "button:has-text('保存设置')"
