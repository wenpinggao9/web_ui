"""
自动扫描页面侧栏/顶栏菜单结构，hover 发现子菜单，
生成与 FEATURE_SELECTORS 兼容的映射。
"""

from __future__ import annotations

import logging
import re
import time
from typing import Dict, List, Optional

from playwright.sync_api import Page

logger = logging.getLogger(__name__)

# ── 超时常量 ───────────────────────────────────────────────
_SCAN_TOTAL_TIMEOUT_MS = 15_000
_HOVER_WAIT_MS = 300
_PER_ITEM_TIMEOUT_MS = 1_000

# ── 导航容器选择器（优先级从高到低）───────────────────────────
_NAV_CONTAINER_SELECTORS = [
    "[role='navigation']",
    "nav",
    "aside",
    ".sidebar", ".side-bar", ".sider",
    ".el-menu", ".ant-menu",
    "[class*='sidebar']",
    "[class*='side-menu']",
    "[class*='nav-menu']",
]

# ── 菜单项选择器 ────────────────────────────────────────────
_MENU_ITEM_SELECTORS = [
    "[role='menuitem']",
    ".el-menu-item",
    ".el-submenu__title",
    ".ant-menu-item",
    ".ant-menu-submenu-title",
    ".menu-item",
    "a[href]",
]

# ── JS：扫描容器子树内的菜单项 ──────────────────────────────
_JS_SCAN_ITEMS = """
(containerSel) => {
    const container = document.querySelector(containerSel);
    if (!container) return [];
    const results = [];
    const seen = new Set();

    // --- 识别子元素结构模式 ---
    const buildStructParts = (el) => {
        const parts = [];
        const directChildren = Array.from(el.children);
        for (const child of directChildren) {
            const cTag = child.tagName.toLowerCase();
            const cCls = child.className || '';
            const firstCls = cCls.trim().split(/\\s+/)[0] || '';
            // icon 容器
            if (/icon[-_]?box|icon[-_]?wrapper|svg[-_]?icon|menu[-_]?icon|ant[-_]?menu[-_]?item[-_]?icon/i.test(cCls)) {
                // 检测内嵌 SVG path 的 d 属性前缀（可用来匹配特定图标形状）
                const svgPath = child.querySelector('svg path[d]');
                let svgHint = '';
                if (svgPath) {
                    const d = svgPath.getAttribute('d') || '';
                    if (d.length > 8) svgHint = `[d^="${d.substring(0, 16)}"]`;
                }
                if (svgHint) {
                    parts.push(`${cTag}.${firstCls}:has(svg path${svgHint})`);
                } else {
                    parts.push(`${cTag}.${firstCls}`);
                }
                continue;
            }
            // 文本容器（first-title / menu-title / label）
            if (/first[-_]?title|menu[-_]?title|menu[-_]?label|nav[-_]?text|item[-_]?label/i.test(cCls)) {
                const inner = (child.innerText || '').trim().substring(0, 30);
                if (inner) parts.push(`${cTag}.${firstCls}:has-text('${inner}')`);
                else parts.push(`${cTag}.${firstCls}`);
                continue;
            }
            // badge / tag / count
            if (/badge|tag|count|num/i.test(cCls)) {
                parts.push(`${cTag}.${firstCls}`);
                continue;
            }
            // SVG 直接子元素
            if (cTag === 'svg') {
                const svgPath = child.querySelector('path[d]');
                if (svgPath) {
                    const d = svgPath.getAttribute('d') || '';
                    if (d.length > 8) parts.push(`svg:has(path[d^="${d.substring(0, 16)}"])`);
                    else parts.push('svg');
                } else {
                    parts.push('svg');
                }
                continue;
            }
        }
        // 相邻兄弟（icon 在前）
        const prev = el.previousElementSibling;
        if (prev) {
            const pCls = prev.className || '';
            const pFirstCls = pCls.trim().split(/\\s+/)[0] || '';
            if (pFirstCls && /^(i|svg|img|span)$/i.test(prev.tagName)) {
                parts.push(`+ ${prev.tagName.toLowerCase()}.${pFirstCls}`);
            }
        }
        return parts;
    };

    const walk = (el) => {
        if (seen.has(el)) return;
        seen.add(el);
        const text = (el.innerText || '').trim().substring(0, 50);
        if (!text) { for (const c of el.children) walk(c); return; }
        const role = el.getAttribute('role');
        const tag = el.tagName;
        const cls = el.className || '';
        const isItem = role === 'menuitem'
            || tag === 'A' || tag === 'BUTTON'
            || /menu[-_]?item|submenu/i.test(cls);
        if (isItem) {
            let href = el.getAttribute('href') || null;
            if (!href) {
                const a = el.querySelector('a[href]');
                if (a) href = a.getAttribute('href');
            }
            const structParts = buildStructParts(el);
            results.push({
                label: text, role,
                testId: el.getAttribute('data-testid'),
                id: el.id || null,
                class: cls,
                tag: tag.toLowerCase(),
                href: href,
                structParts: structParts,
            });
        }
        for (const c of el.children) walk(c);
    };
    walk(container);
    return results;
}
"""


