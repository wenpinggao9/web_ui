"""运行时语义 DOM 抽取模块：从当前页面提取有意义的元素信息"""

from __future__ import annotations

import logging
from typing import Any, Dict, List

from playwright.sync_api import Page

logger = logging.getLogger(__name__)

# 文本截断长度限制（避免过长文本影响 LLM 处理）
MAX_TEXT_LENGTH = 200


def wait_dom_stable(page: Page, timeout: int = 2000, quiet_ms: int = 200) -> None:
    """
    等待页面 DOM 在短时间内无大规模变更（MutationObserver），再执行后续逻辑。

    用于 SPA 跳转、弹窗渲染、列表刷新等场景，避免刚执行完动作就立刻抽 DOM 得到过渡态。

    Args:
        page: Playwright Page
        timeout: ``wait_for_function`` 最长等待（毫秒）
        quiet_ms: 距最近一次 DOM 变更至少该毫秒数后视为稳定（下限 50ms）
    """
    quiet = max(50, int(quiet_ms))
    to = max(100, int(timeout))
    try:
        page.wait_for_function(
            f"""
                () => {{
                  const now = Date.now();
                  const quiet = {quiet};
                  if (!window.__lastDomChange) {{
                    window.__lastDomChange = now;
                    new MutationObserver(() => {{
                      window.__lastDomChange = Date.now();
                    }}).observe(document.body, {{ childList: true, subtree: true }});
                  }}
                  return now - window.__lastDomChange > quiet;
                }}
                """,
            timeout=to,
        )
        logger.debug("DOM 已稳定（quiet_ms=%s）", quiet)
    except Exception as e:
        logger.debug("等待 DOM 稳定超时或失败，继续执行: %s", e)


def extract(page: Page) -> List[Dict[str, Any]]:
    """
    从当前页面提取语义 DOM 信息（含主 frame 与所有 iframe）
    
    只提取对 UI 自动化有意义的元素：
    - 可交互元素（button, input, select, a, textarea 等）
    - 有可见文本的元素
    - 有 ARIA 属性的元素
    - 有 data-testid 的元素
    
    若主内容在 iframe 中（如微前端/portal），会从各 iframe 提取并合并，
    来自 iframe 的元素会带 _frame_locator 字段供后续定位。
    
    Args:
        page: Playwright Page 对象
    
    Returns:
        元素信息列表，每个元素包含（常见字段）：
        - tag: 元素标签名
        - text: 元素的可见文本（截断到 MAX_TEXT_LENGTH）
        - aria: ARIA 相关属性（label, labelledby, describedby 等）
        - role: ARIA role 属性
        - testId: data-testid 属性值
        - xpath: 元素的 XPath（用于兜底定位）
        - zIndex: 计算得到的 z-index（用于区分前景/遮罩/底层元素）
        - _frame_locator: 若元素来自 iframe，则存在，用于构建 page.frame_locator(...).locator(selector)
    """
    elements: List[Dict[str, Any]] = []
    try:
        # 1. 主 frame
        main_elements = page.evaluate(_extract_dom_script)
        if main_elements:
            elements.extend(main_elements)
        
        # 2. 各子 frame（iframe 内主内容，如微前端 workspace 等）
        frames = page.frames
        iframe_nth = 0
        for frame in frames:
            if frame == page.main_frame:
                continue
            try:
                frame_elements = frame.evaluate(_extract_dom_script)
                if not frame_elements:
                    continue
                iframe_el = frame.frame_element()
                frame_locator = iframe_el.evaluate("""el => {
                    if (el.id && el.id.trim()) return '#' + el.id;
                    if (el.name && el.name.trim()) return 'iframe[name="' + el.name.replace(/"/g, '\\\\"') + '"]';
                    if (el.src) {
                        const s = (el.src || '').split('?')[0];
                        const parts = s.split('/').filter(Boolean);
                        const part = parts.length > 0 ? parts[parts.length - 1].slice(0, 30) : null;
                        if (part && part.length > 1) return 'iframe[src*="' + part.replace(/\\\\/g, '\\\\\\\\').replace(/"/g, '\\\\"') + '"]';
                    }
                    return null;
                }""")
                if not frame_locator:
                    frame_locator = f"iframe >> nth={iframe_nth}"
                iframe_nth += 1
                for el in frame_elements:
                    el["_frame_locator"] = frame_locator
                elements.extend(frame_elements)
                logger.debug("从 iframe 提取 %d 个元素 (frame_locator=%s)", len(frame_elements), frame_locator)
            except Exception as e:
                logger.debug("无法从 iframe 提取 (可能跨域): %s", e)
    except Exception as e:
        logger.error("抽取语义 DOM 失败: %s", e)
    return elements


