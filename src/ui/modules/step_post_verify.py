"""用例步骤执行后：根据当前页判断操作是否真正成功；失败则配合重试并排除已尝试元素。"""

from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional, Set, Tuple

logger = logging.getLogger(__name__)

# 需做「执行后页面校验」的步骤类型（断言类本身已在验证页面，不重复）
TYPES_POST_STEP_VERIFY: Set[str] = {
    "click",
    "hover",
    "fill",
    "upload",
    "press",
    "goto",
    "wait",
}

POST_STEP_VERIFY_SYSTEM = """你是 UI 自动化「单步结果校验」助手。判定**完全由你**根据下列材料综合推理完成；**不要**假设存在任何隐藏的本地规则或二次校验逻辑。

你会收到：
1) 刚执行完的操作类型 (type)、意图 (intent)、Playwright 的 dispatch_success / dispatch_message
2) 当前页面 URL
3) 当前页面元素摘要（每行含 `[索引]`、标签、role、部分 value、短文本等，按 DOM 顺序列出）

请根据**操作之后**的页面状态，判断：**本步是否已达到 intent 所描述的预期效果**。

---

**dispatch_success 与页面结论**

- 一般为：dispatch_success 为 false 时倾向 step_success 为 false；除非页面已明显满足意图（误执行仍可接受的结果）。
- dispatch_success 为 true 时，仍须结合摘要判断「真成功」还是「执行了但结果不对」。

---

**对 type 为 fill / upload（输入类）**

- 仅「框里已有字符 / 字数变化」**不足以**单独证明成功。
- **格式符合性（与 placeholder / 紧邻说明一致）**：本步判为成功，要求当前 **value 在字面上满足** 该表单项在摘要中可见的 **placeholder (ph=...)** 及紧邻格式说明的要求。
- 若 user 中提供了 **「填写锚点附近 DOM」** 节选：你必须**先通读该节选再下结论**。格式说明常与含 value 的 input 行**相邻**的其它 `[索引]` 行中出现。
- **证据归因（失败时 mandatory）**：若判 step_success 为 false，reason 须写明**哪一条 `[索引]` 上的 placeholder 或说明**与 **value** 冲突或不符。
- **禁止误归因**：不得把**其它**输入框的 placeholder、别处的说明当作本步失败理由——除非能论证其与 intent 所指为同一表单项。
- **成功时的 reason**：除说明已检查锚点窗外，还须**简要确认 value 与 ph= 及紧邻格式说明不冲突**（例如：说明要求小写，value 中无大写字母）；若摘要中无明确格式约束，则说明已与可见 ph= 一致。

---

**对 click / press / goto / wait**

- 同理：失败理由中的页面证据须与 intent 目标在场景上可对齐；不要随意拿无关控件的状态否定本步。

---

只输出一个 JSON 对象，不要其它文字（**成功与失败都必须带 reason**）：
{"step_success": true, "reason": "..."}
或
{"step_success": false, "reason": "..."}"""


# 步骤后校验全量 DOM 拼进 prompt 时的字符上限，避免超大页撑爆上下文
POST_VERIFY_DOM_PROMPT_MAX_CHARS = 120_000
# fill 时围绕「与 value 匹配的 input」向前后各取若干行，便于模型看到紧邻的校验文案（非判定用正则）
FILL_ANCHOR_HALF_WINDOW = 60
FILL_ANCHOR_SECTION_MAX_CHARS = 24_000
# 重试策略二次 LLM 使用的摘要上限（与主校验分离以省 token）
POST_VERIFY_RETRY_PLAN_MAX_DOM_CHARS = 120_000