def scan(page: Page) -> Dict[str, Dict]:
    """
    扫描当前页面的菜单结构，返回与 FEATURE_SELECTORS 格式一致的映射。

    返回格式::

        {
            "模块名": {
                "menu": "selector1, selector2",
                "submenus": {
                    "子模块名": "sub1, sub2",
                },
            },
        }
    """
    deadline = time.time() + _SCAN_TOTAL_TIMEOUT_MS / 1000

    # ── 步骤 1：找导航容器 ─────────────────────────────────
    container: Optional[object] = None
    container_sel: Optional[str] = None
    for sel in _NAV_CONTAINER_SELECTORS:
        loc = page.locator(sel).first
        try:
            loc.wait_for(state="visible", timeout=500)
            container = loc
            container_sel = sel
            break
        except Exception:
            continue

    if container is None or container_sel is None:
        logger.info("menu_scanner: 未找到导航容器，跳过扫描")
        return {}

    # ── 步骤 2：静态扫描菜单项 ─────────────────────────────
    if time.time() > deadline:
        return {}
    items: List[dict] = page.evaluate(_JS_SCAN_ITEMS, container_sel)
    if not items:
        logger.info("menu_scanner: 导航容器内未发现菜单项 | sel=%s", container_sel)
        return {}

    # ── 步骤 3：识别顶级菜单项 ─────────────────────────────
    # 含 submenu 关键字的 class 视为可展开的父级菜单
    top_level: List[dict] = []
    for item in items:
        cls = item.get("class", "")
        if re.search(r"submenu|sub-menu|has-sub|expand", cls, re.IGNORECASE):
            top_level.append(item)

    # 若没有识别到可展开项，将所有项视为顶级
    if not top_level:
        top_level = list(items)

    # ── 步骤 4：交互探索子菜单 ─────────────────────────────
    item_submenus: Dict[str, List[dict]] = {}

    for item in top_level:
        if time.time() > deadline:
            break

        label = item["label"]
        clean = _clean_label(label)
        url_before = page.url

        # 用清理后的 clean label 做 xpath 定位
        escaped = clean.replace("'", "\\'")
        item_loc = container.locator(
            f"xpath=.//*[normalize-space(text())='{escaped}']"
        ).first

        try:
            item_loc.hover(timeout=_PER_ITEM_TIMEOUT_MS)
        except Exception:
            continue

        page.wait_for_timeout(_HOVER_WAIT_MS)

        # 安全检查：hover 不应触发页面导航
        if page.url != url_before:
            logger.warning("menu_scanner: hover 触发了 URL 变化，回退 | label=%s", label)
            page.goto(url_before)
            _wait_page_ready(page, timeout=3000)
            continue

        # 重新扫描容器，收集新出现的菜单项
        if time.time() > deadline:
            break
        new_items: List[dict] = page.evaluate(_JS_SCAN_ITEMS, container_sel)

        existing_labels = {e["label"] for e in items}
        sub_items = [n for n in new_items if n["label"] not in existing_labels]

        if sub_items:
            item_submenus[label] = sub_items
            items.extend(sub_items)  # 后续 hover 不会把这些当新项

        # 移开鼠标，等子菜单关闭
        page.mouse.move(0, 0)
        page.wait_for_timeout(200)

    # ── 步骤 5：组装映射 ───────────────────────────────────
    mapping: Dict[str, Dict] = {}
    # 构建 raw_label → clean_label 映射，key 用 clean_label
    label_map: Dict[str, str] = {}
    for item in items:
        label_map[item["label"]] = _clean_label(item["label"])

    for item in top_level:
        raw_label = item["label"]
        key = label_map.get(raw_label, raw_label)
        menu_sel = _build_selectors(item)
        if not menu_sel:
            continue
        submenus: Dict[str, str] = {}
        for sub in item_submenus.get(raw_label, []):
            sub_key = label_map.get(sub["label"], sub["label"])
            sub_sel = _build_selectors(sub)
            if sub_sel:
                submenus[sub_key] = sub_sel
        mapping[key] = {"menu": menu_sel, "submenus": submenus}

    # 也加入没有子菜单但独立的菜单项
    all_top_labels = {it["label"] for it in top_level}
    for item in items:
        raw_label = item["label"]
        key = label_map.get(raw_label, raw_label)
        if raw_label not in all_top_labels and key not in mapping:
            sel = _build_selectors(item)
            if sel:
                mapping[key] = {"menu": sel, "submenus": {}}

    logger.info("menu_scanner: 扫描完成 | 模块数=%d | 子菜单组=%d",
                len(mapping), len(item_submenus))
    return mapping