def extract_selector_pool(page: Page) -> List[Dict[str, Any]]:
    """
    从当前页面抽取「选择器池」：每个有意义的元素对应一个 { label, selector, tag }，
    后续由大模型根据 intent 从池中选取 selector。
    """
    try:
        items = page.evaluate(_extract_selector_pool_script)
        return items if items else []
    except Exception as e:
        logger.error("抽取选择器池失败: %s", e)
        return []


# 浏览器端执行的 JavaScript 代码
_extract_dom_script = """
() => {
    // 生成元素的 XPath
    function getXPath(element) {
        if (element === document.documentElement) {
            return '/html';
        }
        if (element === document.body) {
            return '/html/body';
        }
        if (element.id && element.id !== '') {
            return '//*[@id="' + element.id.replace(/"/g, '\\"') + '"]';
        }

        if (!element.parentNode || !element.parentNode.childNodes) {
            return '';
        }
        let ix = 0;
        const siblings = element.parentNode.childNodes;
        for (let i = 0; i < siblings.length; i++) {
            const sibling = siblings[i];
            if (sibling === element) {
                return getXPath(element.parentNode) + '/' + element.tagName.toLowerCase() + '[' + (ix + 1) + ']';
            }
            if (sibling.nodeType === 1 && sibling.tagName === element.tagName) {
                ix++;
            }
        }
    }
    
    // 检查元素是否对 UI 自动化有意义
    function isRelevantElement(element) {
        // 跳过 script, style, meta 等无意义元素
        const skipTags = ['SCRIPT', 'STYLE', 'META', 'LINK', 'NOSCRIPT', 'HEAD'];
        if (skipTags.includes(element.tagName)) {
            return false;
        }
        
        // 可交互元素
        const interactiveTags = [
            'BUTTON', 'INPUT', 'SELECT', 'TEXTAREA', 'A', 
            'LABEL', 'SUMMARY', 'DETAILS', 'MENU', 'MENUITEM', 'SPAN', 
            'EL-CHECKBOX__INNER'
        ];
        if (interactiveTags.includes(element.tagName)) {
            return true;
        }
        
        // 表格及表格容器（Element UI el-table / Ant Design ant-table 等）
        if (element.tagName === 'TABLE' || element.tagName === 'TH') return true;
        if (element.tagName === 'DIV') {
            const cn = (element.className && typeof element.className === 'string') ? element.className : '';
            if (/el-table|ant-table|\\btable\\b/i.test(cn)) return true;
        }
        
        // 有 data-testid 的元素
        if (element.hasAttribute('data-testid')) {
            return true;
        }
        
        // 有 ARIA 属性的元素
        const ariaAttrs = ['aria-label', 'aria-labelledby', 'aria-describedby', 'role'];
        for (const attr of ariaAttrs) {
            if (element.hasAttribute(attr)) {
                return true;
            }
        }

        // 无文本但可点击的容器（如 create-button / icon button）
        // 仅在 div/span 上启用，避免放大噪音到所有标签
        if (element.tagName === 'DIV' || element.tagName === 'SPAN') {
            const cn = (element.className && typeof element.className === 'string') ? element.className : '';
            if (/(^|\\s)(create|new|add|plus|btn|button|action|operate|toolbar|icon)(-|_|\\b)/i.test(cn)) {
                return true;
            }
        }
        
        // 有可见文本的元素（排除空白文本和过长文本）
        const text = element.innerText || element.textContent || '';
        const trimmedText = text.trim();
        if (trimmedText.length > 0 && trimmedText.length <= 500) {
            // 只考虑文本长度合理的元素（避免提取整个页面文本）
            const decorativeTags = ['DIV', 'SPAN'];
            if (decorativeTags.includes(element.tagName)) {
                // 对于 div/span：有 id / data-testid / role 则提取
                if (element.id || element.hasAttribute('data-testid') || element.getAttribute('role')) {
                    return true;
                }
                // 有语义化 class（如卡片标题、列表项、开关等）的 div/span 也提取
                const cn = (element.className && typeof element.className === 'string') ? element.className : '';
                const semanticClassPattern = /title|name|header|card|selectable|label|content|item|desc|text|trigger|link|switch/i;
                if (semanticClassPattern.test(cn)) {
                    return true;
                }
                return false;
            }
            return true;
        }
        
        return false;
    }
    
    // 提取元素的文本（截断）
    function extractText(element) {
        let text = element.innerText || element.textContent || '';
        text = text.trim();
        
        // 如果文本太长，截断
        if (text.length > 200) {
            text = text.substring(0, 200) + '...';
        }
        
        return text;
    }
    
    // 提取 ARIA 相关属性
    function extractAria(element) {
        const aria = {};
        const ariaAttrs = [
            'aria-label', 'aria-labelledby', 'aria-describedby',
            'aria-expanded', 'aria-hidden', 'aria-disabled',
            'aria-required', 'aria-checked', 'aria-selected'
        ];
        
        for (const attr of ariaAttrs) {
            const value = element.getAttribute(attr);
            if (value !== null) {
                aria[attr] = value;
            }
        }
        
        return Object.keys(aria).length > 0 ? aria : null;
    }
    
    // 提取元素信息
    function extractElementInfo(element) {
        // 必需字段
        const info = {
            tag: element.tagName.toLowerCase(),
            text: extractText(element),
            aria: null,
            role: null,
            testId: null,
            id: element.id || null,
            placeholder: element.getAttribute('placeholder') || null,
            name: element.getAttribute('name') || null,
            class: element.className || null
        };
        
        // 生成 XPath 候选（标记 confidence）
        const xpath = getXPath(element);
        info.xpath_candidate = xpath;
        // 如果有 id，confidence 为 high，否则为 low
        info.xpath_confidence = element.id ? 'high' : 'low';
        
        // ARIA role
        const role = element.getAttribute('role') || element.getAttribute('aria-role');
        if (role) {
            info.role = role;
        }
        
        // data-testid
        const testId = element.getAttribute('data-testid');
        if (testId) {
            info.testId = testId;
        }

        // input 的 type 与是否只读（fill 时需排除 readonly/combobox，仅保留可编辑的文本输入）
        if (element.tagName === 'INPUT') {
            info.type = (element.getAttribute('type') || 'text').toLowerCase();
            info.readOnly = element.hasAttribute('readonly') || !!element.readOnly;
        }

        // 计算 z-index：自身有数值则用自身的，否则向上查找第一个有数值 z-index 的祖先（弹窗/抽屉容器）
        try {
            let node = element;
            let zIndex = null;
            while (node && node !== document.body) {
                const style = window.getComputedStyle(node);
                if (style && style.zIndex && style.zIndex !== 'auto') {
                    zIndex = style.zIndex;
                    break;
                }
                node = node.parentElement;
            }
            info.zIndex = zIndex;
        } catch (e) {
            info.zIndex = null;
        }
        
        // ARIA 属性
        const aria = extractAria(element);
        if (aria) {
            info.aria = aria;
            // 提取 aria-label 到顶层，方便使用
            if (aria['aria-label']) {
                info['aria-label'] = aria['aria-label'];
            }
        }
        
        // 检查是否在弹窗/抽屉/overlay 内（向上遍历祖先）
        let node = element;
        while (node && node !== document.body) {
            var c = (node.className && typeof node.className === 'string') ? node.className : '';
            if (/dialog|modal|overlay|drawer|el-overlay|el-drawer/i.test(c)) {
                info.in_dialog = true;
                break;
            }
            node = node.parentElement;
        }
        
        return info;
    }
    
    // 卡片容器 div 本身不触发点击，只有内部的 title span 可点击；跳过容器，只保留 span
    function isCardContainerWithClickableTitle(element) {
        if (element.tagName !== 'DIV') return false;
        const cn = (element.className && typeof element.className === 'string') ? element.className : '';
        if (!/card-selectable|knowledge-child__card/i.test(cn)) return false;
        const title = element.querySelector('span.card-selectable__header-right-title, [class*="header-right-title"]');
        return !!title;
    }
    
    // 遍历 DOM 树，提取有意义的元素
    const result = [];
    const visited = new Set(); // 避免重复提取
    
    function traverse(element) {
        if (!element || visited.has(element)) {
            return;
        }
        
        visited.add(element);
        
        // 检查当前元素
        if (isRelevantElement(element)) {
            if (!isCardContainerWithClickableTitle(element)) {
                const info = extractElementInfo(element);
                result.push(info);
            }
        }
        
        // 遍历子元素
        const children = element.children || [];
        for (let i = 0; i < children.length; i++) {
            traverse(children[i]);
        }

        // 遍历 Shadow DOM 子元素
        if (element.shadowRoot) {
            const srChildren = element.shadowRoot.children || [];
            for (let j = 0; j < srChildren.length; j++) {
                traverse(srChildren[j]);
            }
        }
    }
    
    // 从 body 开始遍历
    if (document.body) {
        traverse(document.body);
    }
    
    return result;
}
"""