POST_VERIFY_RETRY_PLAN_SYSTEM = """你是 UI 自动化「单步失败后的重试策略」助手。
上一步在浏览器中已执行，但页面结果校验未通过。请根据 failure_reason、意图、已填入的 value、页面摘要判断**下一轮应先改什么**；failure_reason 若误归因到无关字段，你应在 rationale 中纠正并据此选择 retry_focus。

只输出一个 JSON 对象，不要其它文字：
{
  "retry_focus": "value" | "selector" | "both" | "none",
  "suggested_value": null 或字符串,
  "resolver_hint": null 或字符串,
  "rationale": "一句中文说明"
}

字段含义：
- value：目标控件选对了，但输入内容不对（如小写、去掉非法字符、改长度等）。系统会**保留上一轮解析到的同一 selector**，主要改 value。
- selector：应换目标控件再执行；可填 resolver_hint 给元素解析器（中文断句：如占位符、label、所在弹窗名）。
- both：既要换控件也要改值。
- none：信息不足，由默认逻辑（排除已用 selector 后重解析）处理。

对 fill / upload：若 failure_reason 与页面摘要表明问题主要在**填错内容/不符合该字段规则**，优先 retry_focus 为 "value"；suggested_value 为**可直接填入表单的纯文本**（勿带解释、引号或 markdown）。"""


def _normalize_post_verify_retry_plan(raw: Dict[str, Any]) -> Dict[str, Any]:
    focus = str(raw.get("retry_focus") or "none").strip().lower()
    if focus not in ("value", "selector", "both", "none"):
        focus = "none"
    sv = raw.get("suggested_value")
    if sv is None or (isinstance(sv, str) and not str(sv).strip()):
        sv = None
    else:
        sv = str(sv).strip()
    rh = raw.get("resolver_hint")
    if rh is None or (isinstance(rh, str) and not str(rh).strip()):
        rh = None
    else:
        rh = str(rh).strip()[:800]
    rationale = str(raw.get("rationale") or raw.get("reason") or "").strip()[:500]
    return {
        "retry_focus": focus,
        "suggested_value": sv,
        "resolver_hint": rh,
        "rationale": rationale,
    }


def _llm_plan_post_verify_retry(
    llm_client: Any,
    action: Dict[str, Any],
    dispatch_success: bool,
    dispatch_message: str,
    failure_reason: str,
    dom_txt: str,
    url: str,
) -> Optional[Dict[str, Any]]:
    typ = (action.get("type") or "").strip().lower()
    if typ not in ("fill", "upload", "click", "hover", "press"):
        return None
    cap = POST_VERIFY_RETRY_PLAN_MAX_DOM_CHARS
    dom_excerpt = dom_txt if len(dom_txt) <= cap else (dom_txt[:cap] + "\n...(摘要过长已截断，仅用于重试策略规划)")
    user = (
        f"dispatch_success={dispatch_success}\n"
        f"dispatch_message={dispatch_message!s}\n\n"
        f"type={action.get('type')}\n"
        f"intent={action.get('intent')}\n"
        f"value={action.get('value')!r}\n\n"
        f"failure_reason（页面校验未通过的主要原因）:\n{failure_reason}\n\n"
        f"当前 URL：{url}\n\n"
        f"页面元素摘要（节选）：\n{dom_excerpt}\n"
    )
    try:
        raw = llm_client.llm.chat(prompt=user, system_prompt=POST_VERIFY_RETRY_PLAN_SYSTEM)
        raw_s = raw if isinstance(raw, str) else str(raw)
        data = llm_client._extract_json(raw_s)
        if not isinstance(data, dict):
            return None
        plan = _normalize_post_verify_retry_plan(data)
        logger.info(
            "步骤后校验【重试策略】| retry_focus=%s | suggested_value=%r | resolver_hint=%s | rationale=%s",
            plan.get("retry_focus"),
            plan.get("suggested_value"),
            (plan.get("resolver_hint") or "")[:120],
            (plan.get("rationale") or "")[:200],
        )
        return plan
    except Exception as e:
        logger.warning("步骤后校验【重试策略 LLM 失败】| err=%s", e)
        return None


def _format_single_dom_line(i: int, n: Dict[str, Any]) -> str:
    """与全量摘要一致的单行格式（索引 i 与 semantic_dom 下标一致）。"""
    tag = (n.get("tag") or "?").lower()
    text = (n.get("text") or "").strip().replace("\n", " ")
    if len(text) > 96:
        text = text[:93] + "..."
    role = n.get("role") or ""
    val = n.get("value")
    extra = ""
    if val is not None and str(val).strip():
        vs = str(val).strip().replace("\n", " ")
        if len(vs) > 80:
            vs = vs[:77] + "..."
        extra = f" value={vs}"
    ph = str(n.get("placeholder") or "").strip().replace("\n", " ")
    if len(ph) > 48:
        ph = ph[:45] + "..."
    ph_part = f" ph={ph!r}" if ph else ""
    return f"[{i}] <{tag}>{(' role=' + role) if role else ''}{extra}{ph_part} {text}"


