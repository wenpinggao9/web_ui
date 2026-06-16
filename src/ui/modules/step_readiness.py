"""执行主动作前：判断当前页是否满足下一步意图，不满足则按页面摘要生成并执行恢复动作（DOM 模式）。"""

from __future__ import annotations

import json
import logging
import re
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from src.ui.modules.step_post_verify import should_post_verify_step, verify_post_step_success

logger = logging.getLogger(__name__)

READINESS_SYSTEM_PROMPT = """你是 UI 自动化「就绪判断与恢复」助手。你会收到：
1) 当前页面 URL
2) 当前可见元素摘要（索引、标签、短文本）
3) 即将执行的下一条动作 (type + intent)

请判断：**以当前页面状态，是否可以直接执行该动作**（例如已在正确模块、弹窗已打开、表单可见等）。

额外规则 (必填项)：
- 若页面存在未填写的必填项，且下一步是提交/保存/发布/确认等"提交类动作"，必须判定为 ready=false。
- 此时 recovery_actions 需要优先包含"先补全必填项"的动作，再继续提交。

- 若**已满足**，输出：{"ready": true}
- 若**未满足**，输出：{"ready": false, "recovery_actions": [...]}
  `recovery_actions` 应包含 1～5 条最小必要**的界面操作，使页面进入可执行下一条动作的状态。每条必须为 JSON 对象：
  - `type`：仅允许 `click`、`fill`、`goto`、`wait`（需要上传时用 click 打开选择器即可，勿输出 upload）
  - `intent`：自然语言，描述该步操作意图（必填）
  - `value`：仅 fill 或 wait 可能需要（wait 为秒数数字）

禁止输出 CSS/XPath 等 selector；不要输出与下一条动作重复的无意义点击。

只输出一个 JSON 对象，不要其它文字。"""

_TYPES_WITH_READINESS = frozenset({"click", "hover", "fill", "upload", "goto"})


def _is_submit_like_action(next_action: Dict[str, Any]) -> bool:
    """粗粒度识别提交/保存类动作。只在动作类型为 click 时判定。"""
    action_type = str(next_action.get("type") or "").lower().strip()
    if action_type != "click":
        return False
    intent = str(next_action.get("intent") or "").lower()
    submit_keywords = (
        "保存",
        "提交",
        "确认",
        "发布",
        "完成",
        "新增",
        "创建",
        "save",
        "submit",
        "confirm",
    )
    # 用子串匹配：只要 intent 中包含关键词即可
    # 之前用词边界匹配会漏掉"保存设置"这种复合词
    for kw in submit_keywords:
        if kw in intent:
            return True
    return False