# 步骤后校验「全量元素」：遍历 document 下每一个元素节点，不做语义筛选（含 head、script/style 等；open shadow 会下探）
_extract_dom_all_elements_script = """
() => {
    function getXPath(element) {
        if (element === document.documentElement) {
            return '/html';
        }
        if (element === document.body) {
            return '/html/body';
        }
        if (element.id && element.id !== '') {
            return '//*[@id="' + element.id.replace(/"/g, '\\"') + '"]';
        }
        if (!element.parentNode || !element.parentNode.childNodes) {
            return '';
        }
        let ix = 0;
        const siblings = element.parentNode.childNodes;
        for (let i = 0; i < siblings.length; i++) {
            const sibling = siblings[i];
            if (sibling === element) {
                return getXPath(element.parentNode) + '/' + element.tagName.toLowerCase() + '[' + (ix + 1) + ']';
            }
            if (sibling.nodeType === 1 && sibling.tagName === element.tagName) {
                ix++;
            }
        }
    }
    // 仅拼接直接子级中的文本节点，避免父节点带上整棵子树文本导致列表里每条都像整页
    function extractOwnText(element) {
        let t = '';
        const ch = element.childNodes;
        for (let i = 0; i < ch.length; i++) {
            if (ch[i].nodeType === 3) {
                t += (ch[i].nodeValue || '');
            }
        }
        t = t.trim();
        if (t.length > 200) {
            t = t.substring(0, 200) + '...';
        }
        return t;
    }
    function extractAria(element) {
        const aria = {};
        const ariaAttrs = [
            'aria-label', 'aria-labelledby', 'aria-describedby',
            'aria-expanded', 'aria-hidden', 'aria-disabled',
            'aria-required', 'aria-checked', 'aria-selected', 'aria-live', 'aria-invalid'
        ];
        for (const attr of ariaAttrs) {
            const value = element.getAttribute(attr);
            if (value !== null) {
                aria[attr] = value;
            }
        }
        return Object.keys(aria).length > 0 ? aria : null;
    }
    function extractElementInfoAll(element) {
        const info = {
            tag: element.tagName.toLowerCase(),
            text: extractOwnText(element),
            aria: null,
            role: null,
            testId: null,
            id: element.id || null,
            placeholder: element.getAttribute('placeholder') || null,
            name: element.getAttribute('name') || null,
            class: element.className || null
        };
        const xpath = getXPath(element);
        info.xpath_candidate = xpath;
        info.xpath_confidence = element.id ? 'high' : 'low';
        const role = element.getAttribute('role') || element.getAttribute('aria-role');
        if (role) {
            info.role = role;
        }
        const testId = element.getAttribute('data-testid');
        if (testId) {
            info.testId = testId;
        }
        if (element.tagName === 'INPUT') {
            info.type = (element.getAttribute('type') || 'text').toLowerCase();
            info.readOnly = element.hasAttribute('readonly') || !!element.readOnly;
        }
        if (element.tagName === 'INPUT' || element.tagName === 'TEXTAREA' || element.tagName === 'SELECT') {
            try {
                let v = element.value != null ? String(element.value) : '';
                if (v.length > 120) {
                    v = v.substring(0, 120) + '...';
                }
                if (v) {
                    info.value = v;
                }
            } catch (eVal) {}
        }
        try {
            let node = element;
            let zIndex = null;
            while (node && node !== document.body) {
                const style = window.getComputedStyle(node);
                if (style && style.zIndex && style.zIndex !== 'auto') {
                    zIndex = style.zIndex;
                    break;
                }
                node = node.parentElement;
            }
            info.zIndex = zIndex;
        } catch (eZ) {
            info.zIndex = null;
        }
        const aria = extractAria(element);
        if (aria) {
            info.aria = aria;
            if (aria['aria-label']) {
                info['aria-label'] = aria['aria-label'];
            }
        }
        var node = element;
        while (node && node !== document.body) {
            var c = (node.className && typeof node.className === 'string') ? node.className : '';
            if (/dialog|modal|overlay|drawer|el-overlay|el-drawer/i.test(c)) {
                info.in_dialog = true;
                break;
            }
            node = node.parentElement;
        }
        return info;
    }
    const result = [];
    function walk(el) {
        if (!el || el.nodeType !== 1) {
            return;
        }
        result.push(extractElementInfoAll(el));
        const children = el.children || [];
        for (let i = 0; i < children.length; i++) {
            walk(children[i]);
        }
        if (el.shadowRoot) {
            const srChildren = el.shadowRoot.children || [];
            for (let j = 0; j < srChildren.length; j++) {
                walk(srChildren[j]);
            }
        }
    }
    if (document.documentElement) {
        walk(document.documentElement);
    }
    return result;
}
"""