def _find_fill_value_anchor_index(semantic_dom: List[Dict[str, Any]], fill_value: str) -> Optional[int]:
    """在摘要列表中查找与本次填写 value 一致的 input/textarea 行索引（用于截取局部上下文，非语义判定）。"""
    fv = (fill_value or "").strip()
    if not fv:
        return None

    def _norm_ws(s: str) -> str:
        return " ".join((s or "").split())

    fv_norm = _norm_ws(fv)
    for i, n in enumerate(semantic_dom):
        t = (n.get("tag") or "").lower()
        if t not in ("input", "textarea"):
            continue
        v = str(n.get("value") or "").strip()
        if v == fv:
            return i
        # 空格/格式归一化后匹配
        if _norm_ws(v) == fv_norm:
            return i
    return None


def _build_fill_anchor_context_block(
    semantic_dom: List[Dict[str, Any]],
    anchor: int,
    *,
    half_window: int = FILL_ANCHOR_HALF_WINDOW,
    max_chars: int = FILL_ANCHOR_SECTION_MAX_CHARS,
) -> str:
    """文档顺序上锚点前后若干行，把校验文案与 input 行放在同一视野内供模型阅读。"""
    lo = max(0, anchor - half_window)
    hi = min(len(semantic_dom), anchor + half_window + 1)
    lines: List[str] = []
    used = 0
    for i in range(lo, hi):
        line = _format_single_dom_line(i, semantic_dom[i])
        add_len = len(line) + (1 if lines else 0)
        if used + add_len > max_chars:
            lines.append(f"...（锚点窗内已达 max_chars={max_chars}，后续行省略）")
            break
        used += add_len
        lines.append(line)
    return "\n".join(lines)


def _compact_dom_lines(
    semantic_dom: List[Dict[str, Any]],
    max_nodes: Optional[int] = 72,
    max_chars: Optional[int] = None,
) -> str:
    """
    将语义/全量 DOM 列表压成多行文本。``max_nodes`` 为 ``None`` 时表示不按条数截断（仍可能受 ``max_chars`` 限制）。
    """
    if max_nodes is None:
        slice_dom = semantic_dom
    else:
        slice_dom = semantic_dom[:max_nodes]
    lines: List[str] = []
    char_budget = max_chars
    used = 0
    for i, n in enumerate(slice_dom):
        line = _format_single_dom_line(i, n)
        if char_budget is not None:
            add_len = len(line) + (1 if lines else 0)
            if used + add_len > char_budget:
                lines.append(
                    f"... 已达 prompt 字符上限（max_chars={char_budget}），"
                    f"已输出 {len(lines)} 行，页面共 {len(semantic_dom)} 个节点"
                )
                break
            used += add_len
        lines.append(line)
    if max_nodes is not None and len(semantic_dom) > max_nodes:
        lines.append(f"... 共 {len(semantic_dom)} 个节点，仅展示前 {max_nodes} 个")
    return "\n".join(lines)


def should_post_verify_step(action: Dict[str, Any]) -> bool:
    t = (action.get("type") or "").strip().lower()
    return t in TYPES_POST_STEP_VERIFY