def _detect_unfilled_required_fields(page: Any, max_items: int = 8) -> List[str]:
    """
    通过页面真实 DOM 检测未填写的必填项（优先用于 pre_step_readiness 的"提交前校验"）。
    除原生 required / aria-required / class 外，会读取 label 上 ::before/::after 的 content（如 Element Plus 红色星号），
    并识别 .el-form-item__required 等独立星号节点。
    """
    try:
        rows = page.evaluate(
            """(maxItems) => {
                const out = [];
                const seen = new Set();
                const controls = Array.from(document.querySelectorAll('input,textarea,select,[role="combobox"]'));
                const text = (el) => ((el && (el.innerText || el.textContent)) || '').replace(/\\s+/g,' ').trim();
                const firstText = (...vals) => {
                  for (const v of vals) { if (v && String(v).trim()) return String(v).trim(); }
                  return '';
                };
                /** 伪元素 ::before / ::after 的 content 是否为必填星号（无原生 required 时常见） */
                const pseudoContentIsRequiredStar = (el) => {
                  if (!el || el.nodeType !== 1) return false;
                  const starCodes = new Set([0x002a, 0xff0a, 0x2731, 0x2605, 0x22c6, 0xfe61]);
                  try {
                    for (const pseudo of ['::before', '::after']) {
                      const raw = window.getComputedStyle(el, pseudo).content;
                      if (!raw || raw === 'none' || raw === 'normal') continue;
                      const s = raw.replace(/^["']|["']$/g, '').trim();
                      if (!s) continue;
                      if (s === '*') return true;
                      const cp = s.codePointAt(0);
                      if (s.length <= 2 && starCodes.has(cp)) return true;
                    }
                  } catch (e) {}
                  return false;
                };
                /** 表单项是否呈现为必填（含仅 CSS 星号、无 is-required class 的情况） */
                const formItemLooksRequired = (formItem) => {
                  if (!formItem) return false;
                  const formCls = (formItem.className || '').toString();
                  if (/required|is-required|ant-form-item-required|el-form-item--required|el-form-item__label-required/i.test(formCls)) return true;
                  const labelSelectors = [
                    '.el-form-item__label',
                    'label.el-form-item__label',
                    '.ant-form-item-label label',
                    '.ant-form-item-label',
                    'label.form-item-label',
                    'label',
                  ];
                  for (const sel of labelSelectors) {
                    const nodes = formItem.querySelectorAll(sel);
                    for (const lb of nodes) {
                      if (!lb) continue;
                      if (lb.closest('.el-form-item__content, .ant-form-item-control-input-content')) continue;
                      const t = text(lb);
                      if (t && /\\*/.test(t)) return true;
                      if (pseudoContentIsRequiredStar(lb)) return true;
                    }
                  }
                  if (formItem.querySelector('.el-form-item__required, .ant-form-item-required, [class*="required-mark"], [class*="form-item__required"]')) return true;
                  if (pseudoContentIsRequiredStar(formItem)) return true;
                  return false;
                };
                const isRequired = (el) => {
                  if (!el) return false;
                  const ariaReq = (el.getAttribute('aria-required') || '').toLowerCase();
                  if (ariaReq === 'true' || ariaReq === '1') return true;
                  if (el.required) return true;
                  const cls = (el.className || '').toString();
                  if (/required|is-required|ant-form-item-required|el-form-item__label-required/i.test(cls)) return true;
                  const formItem = el.closest('.el-form-item, .ant-form-item, .form-item, [class*="form-item"]');
                  if (formItem) {
                    const formCls = (formItem.className || '').toString();
                    if (/required|is-required|ant-form-item-required|el-form-item--required/i.test(formCls)) return true;
                    const lb = formItem.querySelector('label,.el-form-item__label,.ant-form-item-label,label span');
                    const lbText = text(lb);
                    if (lbText && /\\*/.test(lbText)) return true;
                    if (formItemLooksRequired(formItem)) return true;
                  }
                  const lbFor = el.id ? document.querySelector(`label[for="${el.id}"]`) : null;
                  if (lbFor && /\\*/.test(text(lbFor))) return true;
                  if (lbFor && pseudoContentIsRequiredStar(lbFor)) return true;
                  return false;
                };
                const isFilled = (el) => {
                  if (!el) return true;
                  const tag = (el.tagName || '').toLowerCase();
                  const type = (el.getAttribute('type') || '').toLowerCase();
                  if (type === 'hidden' || el.disabled || el.readOnly) return true;
                  if (type === 'checkbox' || type === 'radio') return !!el.checked;
                  let v = '';
                  if ('value' in el) v = String(el.value || '').trim();
                  if (!v && tag === 'select') v = String(el.options?.[el.selectedIndex]?.value || '').trim();
                  if (!v && (el.getAttribute('role') || '').toLowerCase() === 'combobox') {
                    v = String(el.getAttribute('aria-label') || '').trim();
                  }
                  return !!v;
                };
                const resolveLabel = (el) => {
                  const formItem = el.closest('.el-form-item, .ant-form-item, .form-item, [class*="form-item"]');
                  const lb = formItem ? formItem.querySelector('label,.el-form-item__label,.ant-form-item-label,label span') : null;
                  return firstText(
                    text(lb).replace('*', '').trim(),
                    el.getAttribute('aria-label'),
                    el.getAttribute('placeholder'),
                    el.getAttribute('name'),
                    el.id,
                    (el.tagName || '').toLowerCase()
                  );
                };
                for (const el of controls) {
                  if (!isRequired(el) || isFilled(el)) continue;
                  const key = resolveLabel(el);
                  if (!key || seen.has(key)) continue;
                  seen.add(key);
                  out.push(key);
                  if (out.length >= maxItems) break;
                }
                return out;
            }""",
            int(max_items),
        )
        if not isinstance(rows, list):
            return []
        return [str(x).strip() for x in rows if str(x or "").strip()]
    except Exception as e:
        logger.debug("检测未填写必填项失败（跳过）: %s", e)
        return []