# ── 内部工具函数 ────────────────────────────────────────────


def _clean_label(raw: str) -> str:
    """清理 label：去换行、多余空白，取最有意义的首行。"""
    # 按 \n 分割，取最长的非空行作为显示名
    lines = [ln.strip() for ln in raw.split("\n") if ln.strip()]
    if not lines:
        return ""
    # 优先取中文行（对中文系统更可读），否则取最长行
    zh_lines = [ln for ln in lines if re.search(r"[\u4e00-\u9fff]", ln)]
    return zh_lines[0] if zh_lines else max(lines, key=len)


def _build_selectors(item: dict) -> str:
    """
    生成与 FEATURE_SELECTORS 格式一致的逐级放松 fallback 选择器链。

    优先级（从精确到宽松）：
    1. 全结构选择器  tag.class:has(icon-part):has(text-part:has-text("..."))
    2. 去icon结构    tag.class:has(text-part:has-text("..."))
    3. 去class+结构  [role='menuitem']:has(icon-part):has(text-part:has-text("..."))
    4. 去class去icon [role='menuitem']:has(text-part:has-text("..."))
    5. role+文本     [role='menuitem']:has-text("...")
    6. data-testid
    7. #id
    8. a[href]       a[href="..."]
    9. a:has-text    a:has-text("...")
    10. 兜底文本     span:has-text("...")  或  :has-text("...")
    """
    parts: List[str] = []
    raw_label = item.get("label", "").strip()
    label = _clean_label(raw_label)
    tag = item.get("tag", "")
    cls = item.get("class", "")
    first_cls = cls.strip().split()[0] if cls.strip() else ""
    role = item.get("role", "")
    has_role = role == "menuitem"
    struct_parts: List[str] = item.get("structParts", [])

    # 分类 structParts：icon 类、text 类、相邻兄弟类
    icon_parts: List[str] = []
    text_parts: List[str] = []
    for sp in struct_parts:
        if sp.startswith("+"):
            continue  # 相邻兄弟暂不纳入 fallback 链
        if ":has-text(" in sp or "first-title" in sp or "menu-title" in sp or "label" in sp:
            text_parts.append(sp)
        else:
            icon_parts.append(sp)

    # ── 1-4. 结构化 :has() 链（仅在有子结构时生成） ──
    if text_parts and (icon_parts or tag != "a"):
        icon_has = "".join(f":has({p})" for p in icon_parts)
        text_has = "".join(f":has({p})" for p in text_parts)

        # 1. 全结构: tag.class:has(icon):has(text)
        if first_cls and icon_parts:
            parts.append(f"{tag}.{first_cls}{icon_has}{text_has}")
        # 2. 去icon: tag.class:has(text)
        if first_cls and text_parts:
            parts.append(f"{tag}.{first_cls}{text_has}")
        # 3. role+全结构
        if has_role and icon_parts:
            parts.append(f"[role='menuitem']{icon_has}{text_has}")
        # 4. role+去icon
        if has_role and text_parts:
            parts.append(f"[role='menuitem']{text_has}")

    # ── 5. role + 文本 ──
    if has_role and label:
        parts.append(f"[role='menuitem']:has-text('{label}')")

    # ── 6. data-testid ──
    if item.get("testId"):
        parts.append(f'[data-testid="{item["testId"]}"]')

    # ── 7. #id ──
    if item.get("id"):
        parts.append(f'#{item["id"]}')

    # ── 8. a[href] ──
    href = item.get("href")
    if href:
        parts.append(f'a[href="{href}"]')

    # ── 9. a:has-text ──
    if label and tag == "a":
        parts.append(f"a:has-text('{label}')")

    # ── 10. 兜底 ──
    if label:
        if tag and tag != "a":
            parts.append(f"{tag}:has-text('{label}')")
        else:
            parts.append(f":has-text('{label}')")

    return ", ".join(parts) if parts else ""