def extract_all_dom_for_post_verify(page: Page) -> List[Dict[str, Any]]:
    """
    供步骤后校验使用：列出当前 frame 内**每一个**元素节点（无语义筛选），含 ``html``/``head``/``script``/``style`` 等。

    ``text`` 为**仅当前元素直接子文本节点**的拼接（截断），避免父级带上整页子树文本；表单控件另附 ``value``（截断）。

    对 **open** 的 shadowRoot 会递归下探；跨域 iframe 仍可能无法注入脚本。
    """
    elements: List[Dict[str, Any]] = []
    try:
        main_elements = page.evaluate(_extract_dom_all_elements_script)
        if main_elements:
            elements.extend(main_elements)
        frames = page.frames
        iframe_nth = 0
        for frame in frames:
            if frame == page.main_frame:
                continue
            try:
                frame_elements = frame.evaluate(_extract_dom_all_elements_script)
                if not frame_elements:
                    continue
                iframe_el = frame.frame_element()
                frame_locator = iframe_el.evaluate(
                    """el => {
                    if (el.id && el.id.trim()) return '#' + el.id;
                    if (el.name && el.name.trim()) return 'iframe[name="' + el.name.replace(/"/g, '\\\\"') + '"]';
                    if (el.src) {
                        const s = (el.src || '').split('?')[0];
                        const parts = s.split('/').filter(Boolean);
                        const part = parts.length > 0 ? parts[parts.length - 1].slice(0, 30) : null;
                        if (part && part.length > 1) return 'iframe[src*="' + part.replace(/\\\\/g, '\\\\\\\\').replace(/"/g, '\\\\"') + '"]';
                    }
                    return null;
                }"""
                )
                if not frame_locator:
                    frame_locator = f"iframe >> nth={iframe_nth}"
                iframe_nth += 1
                for el in frame_elements:
                    el["_frame_locator"] = frame_locator
                elements.extend(frame_elements)
                logger.debug(
                    "extract_all_dom_for_post_verify: iframe 内 %d 个元素 (frame_locator=%s)",
                    len(frame_elements),
                    frame_locator,
                )
            except Exception as e:
                logger.debug("extract_all_dom_for_post_verify: 无法从 iframe 提取: %s", e)
    except Exception as e:
        logger.error("extract_all_dom_for_post_verify 抽取失败: %s", e)
    return elements