def verify_post_step_success(
    llm_client: Any,
    page: Any,
    action: Dict[str, Any],
    dispatch_success: bool,
    dispatch_message: str,
) -> Tuple[bool, Optional[Dict[str, Any]]]:
    """
    根据操作后的页面判断本步是否真正成功；**是否成功及失败理由仅由主校验 LLM 决定**（无本地正则覆盖）。

    返回值 ``(ok, retry_plan)``：``ok`` 为是否通过页面校验；若未通过且类型为
    fill/upload/click，``retry_plan`` 为第二次 LLM 给出的重试策略，否则为 ``None``。
    无 LLM 或 DOM 为空时 ``ok`` 回退为 ``dispatch_success``。
    """
    try:
        from src.ui.runtime.semantic_dom import extract_all_dom_for_post_verify, wait_dom_stable

        _intent = (action.get("intent") or "")[:120]
        _typ = (action.get("type") or "").strip().lower()
        if _typ == "api_call":
            from src.ui.extensions.api_call import skip_post_verify
            return skip_post_verify(dispatch_success)

        logger.info(
            "步骤后页面校验 verify_post_step_success 开始 | type=%s | intent=%s | dispatch_success=%s",
            _typ,
            _intent,
            dispatch_success,
        )

        # dispatch 返回后先等 DOM 短时稳定再抽语义 DOM，避免 SPA/弹窗过渡态误判
        wait_dom_stable(page, timeout=4000, quiet_ms=200)
        logger.info("步骤后校验【wait_dom_stable 完成】| type=%s", _typ)

        semantic_dom = extract_all_dom_for_post_verify(page)
        logger.info(
            "步骤后校验【extract_all_dom 完成】| type=%s | semantic_dom_nodes=%d",
            _typ,
            len(semantic_dom),
        )
        if not semantic_dom:
            logger.info(
                "步骤后校验【跳过 LLM】语义 DOM 为空，仅以 dispatch 为准 | "
                "dispatch_success=%s | dispatch_message=%s",
                dispatch_success,
                str(dispatch_message)[:300],
            )
            return (bool(dispatch_success), None)

        dom_txt = _compact_dom_lines(
            semantic_dom,
            max_nodes=None,
            max_chars=POST_VERIFY_DOM_PROMPT_MAX_CHARS,
        )
        url = ""
        try:
            url = page.url
        except Exception:
            pass

        anchor_block = ""
        if _typ == "fill":
            fv = str(action.get("value") or "").strip()
            ax = _find_fill_value_anchor_index(semantic_dom, fv)
            if ax is not None:
                ctx = _build_fill_anchor_context_block(semantic_dom, ax)
                anchor_block = (
                    f"【填写锚点附近 DOM（必查）】\n"
                    f"已在摘要中定位：与本次 value 完全一致的 input/textarea 约在索引 [{ax}]；"
                    f"以下为文档顺序上前后 ±{FILL_ANCHOR_HALF_WINDOW} 行节选。"
                    f"字段级校验/报错常在**相邻 `[索引]` 行**的其它节点上。\n\n"
                    f"{ctx}\n\n"
                )
                logger.info(
                    "步骤后校验【fill 锚点窗】| anchor_index=%s | window_half=%s",
                    ax,
                    FILL_ANCHOR_HALF_WINDOW,
                )
            else:
                anchor_block = (
                    "【填写锚点】未在摘要中匹配到与本次 value 完全一致的 input/textarea 行；"
                    "请在全量摘要中自行定位对应控件，并检查**其前后相邻 `[索引]`** 是否有校验/错误文案。\n\n"
                )

        user = (
            "说明：判定与 reason 须遵守系统提示中的「证据归因」规则（失败时勿用无关字段的 placeholder 当理由）。\n\n"
            f"{anchor_block}"
            f"dispatch_success={dispatch_success}\n"
            f"dispatch_message={dispatch_message!s}\n\n"
            f"type={action.get('type')}\n"
            f"intent={action.get('intent')}\n"
            f"value={action.get('value')!r}\n\n"
            f"当前 URL：{url}\n\n"
            f"页面元素摘要：\n{dom_txt}\n"
        )
        logger.info(
            "步骤后校验【调用 LLM 前】| type=%s | intent=%s | dispatch_success=%s | "
            "dispatch_message=%s | url=%s | semantic_dom_nodes=%d",
            _typ,
            _intent,
            dispatch_success,
            str(dispatch_message)[:300],
            url[:300] if url else "",
            len(semantic_dom),
        )

        raw = llm_client.llm.chat(
            prompt=user,
            system_prompt=POST_STEP_VERIFY_SYSTEM,
        )
        raw_s = raw if isinstance(raw, str) else str(raw)
        logger.info(
            "步骤后校验【LLM 原始返回】| type=%s | raw_len=%d | raw_head=%s",
            _typ,
            len(raw_s),
            raw_s[:800].replace("\n", "\\n") if raw_s else "(空)",
        )

        try:
            data = llm_client._extract_json(raw)
        except Exception as parse_err:
            logger.warning(
                "步骤后校验【JSON 解析失败】| type=%s | err=%s | raw_head=%s",
                _typ,
                parse_err,
                raw_s[:600].replace("\n", "\\n") if raw_s else "",
            )
            return (bool(dispatch_success), None)

        if not isinstance(data, dict):
            logger.warning(
                "步骤后校验【解析结果非对象】| type=%s | data=%r | raw_head=%s",
                _typ,
                data,
                raw_s[:400].replace("\n", "\\n") if raw_s else "",
            )
            return (bool(dispatch_success), None)

        step_ok = data.get("step_success")
        llm_reason = (data.get("reason") or "").strip()

        if step_ok is True:
            if not llm_reason:
                logger.info(
                    "步骤后校验【判定成功】| type=%s | intent=%s | "
                    "llm_reason=(模型未返回 reason，建议检查提示词遵从度)",
                    _typ,
                    _intent,
                )
            else:
                logger.info(
                    "步骤后校验【判定成功】| type=%s | intent=%s | llm_reason=%s",
                    _typ,
                    _intent,
                    llm_reason[:800],
                )
            return (True, None)

        if step_ok is False:
            logger.info(
                "步骤后校验【判定失败】| type=%s | intent=%s | llm_reason=%s",
                _typ,
                _intent,
                llm_reason[:800] if llm_reason else "(模型未返回 reason)",
            )
            plan = _llm_plan_post_verify_retry(
                llm_client,
                action,
                dispatch_success,
                dispatch_message,
                llm_reason or "(无 reason)",
                dom_txt,
                url,
            )
            return (False, plan)

        logger.warning(
            "步骤后校验【step_success 缺失或非法】| type=%s | step_success=%r | reason=%s | parsed_keys=%s | raw_head=%s",
            _typ,
            step_ok,
            llm_reason[:300] if llm_reason else "",
            list(data.keys()),
            raw_s[:400].replace("\n", "\\n") if raw_s else "",
        )
        return (bool(dispatch_success), None)
    except Exception as e:
        logger.warning(
            "步骤后校验【流程异常】以 dispatch 结果为准 | type=%s | intent=%s | dispatch_success=%s | err=%s",
            (action.get("type") or ""),
            str(action.get("intent") or "")[:160],
            dispatch_success,
            e,
        )
        return (bool(dispatch_success), None)