def _compact_dom_lines(semantic_dom: List[Dict[str, Any]], max_nodes: int = 72) -> str:
    # 当页面存在弹窗（in_dialog 或 role=dialog）时，
    # 优先输出弹窗内的节点，避免弹窗DOM排在第72个之后被截断丢失
    dialog_nodes: List[Dict[str, Any]] = []
    other_nodes: List[Dict[str, Any]] = []
    has_dialog = any(
        bool(n.get("in_dialog")) or str(n.get("role", "")).lower() == "dialog"
        for n in semantic_dom
    )
    if has_dialog:
        for n in semantic_dom:
            if bool(n.get("in_dialog")) or str(n.get("role", "")).lower() == "dialog":
                dialog_nodes.append(n)
            else:
                other_nodes.append(n)
        # 弹窗内节点优先，剩余位置给背景页节点
        ordered = dialog_nodes + other_nodes
    else:
        ordered = semantic_dom

    lines: List[str] = []
    for n in ordered[:max_nodes]:
        tag = (n.get("tag") or "?").lower()
        text = (n.get("text") or "").strip().replace("\n", " ")
        if len(text) > 96:
            text = text[:93] + "..."
        role = n.get("role") or ""
        cls = str(n.get("class") or "").strip()
        cls_short = ""
        if cls:
            cls_short = cls[:48] + ("..." if len(cls) > 48 else "")
        node_id = str(n.get("id") or "").strip()
        aria_label = str(n.get("aria-label") or "").strip()
        in_dialog = bool(n.get("in_dialog"))
        z_index = str(n.get("zIndex") or "").strip()

        extras: List[str] = []
        if role:
            extras.append(f"role={role}")
        if node_id:
            extras.append(f"id={node_id}")
        if aria_label:
            extras.append(f"aria-label={aria_label}")
        if cls_short:
            extras.append(f"class={cls_short}")
        if in_dialog:
            extras.append("in_dialog=true")
        if z_index:
            extras.append(f"z={z_index}")
        extra_part = (" " + " ".join(extras)) if extras else ""
        orig_idx = n.get("original_index", 0)
        lines.append(f"[{orig_idx}] <{tag}>{extra_part} {text}")
    if len(semantic_dom) > max_nodes:
        lines.append(f"... 共 {len(semantic_dom)} 个节点，仅展示前 {max_nodes} 个")
    return "\n".join(lines)