# 步骤后校验专用：在 isRelevantElement 基础上纳入提示/错误/状态等不可交互节点（不替换默认 extract）
_marker_comment = "    // 遍历 DOM 树，提取有意义的元素"
_marker_check = "        // 检查当前元素\n        if (isRelevantElement(element)) {"
_replace_check = "shouldIncludeForPostVerify(element)"
_pv_func = """    function shouldIncludeForPostVerify(element) {
        if (isRelevantElement(element)) {
            return true;
        }
        const skipPv = ['SCRIPT', 'STYLE', 'META', 'LINK', 'NOSCRIPT', 'HEAD', 'SVG', 'PATH'];
        if (skipPv.includes(element.tagName)) {
            return false;
        }
        try {
            const st = window.getComputedStyle(element);
            if (st.display === 'none' || st.visibility === 'hidden' || parseFloat(st.opacity) === 0) {
                return false;
            }
        } catch (ePv) {}
        const rolePv = (element.getAttribute('role') || '').toLowerCase();
        if (rolePv === 'alert' || rolePv === 'status' || rolePv === 'log') {
            return true;
        }
        if (element.hasAttribute('aria-live')) {
            return true;
        }
        const cnPv = (element.className && typeof element.className === 'string') ? element.className : '';
        if (/message|toast|notification|notify|alert|error|fail|warning|tip|feedback|snackbar|banner|invalid|danger|success|form-error|help-text|desc|exception|hint/i.test(cnPv)) {
            return true;
        }
        const textyPv = ['P', 'LI', 'TD', 'TH', 'H1', 'H2', 'H3', 'H4', 'H5', 'H6', 'PRE', 'FIGCAPTION', 'BLOCKQUOTE', 'DD', 'DT', 'SECTION', 'ASIDE', 'MAIN', 'MARK', 'INS', 'DEL'];
        const tPv = (element.innerText || element.textContent || '').trim();
        if (textyPv.includes(element.tagName) && tPv.length >= 1 && tPv.length <= 600) {
            return true;
        }
        if ((element.tagName === 'DIV' || element.tagName === 'SPAN') && tPv.length >= 1 && tPv.length <= 320 && element.children.length === 0) {
            return true;
        }
        return false;
    }
"""