def _norm_sel(s: str) -> str:
    return (s or "").strip()


def _is_ancestor_or_descendant(s: str, e: str) -> bool:
    """判断两个 CSS 选择器是否存在祖先/后代路径关系。
    仅处理简单空格分隔的复合选择器路径，如 'div > .form' 包含 '.form'。
    CSS 组合子（>, +, ~）本身不是选择器层级，需过滤后再比较路径前缀。
    """
    _COMBINATORS = {">", "+", "~"}
    s_parts = [p.strip() for p in s.split() if p.strip() and p.strip() not in _COMBINATORS]
    e_parts = [p.strip() for p in e.split() if p.strip() and p.strip() not in _COMBINATORS]
    if not s_parts or not e_parts:
        return False
    short, long = (s_parts, e_parts) if len(s_parts) <= len(e_parts) else (e_parts, s_parts)
    for i, sp in enumerate(short):
        if sp != long[i]:
            return False
    return True


def is_selector_excluded(selector: str, excluded: List[str]) -> bool:
    """判断 selector 是否在排除列表中（精确匹配或祖先/后代路径关系，避免重复点同一控件）。"""
    s = _norm_sel(selector)
    if not s or s in ("body", "TOAST_SEARCH", "NEGATIVE_ASSERT"):
        return False
    for ex in excluded:
        e = _norm_sel(ex)
        if not e:
            continue
        if s == e or _is_ancestor_or_descendant(s, e):
            return True
    return False


__all__ = [
    "TYPES_POST_STEP_VERIFY",
    "POST_STEP_VERIFY_SYSTEM",
    "should_post_verify_step",
    "verify_post_step_success",
    "is_selector_excluded",
]