def run_pre_step_readiness_and_recovery(
    dispatcher: Any,
    llm_client: Any,
    next_action: Dict[str, Any],
    case_id: str,
    *,
    step_index: int,
    max_recovery_actions: int = 5,
    post_verify_llm: Optional[Any] = None,
) -> Tuple[List[Dict[str, Any]], bool]:
    """
    若当前页不满足下一条主动作，执行恢复动作。

    Args:
        post_verify_llm: 若传入且恢复动作为步骤后校验适用类型，则在 dispatch 成功后调用
            ``verify_post_step_success``，与主流程步骤后校验一致。

    Returns:
        (extra_result_rows, skipped_due_to_error)
        extra_result_rows: 追加到批次结果中的步骤记录（恢复动作）
        skipped_due_to_error: True 表示就绪判断失败时跳过（不阻塞主动作）
    """
    act_type = (next_action.get("type") or "").lower()
    if act_type not in _TYPES_WITH_READINESS:
        return [], False

    try:
        from src.ui.runtime.semantic_dom import extract

        page = dispatcher.page

        # 在就绪判断之前，先恢复之前 fill 丢失的值
        # （Vue/React 等框架重渲染可能用 data model 覆盖 DOM，导致 fill 写入的值丢失）
        try:
            dispatcher._recover_lost_fill_values()
        except Exception:
            pass

        semantic_dom = extract(page)
        if not semantic_dom:
            logger.debug("就绪判断：语义 DOM 为空，跳过")
            return [], False

        dom_txt = _compact_dom_lines(semantic_dom)
        required_missing = _detect_unfilled_required_fields(page)

        for idx, elem in enumerate(semantic_dom):
            if "original_index" not in elem:
                elem["original_index"] = idx

        dom_txt = _compact_dom_lines(semantic_dom)
        required_missing = _detect_unfilled_required_fields(page)
        url = ""
        try:
            url = page.url
        except Exception:
            pass

        user = (
            f"当前 URL：{url}\n\n"
            f"即将执行的动作：\n"
            f"type={next_action.get('type')}\n"
            f"intent={next_action.get('intent')}\n"
            f"value={next_action.get('value')!r}\n\n"
            f"页面未填写必填项（若无则为空）：{required_missing}\n\n"
            f"页面元素摘要：\n{dom_txt}\n"
        )
        raw = llm_client.llm.chat(
            prompt=user,
            system_prompt=READINESS_SYSTEM_PROMPT,
        )
        data = llm_client._extract_json(raw)
        if data.get("ready") is True:
            logger.info("就绪判断：页面已满足步骤 %s 的 intent", step_index)
            return [], False

        reason = data.get("reason")
        reason_s = str(reason).strip() if reason is not None else ""
        intent_short = str(next_action.get("intent") or "")[:200]
        if reason_s:
            logger.info(
                "就绪判断：未通过（LLM）| step=%s | type=%s | intent=%s | reason=%s",
                step_index,
                next_action.get("type"),
                intent_short,
                reason_s,
            )
        else:
            tail = (raw or "").strip()
            if len(tail) > 400:
                tail = tail[:400] + "..."
            logger.info(
                "就绪判断：未通过（LLM 未返回 reason）| step=%s | type=%s | intent=%s | parsed_keys=%s | raw_tail=%s",
                step_index,
                next_action.get("type"),
                intent_short,
                list(data.keys()),
                tail,
            )

        raw_list = data.get("recovery_actions") or []

        # 对提交/保存类动作：若 LLM 返回的 recovery 中包含 fill，
        # 说明它想用编造的假值补填"缺失"字段。但之前步骤已经 fill 过真实值，
        # 值丢失是 Vue 重渲染导致的，用假值覆盖会破坏用例语义。
        # 正确做法：跳过 recovery，直接执行主动作（点保存），
        # 若真有必填项为空，表单自有校验会提示——这才是合理的反馈。
        if _is_submit_like_action(next_action) and any(
            str(a.get("type") or "").lower() == "fill" for a in raw_list
        ):
            has_fill_recovery = True
            logger.info(
                "就绪恢复跳过：提交类动作存在 fill recovery，跳过以避免 LLM 编造值覆盖真实值 | step=%s | intent=%s",
                step_index,
                intent_short[:100],
            )
            return [], False
        if not isinstance(raw_list, list):
            logger.warning(
                "就绪判断：recovery_actions 非列表，跳过恢复 | step=%s | reason=%s",
                step_index,
                reason_s or "(无)",
            )
            return [], False

        # 若是提交/保存类动作，且必填检测已判定"无缺失"，则只移除与提交意图无关的 fill 恢复；
        # 保留与提交上下文相关的 fill（如提交表单前填必填字段），避免 DOM 检测盲区导致遗漏。
        if required_missing == [] and _is_submit_like_action(next_action):
            main_intent_lower = str(next_action.get("intent") or "").lower()
            kept: List[Dict[str, Any]] = []
            removed = 0
            for x in raw_list:
                if not (isinstance(x, dict) and str(x.get("type") or "").lower() == "fill"):
                    kept.append(x)
                    continue
                fill_intent = str(x.get("intent") or "").lower()
                fill_value = str(x.get("value") or "").lower()
                # 若 fill 的意图或值与主提交动作意图有交集，保留
                if fill_intent and any(kw in fill_intent for kw in re.split(r"[\s,，。、]+", main_intent_lower) if len(kw) >= 2):
                    kept.append(x)
                elif fill_value and fill_value in main_intent_lower:
                    kept.append(x)
                else:
                    removed += 1
            raw_list = kept
            if removed:
                logger.info(
                    "就绪恢复过滤：提交类动作且必填无缺失，跳过无关 fill 恢复动作 | step=%s | removed=%d | remain=%d",
                    step_index, removed, len(raw_list),
                )
            if not raw_list:
                return [], False

        # 若主动作是提交/保存类动作（如"保存设置"、"提交表单"），
        # 从恢复动作中移除与主动作意图相同或高度相似的点击操作，
        # 防止恢复动作越权替主动作执行提交，导致页面状态变更后主步骤执行失败。
        if _is_submit_like_action(next_action):
            main_intent = str(next_action.get("intent") or "").lower()
            submit_kw = ("保存", "提交", "确认", "发布", "完成", "新增", "创建", "save", "submit", "confirm", "create")
            filtered = []
            for x in raw_list:
                if not isinstance(x, dict):
                    filtered.append(x)
                    continue
                ra_type = str(x.get("type") or "").lower()
                ra_intent = str(x.get("intent") or "").lower()
                if ra_type == "click" and any(k in ra_intent and k in main_intent for k in submit_kw if len(k) >= 2):
                    logger.info(
                        "就绪恢复过滤：移除与主动作意图相同的提交类点击 | step=%s | intent=%s",
                        step_index,
                        ra_intent[:100],
                    )
                    continue
                filtered.append(x)
            raw_list = filtered

        results: List[Dict[str, Any]] = []
        for j, ra in enumerate(raw_list[:max_recovery_actions], start=1):
            if not isinstance(ra, dict):
                continue
            try:
                norm = llm_client._normalize_action(ra)
            except Exception as ne:
                logger.warning("恢复动作校验失败，跳过: %s | %s", ra, ne)
                continue
            ok, msg = dispatcher.dispatch(norm, case_id=f"{case_id}__recover_{step_index}_{j}")
            verify_ok: Optional[bool] = None
            post_retry_plan: Optional[Dict[str, Any]] = None
            if ok and post_verify_llm is not None and should_post_verify_step(norm):
                logger.info(
                    "就绪恢复动作步骤后校验 | recover=%s | type=%s | intent=%s",
                    j,
                    norm.get("type"),
                    str(norm.get("intent") or "")[:120],
                )
                try:
                    verify_ok, post_retry_plan = verify_post_step_success(
                        post_verify_llm,
                        dispatcher.page,
                        norm,
                        ok,
                        msg,
                    )
                except Exception as ve:
                    logger.warning("就绪恢复动作步骤后校验异常，以 dispatch 结果为准: %s", ve)
                    verify_ok = bool(ok)
                    post_retry_plan = None
            final_ok = ok if verify_ok is None else (ok and verify_ok)
            row_msg = msg
            if ok and verify_ok is False:
                row_msg = f"{msg} | 步骤后页面校验判定未成功（恢复动作 intent={norm.get('intent')!r}）"
            row = {
                "step": f"恢复{j}（先于主步骤{step_index}）: {norm.get('type')}",
                "action": norm,
                "success": final_ok,
                "status": "passed" if final_ok else "failed",
                "message": row_msg,
                "timestamp": datetime.now().isoformat(),
                "readiness_recovery": True,
            }
            if verify_ok is not None:
                row["post_verify_ok"] = verify_ok
            if post_retry_plan is not None:
                row["post_verify_retry_plan"] = post_retry_plan
            results.append(row)
            if not ok:
                logger.warning("恢复动作执行失败，仍继续尝试主步骤: %s", msg)
            elif verify_ok is False:
                logger.warning(
                    "恢复动作 dispatch 成功但步骤后校验未通过，仍继续尝试主步骤 | %s",
                    row_msg[:300],
                )

        if results:
            logger.info("就绪判断：已执行 %d 条恢复动作（主步骤 %s）", len(results), step_index)
        return results, False

    except Exception as e:
        logger.warning("就绪判断/恢复异常，继续执行主步骤: %s", e, exc_info=True)
        return [], True


__all__ = [
    "run_pre_step_readiness_and_recovery",
    "READINESS_SYSTEM_PROMPT",
    "_TYPES_WITH_READINESS",
]