_extract_dom_script_post_verify = _extract_dom_script.replace(
    _marker_comment,
    _pv_func + _marker_comment,
).replace(
    _marker_check,
    _marker_check.replace("isRelevantElement(element)", _replace_check),
    1,
)

# 验证替换是否生效，防止静默失败
if _replace_check not in _extract_dom_script_post_verify:
    logger.error(
        "BUG: _extract_dom_script_post_verify 替换失败，shouldIncludeForPostVerify 未注入！"
    )


def extract_for_post_verify(page: Page) -> List[Dict[str, Any]]:
    """
    供步骤后校验使用：在默认语义 DOM 规则上**放宽**，纳入错误/成功提示、aria-live、纯文案块等，
    避免仅收录可交互控件导致大模型看不到 Toast/表单错误文案。

    默认的 :func:`extract` 仍用于元素解析等路径，避免候选节点爆炸。
    """
    elements: List[Dict[str, Any]] = []
    try:
        main_elements = page.evaluate(_extract_dom_script_post_verify)
        if main_elements:
            elements.extend(main_elements)
        frames = page.frames
        iframe_nth = 0
        for frame in frames:
            if frame == page.main_frame:
                continue
            try:
                frame_elements = frame.evaluate(_extract_dom_script_post_verify)
                if not frame_elements:
                    continue
                iframe_el = frame.frame_element()
                frame_locator = iframe_el.evaluate(
                    """el => {
                    if (el.id && el.id.trim()) return '#' + el.id;
                    if (el.name && el.name.trim()) return 'iframe[name="' + el.name.replace(/"/g, '\\\\"') + '"]';
                    if (el.src) {
                        const s = (el.src || '').split('?')[0];
                        const parts = s.split('/').filter(Boolean);
                        const part = parts.length > 0 ? parts[parts.length - 1].slice(0, 30) : null;
                        if (part && part.length > 1) return 'iframe[src*="' + part.replace(/\\\\/g, '\\\\\\\\').replace(/"/g, '\\\\"') + '"]';
                    }
                    return null;
                }"""
                )
                if not frame_locator:
                    frame_locator = f"iframe >> nth={iframe_nth}"
                iframe_nth += 1
                for el in frame_elements:
                    el["_frame_locator"] = frame_locator
                elements.extend(frame_elements)
                logger.debug(
                    "extract_for_post_verify: 从 iframe 提取 %d 个元素 (frame_locator=%s)",
                    len(frame_elements),
                    frame_locator,
                )
            except Exception as e:
                logger.debug("extract_for_post_verify: 无法从 iframe 提取: %s", e)
    except Exception as e:
        logger.error("extract_for_post_verify 抽取失败: %s", e)
    return elements


# 选择器池：抽取 label + selector 列表，供大模型从池中选取
_extract_selector_pool_script = """
() => {
    function getXPath(element) {
        if (element === document.documentElement) {
            return '/html';
        }
        if (element === document.body) {
            return '/html/body';
        }
        if (element.id && element.id !== '') {
            return '//*[@id="' + element.id.replace(/"/g, '\\\\"') + '"]';
        }
        if (!element.parentNode || !element.parentNode.childNodes) {
            return '';
        }
        let ix = 0;
        const siblings = element.parentNode.childNodes;
        for (let i = 0; i < siblings.length; i++) {
            const s = siblings[i];
            if (s === element) {
                return getXPath(element.parentNode) + '/' + element.tagName.toLowerCase() + '[' + (ix + 1) + ']';
            }
            if (s.nodeType === 1 && s.tagName === element.tagName) ix++;
        }
    }
    function isRelevantElement(element) {
        const skipTags = ['SCRIPT', 'STYLE', 'META', 'LINK', 'NOSCRIPT', 'HEAD'];
        if (skipTags.includes(element.tagName)) return false;
        const interactiveTags = ['BUTTON', 'INPUT', 'SELECT', 'TEXTAREA', 'A', 'LABEL', 'SUMMARY', 'DETAILS', 'MENU', 'MENUITEM'];
        if (interactiveTags.includes(element.tagName)) return true;
        if (element.hasAttribute('data-testid')) return true;
        const ariaAttrs = ['aria-label', 'aria-labelledby', 'aria-describedby', 'role'];
        for (const attr of ariaAttrs) { if (element.hasAttribute(attr)) return true; }

        // 无文本但可点击的容器（如 create-button / icon button）
        if (element.tagName === 'DIV' || element.tagName === 'SPAN') {
            const cn = (element.className && typeof element.className === 'string') ? element.className : '';
            if (/(^|\\s)(create|new|add|plus|btn|button|action|operate|toolbar|icon)(-|_|\\b)/i.test(cn)) return true;
        }
        const text = (element.innerText || element.textContent || '').trim();
        if (text.length > 0 && text.length <= 500) {
            const decorativeTags = ['DIV', 'SPAN'];
            if (decorativeTags.includes(element.tagName)) {
                if (element.id || element.hasAttribute('data-testid') || element.getAttribute('role')) return true;
                const cn = (element.className && typeof element.className === 'string') ? element.className : '';
                if (/title|name|header|card|selectable|label|content|item|desc|text|trigger|link|btn|button|action|operate|toolbar|icon|create|new|add|plus/i.test(cn)) return true;
                return false;
            }
            return true;
        }
        return false;
    }
    function escapeDq(s) {
        if (s == null) return '';
        return String(s).replace(/\\\\/g, '\\\\\\\\').replace(/"/g, '\\\\"');
    }
    function escapeAttr(s) {
        if (s == null) return '';
        return String(s).replace(/\\\\/g, '\\\\\\\\').replace(/"/g, '&quot;');
    }
    function buildSelector(element) {
        const tag = element.tagName.toLowerCase();
        const id = element.id && element.id.trim();
        if (id) return '#' + id;
        const testId = element.getAttribute('data-testid');
        if (testId) return '[data-testid="' + escapeAttr(testId) + '"]';
        if (tag === 'input' || tag === 'textarea') {
            const ph = element.getAttribute('placeholder');
            if (ph) return tag + '[placeholder="' + escapeAttr(ph) + '"]';
            const name = element.getAttribute('name');
            if (name) return tag + '[name="' + escapeAttr(name) + '"]';
        }
        const text = (element.innerText || element.textContent || '').trim();
        if (text.length > 0 && text.length <= 200) {
            if (tag === 'button') return 'button:has-text("' + escapeDq(text) + '")';
            if (tag === 'a') return 'a:has-text("' + escapeDq(text) + '")';
            // span/div 用 text= 选择器，与 Playwright 录制 getByText 一致，可点击性更好
            if (tag === 'span' || tag === 'div') return 'text="' + escapeDq(text) + '"';
        }
        return 'xpath=' + getXPath(element);
    }
    function getLabel(element) {
        const aria = element.getAttribute('aria-label');
        if (aria && aria.trim()) return aria.trim();
        const text = (element.innerText || element.textContent || '').trim();
        if (text.length > 0) return text.length <= 200 ? text : text.substring(0, 200) + '...';
        return '';
    }
    // 卡片容器 div 本身不触发点击，只有内部的 title span 可点击；跳过容器，只保留 span
    function isCardContainerWithClickableTitle(element) {
        if (element.tagName !== 'DIV') return false;
        const cn = (element.className && typeof element.className === 'string') ? element.className : '';
        if (!/card-selectable|knowledge-child__card/i.test(cn)) return false;
        const title = element.querySelector('span.card-selectable__header-right-title, [class*="header-right-title"]');
        return !!title;
    }
    const result = [];
    const visited = new Set();
    function traverse(el) {
        if (!el || visited.has(el)) return;
        visited.add(el);
        if (isRelevantElement(el)) {
            if (isCardContainerWithClickableTitle(el)) { /* 跳过卡片容器，只加入内部 span */ }
            else {
                const label = getLabel(el);
                const selector = buildSelector(el);
                if (selector) result.push({ label: label || selector, selector: selector, tag: el.tagName.toLowerCase() });
            }
        }
        const children = el.children || [];
        for (let i = 0; i < children.length; i++) traverse(children[i]);
    }
    if (document.body) traverse(document.body);
    return result;
}
"""


__all__ = [
    "extract",
    "extract_all_dom_for_post_verify",
    "extract_for_post_verify",
    "extract_selector_pool",
    "wait_dom_stable",
]
