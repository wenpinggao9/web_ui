"""文件管理器：创建批次目录和用例级目录结构"""

from __future__ import annotations

import json
import logging
import time
from datetime import datetime
from html import escape
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)


class FileManager:
    """管理测试执行的文件和目录结构"""

    def __init__(
        self,
        base_output_dir: str = "output/ui_test",
        code_output_dir: Optional[str] = None,
        save_debug_files: bool = True,
        task_id: Optional[str] = None,
        repo_root: Optional[Path] = None,
        watermark: Optional[Dict[str, Any]] = None,
    ):
        """
        初始化文件管理器

        Args:
            base_output_dir: 基础输出目录（用于存放报告、日志、截图等）
            code_output_dir: UI测试代码存放目录（可选，如果为None则使用base_output_dir）
            save_debug_files: 是否保存调试文件到本地，默认True
            task_id: 任务ID（可选，用于报告路径语义化）
            repo_root: 仓库根目录；若提供，则 save_playwright_code 写入 ``<repo_root>/e2e/*.spec.ts``
            watermark: 报告水印配置（见 config settings ui_automation.watermark）
        """
        self.base_output_dir = Path(base_output_dir)
        self.code_output_dir = Path(code_output_dir) if code_output_dir else self.base_output_dir
        self.repo_root: Optional[Path] = Path(repo_root).resolve() if repo_root else None
        self.batch_timestamp: Optional[str] = None
        self.batch_dir: Optional[Path] = None
        self.save_debug_files = save_debug_files
        self.task_id: Optional[str] = task_id
        from src.utils.watermark import load_watermark_config

        self.watermark = watermark if watermark is not None else load_watermark_config({})

    def create_batch(self) -> str:
        """
        创建批次目录（时间戳）

        Returns:
            批次时间戳字符串
        """
        self.batch_timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        self.batch_dir = self.base_output_dir / self.batch_timestamp
        self.batch_dir.mkdir(parents=True, exist_ok=True)
        return self.batch_timestamp

    def get_case_dir(self, feature_titles: List[str], case_id: str) -> Path:
        """
        获取用例目录路径（不创建）

        Args:
            feature_titles: 模块链路 [一级, 二级, 三级]
            case_id: 用例ID

        Returns:
            用例目录路径
        """
        if not self.batch_dir:
            raise ValueError("批次目录未创建，请先调用 create_batch()")

        case_dir = self.batch_dir
        for title in feature_titles:
            if title:
                safe_title = self._sanitize_filename(title)
                case_dir = case_dir / safe_title

        safe_case_id = self._sanitize_filename(case_id)
        case_dir = case_dir / safe_case_id

        return case_dir

    def create_case_dir(self, feature_titles: List[str], case_id: str) -> Path:
        """
        创建用例目录及其子目录

        Args:
            feature_titles: 模块链路 [一级, 二级, 三级]
            case_id: 用例ID

        Returns:
            用例目录路径
        """
        case_dir = self.get_case_dir(feature_titles, case_id)
        case_dir.mkdir(parents=True, exist_ok=True)

        (case_dir / "screenshots").mkdir(exist_ok=True)
        (case_dir / "report").mkdir(exist_ok=True)

        if self.save_debug_files:
            (case_dir / "semantic_dom").mkdir(exist_ok=True)

        return case_dir

    def save_parsed_case(self, case_dir: Path, parsed_case: Dict[str, Any]) -> Optional[Path]:
        """保存解析后的用例 JSON"""
        if not self.save_debug_files:
            return None

        file_path = case_dir / "parsed_case.json"
        with file_path.open("w", encoding="utf-8") as f:
            json.dump(parsed_case, f, ensure_ascii=False, indent=2)

        logger.debug(f"解析后的用例已保存到本地: {file_path}")
        return file_path

    def save_prompt(self, case_dir: Path, prompt: str) -> Optional[Path]:
        """保存模型 Prompt"""
        if not self.save_debug_files:
            return None

        file_path = case_dir / "model_prompt_used.md"
        file_path.write_text(prompt, encoding="utf-8")

        logger.debug(f"模型 Prompt 已保存到本地: {file_path}")
        return file_path

    def save_raw_output(self, case_dir: Path, raw_output: str) -> Optional[Path]:
        """保存模型原始输出"""
        if not self.save_debug_files:
            return None

        file_path = case_dir / "model_raw_output.json"
        data = {"raw_response": raw_output, "saved_at": datetime.now().isoformat()}
        with file_path.open("w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)

        logger.debug(f"模型原始输出已保存到本地: {file_path}")
        return file_path

    def save_playwright_code(self, case_dir: Path, code: str, feature_titles: Optional[List[str]] = None, case_id: Optional[str] = None) -> Path:
        """
        保存自动生成的 Playwright 代码到本地

        若构造时传入 ``repo_root``：统一写入 ``<repo_root>/e2e/playwright_<case_id>_<timestamp>.spec.ts``。
        否则沿用旧逻辑（code_output_dir 或 case_dir，后缀 ``.ts``）。
        """
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:-3]

        if self.repo_root:
            e2e_dir = self.repo_root / "e2e"
            e2e_dir.mkdir(parents=True, exist_ok=True)
            safe_case = self._sanitize_filename(case_id) if case_id else "case"
            file_path = e2e_dir / f"playwright_{safe_case}_{timestamp}.spec.ts"
        elif feature_titles and case_id:
            code_case_dir = self.code_output_dir
            if self.batch_timestamp:
                code_case_dir = code_case_dir / self.batch_timestamp
            for title in feature_titles:
                if title:
                    safe_title = self._sanitize_filename(title)
                    code_case_dir = code_case_dir / safe_title
            safe_case_id = self._sanitize_filename(case_id)
            code_case_dir = code_case_dir / safe_case_id
            code_case_dir.mkdir(parents=True, exist_ok=True)
            file_path = code_case_dir / f"playwright_test_{timestamp}.ts"
        else:
            file_path = case_dir / f"playwright_test_{timestamp}.ts"

        file_path.write_text(code, encoding="utf-8")
        logger.info(f"Playwright 代码已保存到本地: {file_path}")
        return file_path

    def save_process_log(self, case_dir: Path, log_data: Dict[str, Any]) -> Optional[Path]:
        """保存执行过程日志"""
        if not self.save_debug_files:
            return None

        file_path = case_dir / "process_log.json"
        log_data["saved_at"] = datetime.now().isoformat()
        with file_path.open("w", encoding="utf-8") as f:
            json.dump(log_data, f, ensure_ascii=False, indent=2)

        logger.debug(f"执行过程日志已保存到本地: {file_path}")
        return file_path

    def save_semantic_dom(self, case_dir: Path, semantic_dom: List[Dict[str, Any]], intent: str, action_type: str) -> Optional[Path]:
        """保存语义 DOM"""
        if not self.save_debug_files:
            return None

        semantic_dom_dir = case_dir / "semantic_dom"
        semantic_dom_dir.mkdir(exist_ok=True)

        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:-3]
        safe_intent = intent.replace("/", "_").replace("\\", "_").replace('"', "_").replace("?", "_").replace("*", "_").replace(":", "_").replace("<", "_").replace(">", "_").replace("|", "_")[:50]
        filename = f"{action_type}_{safe_intent}_{timestamp}.json"
        file_path = semantic_dom_dir / filename

        data = {
            "intent": intent,
            "action_type": action_type,
            "timestamp": datetime.now().isoformat(),
            "element_count": len(semantic_dom),
            "semantic_dom": semantic_dom
        }

        try:
            with file_path.open("w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)

            logger.info("语义 DOM 已保存到本地: %s (共 %d 个元素)", file_path.name, len(semantic_dom))
        except Exception as e:
            logger.warning("保存语义 DOM 失败: %s", e)
            return None

        return file_path

    def save_screenshot(self, case_dir: Path, screenshot_name: Optional[str] = None) -> Path:
        """获取截图保存路径（不实际截图）"""
        screenshots_dir = case_dir / "screenshots"
        screenshots_dir.mkdir(parents=True, exist_ok=True)

        if screenshot_name:
            if not screenshot_name.endswith('.png'):
                filename = f"{screenshot_name}.png"
            else:
                filename = screenshot_name
        else:
            filename = f"{time.strftime('%Y%m%d_%H%M%S')}.png"

        return screenshots_dir / filename

    def save_report(self, case_dir: Path, report_data: Dict[str, Any], format: str = "json") -> Path:
        """保存测试报告"""
        case_id = report_data.get("case_id", "unknown")
        task_id = self.task_id or "unknown_task"

        report_subdir = f"{task_id}_{case_id}"
        report_dir = case_dir / "report" / report_subdir
        report_dir.mkdir(parents=True, exist_ok=True)

        if format == "json":
            file_path = report_dir / f"result_{task_id}_{case_id}.json"
            from src.utils.watermark import apply_watermark_to_report

            payload = dict(report_data)
            apply_watermark_to_report(payload, self.watermark)
            with file_path.open("w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, indent=2)
            logger.debug(f"测试报告已保存到本地: {file_path}")
        elif format == "html":
            file_path = report_dir / f"report_{task_id}_{case_id}.html"
            html_content = self._generate_html_report(report_data)
            file_path.write_text(html_content, encoding="utf-8")
            logger.debug(f"测试报告已保存到本地: {file_path}")
        else:
            raise ValueError(f"不支持的报告格式: {format}")

        return file_path

    def get_report_info(self, case_dir: Path, case_id: str) -> Dict[str, Any]:
        """获取用例报告的详细信息（用于 API 返回）"""
        task_id = self.task_id or "unknown_task"
        report_subdir = f"{task_id}_{case_id}"
        report_dir = case_dir / "report" / report_subdir

        return {
            "type": "final",
            "task_id": task_id,
            "case_id": case_id,
            "html_url": str(report_dir / f"report_{task_id}_{case_id}.html"),
            "json_url": str(report_dir / f"result_{task_id}_{case_id}.json"),
            "playwright_url": str(report_dir / "playwright" / "index.html"),
        }

    def cleanup(self):
        """清理资源"""
        pass

    def _sanitize_filename(self, filename: str) -> str:
        """清理文件名中的非法字符"""
        illegal_chars = r'<>:"/\|?*'
        for char in illegal_chars:
            filename = filename.replace(char, "_")
        filename = filename.strip(" .")
        return filename or "unknown"

    def _remove_empty_dirs(self, dir_path: Path, stop_at: Path) -> None:
        """递归删除空目录，直到遇到非空目录或到达停止目录"""
        try:
            if not dir_path.exists() or not dir_path.is_dir():
                return

            try:
                if dir_path.resolve() == stop_at.resolve():
                    return
            except (OSError, ValueError):
                if str(dir_path) == str(stop_at):
                    return

            try:
                if any(dir_path.iterdir()):
                    return
            except (OSError, PermissionError):
                return

            try:
                dir_path.rmdir()
                logger.debug(f"已删除空目录: {dir_path}")
                if dir_path.parent != dir_path:
                    self._remove_empty_dirs(dir_path.parent, stop_at)
            except (OSError, PermissionError) as e:
                logger.debug(f"删除目录失败: {dir_path}, 错误: {e}")
        except Exception as e:
            logger.debug(f"删除空目录时发生异常: {dir_path}, 错误: {e}")

    def _generate_html_report(self, report_data: Dict[str, Any]) -> str:
        """生成 HTML 报告（含可观测性面板）"""
        steps_html = ""
        for idx, step in enumerate(report_data.get("details", []), start=1):
            status_class = (
                "border-green-500 bg-green-50" if step.get("success") else "border-red-500 bg-red-50"
            )
            badge = (
                '<span class="px-3 py-1 rounded-full text-xs font-medium bg-green-100 text-green-700">通过</span>'
                if step.get("success") else
                '<span class="px-3 py-1 rounded-full text-xs font-medium bg-red-100 text-red-700">失败</span>'
            )
            action = step.get("action", {})
            action_type = action.get("type", "")
            intent = str(action.get("intent", ""))[:80]
            selector_source = (
                "cache" if action.get("_selector_from_cache") else
                "memory" if action.get("_selector_from_memory") else
                "rule" if action.get("_selector_from_rule_engine") else
                "learn" if action.get("_selector_from_structure_learner") else
                "skill" if action.get("_selector_from_skill") else "llm"
            )
            source_badge = {
                "cache": "bg-yellow-100 text-yellow-700",
                "memory": "bg-blue-100 text-blue-700",
                "rule": "bg-purple-100 text-purple-700",
                "learn": "bg-indigo-100 text-indigo-700",
                "skill": "bg-teal-100 text-teal-700",
                "llm": "bg-gray-100 text-gray-600",
            }.get(selector_source, "bg-gray-100 text-gray-600")

            steps_html += f"""
            <div class="border-l-4 {status_class} rounded-lg p-4 mb-3 shadow-sm">
              <div class="flex items-center justify-between">
                <div class="flex items-center">
                  {badge}
                  <span class="font-semibold ml-2">步骤 {idx}</span>
                  <span class="ml-2 text-sm text-gray-600">{escape(action_type)}</span>
                  <span class="ml-2 text-sm text-gray-500">{escape(intent)}</span>
                </div>
                <span class="text-xs px-2 py-0.5 rounded {source_badge}">{selector_source}</span>
              </div>
              <p class="text-sm text-gray-600 mt-1">{escape(step.get('message', '')[:200])}</p>
            </div>
            """

        # ── 可观测性面板 ──────────────────────────────────────────
        hit_rate_summary = report_data.get("hit_rate_summary", {})
        failure_analysis = report_data.get("failure_analysis", {})
        replay_html = self._generate_replay_html(report_data)
        hit_rate_html = self._generate_hit_rate_html(hit_rate_summary)
        failure_html = self._generate_failure_html(failure_analysis)
        llm_summary_html = self._generate_llm_summary_html(report_data)
        dom_summary_html = self._generate_dom_summary_html(report_data)

        success_rate = (
            f"{(report_data.get('passed', 0) / report_data.get('total_steps', 1) * 100):.0f}%"
            if report_data.get("total_steps", 0) > 0 else "0%"
        )
        summary_class = "bg-green-100 text-green-700" if report_data.get("failed", 1) == 0 else "bg-red-100 text-red-700"
        summary_icon = "fa-check-circle" if report_data.get("failed", 1) == 0 else "fa-times-circle"

        from src.utils.watermark import watermark_html_extras, watermark_html_footer

        wm_banner_overlay = watermark_html_extras(self.watermark)
        wm_footer = watermark_html_footer(self.watermark)

        html_content = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>{report_data.get("case_id","测试报告")}</title>
  <script src="https://cdn.tailwindcss.com"></script>
  <link href="https://cdn.jsdelivr.net/npm/font-awesome@4.7.0/css/font-awesome.min.css" rel="stylesheet">
  <style>
    .tab-btn {{ cursor:pointer; padding:0.5rem 1.25rem; border-radius:0.5rem 0.5rem 0 0; font-weight:600; font-size:0.875rem; transition:all .2s; }}
    .tab-btn.active {{ background:#fff; color:#1d4ed8; box-shadow:0 -1px 3px rgba(0,0,0,.08); }}
    .tab-btn:not(.active) {{ background:#f3f4f6; color:#6b7280; }}
    .tab-panel {{ display:none; }}
    .tab-panel.active {{ display:block; }}
  </style>
</head>
<body class="bg-gray-100 min-h-screen">
  {wm_banner_overlay}
  <div class="max-w-5xl mx-auto py-8 px-4">
    <header class="bg-white rounded-xl shadow-lg p-6 mb-6">
      <h1 class="text-2xl font-bold text-gray-800 mb-2">测试报告</h1>
      <p class="text-gray-600">用例ID: {report_data.get("case_id","")}</p>
      <span class="inline-block mt-2 px-3 py-1 rounded-full text-sm font-semibold {summary_class}">
        <i class="fa {summary_icon} mr-1"></i>{("通过" if report_data.get("failed",1)==0 else "失败")}
      </span>
      <div class="grid grid-cols-2 md:grid-cols-4 gap-4 mt-4">
        <div class="bg-gray-50 rounded-lg p-4 text-center"><p class="text-gray-500 text-sm">总步骤数</p><p class="text-2xl font-bold">{report_data.get("total_steps",0)}</p></div>
        <div class="bg-green-50 rounded-lg p-4 text-center"><p class="text-gray-500 text-sm">通过</p><p class="text-2xl font-bold text-green-600">{report_data.get("passed",0)}</p></div>
        <div class="bg-red-50 rounded-lg p-4 text-center"><p class="text-gray-500 text-sm">失败</p><p class="text-2xl font-bold text-red-600">{report_data.get("failed",0)}</p></div>
        <div class="bg-blue-50 rounded-lg p-4 text-center"><p class="text-gray-500 text-sm">成功率</p><p class="text-2xl font-bold text-blue-600">{success_rate}</p></div>
      </div>
      <div class="mt-4 text-sm text-gray-600">
        <p>执行时长: {report_data.get("execution_time","")}</p>
        <p>生成时间: {report_data.get("generated_time","")}</p>
      </div>
    </header>

    <div class="flex gap-1 mb-0">
      <button class="tab-btn active" onclick="switchTab('steps')">步骤详情</button>
      <button class="tab-btn" onclick="switchTab('observability')">可观测性</button>
    </div>

    <div class="bg-white rounded-b-xl rounded-tr-xl shadow-lg p-6">
      <div id="tab-steps" class="tab-panel active">
        <section class="space-y-4">{steps_html}</section>
      </div>
      <div id="tab-observability" class="tab-panel">
        <div class="space-y-6">
          {replay_html}
          {hit_rate_html}
          {failure_html}
          {llm_summary_html}
          {dom_summary_html}
        </div>
      </div>
    </div>
    {wm_footer}
  </div>
  <script>
    function switchTab(name) {{
      document.querySelectorAll('.tab-panel').forEach(p=>p.classList.remove('active'));
      document.querySelectorAll('.tab-btn').forEach(b=>b.classList.remove('active'));
      document.getElementById('tab-'+name).classList.add('active');
      event.target.classList.add('active');
    }}
    /* ── 执行回放 JS ── */
    var replayData = [];
    var replayIdx = 0;
    function replayShow(i) {{
      replayIdx = i;
      var item = replayData[i];
      if (!item) return;
      var img = document.getElementById('replay-screenshot');
      if (img && item.screenshot) {{
        img.src = item.screenshot;
        img.style.display = 'block';
      }} else if (img) {{
        img.style.display = 'none';
      }}
      var badge = document.getElementById('replay-badge');
      if (badge) {{
        badge.textContent = item.success ? '通过' : '失败';
        badge.className = 'px-3 py-1 rounded-full text-xs font-medium ' + (item.success ? 'bg-green-100 text-green-700' : 'bg-red-100 text-red-700');
      }}
      var info = document.getElementById('replay-info');
      if (info) {{
        info.textContent = '步骤 ' + item.step_idx + ' · ' + (item.action_type || '') + ' · ' + (item.intent || '').substring(0, 60);
      }}
      var msg = document.getElementById('replay-message');
      if (msg) {{ msg.textContent = item.message || ''; }}
      var counter = document.getElementById('replay-counter');
      if (counter) {{ counter.textContent = (i+1) + ' / ' + replayData.length; }}
    }}
    function replayPrev() {{ if (replayIdx > 0) replayShow(replayIdx - 1); }}
    function replayNext() {{ if (replayIdx < replayData.length - 1) replayShow(replayIdx + 1); }}
    /* ── LLM 追踪展开/折叠 JS ── */
    function toggleSection(id) {{
      var el = document.getElementById(id);
      if (!el) return;
      var arrow = document.getElementById(id + '-arrow');
      if (el.style.display === 'none' || el.style.display === '') {{
        el.style.display = 'block';
        if (arrow) arrow.style.transform = 'rotate(90deg)';
      }} else {{
        el.style.display = 'none';
        if (arrow) arrow.style.transform = 'rotate(0deg)';
      }}
    }}
    /* ── 一键修复 JS ── */
    var repairActions = [];
    function addRepairAction(btn) {{
      var dataJson = btn.getAttribute('data-failure');
      var actionType = btn.getAttribute('data-action');
      try {{
        var data = JSON.parse(dataJson);
        data.action_type = actionType;
        repairActions.push(data);
        btn.textContent = '已添加';
        btn.disabled = true;
        btn.className = 'px-2 py-1 rounded text-xs font-medium bg-green-100 text-green-700 cursor-default';
      }} catch(e) {{
        console.error('addRepairAction 解析失败', e);
      }}
    }}
    function downloadRepairActions() {{
      if (!repairActions.length) {{ alert('暂无修复动作'); return; }}
      var blob = new Blob([JSON.stringify(repairActions, null, 2)], {{type: 'application/json'}});
      var url = URL.createObjectURL(blob);
      var a = document.createElement('a');
      a.href = url;
      a.download = 'repair_actions.json';
      a.click();
      URL.revokeObjectURL(url);
    }}
  </script>
</body>
</html>
"""
        return html_content

    @staticmethod
    def _generate_hit_rate_html(hit_rate_summary: Dict[str, Any]) -> str:
        """生成命中率面板 HTML。"""
        if not hit_rate_summary:
            return '<div class="text-gray-400 text-center py-4">无命中率数据</div>'
        overall = hit_rate_summary.get("overall", {})
        modules = {k: v for k, v in hit_rate_summary.items() if k != "overall" and isinstance(v, dict)}
        cards = ""
        for name, stats in modules.items():
            hit_rate = stats.get("hit_rate", stats.get("exact_hit_rate", 0))
            lookups = stats.get("lookups", 0)
            hits = stats.get("hits", stats.get("total_hits", stats.get("exact_hits", 0)))
            color = "text-green-600" if hit_rate >= 50 else "text-yellow-600" if hit_rate >= 10 else "text-red-600"
            label = {"selector_cache": "元素缓存", "selector_memory": "记忆库",
                     "intent_rule_engine": "规则引擎", "page_structure_learner": "结构学习"}.get(name, name)
            cards += f'<div class="bg-gray-50 rounded-lg p-4"><p class="text-sm text-gray-500 mb-1">{escape(label)}</p><p class="text-3xl font-bold {color}">{hit_rate}%</p><p class="text-xs text-gray-400 mt-1">查询 {lookups} · 命中 {hits}</p></div>'
        non_llm_rate = overall.get("non_llm_rate", 0)
        non_llm_steps = overall.get("non_llm_steps", 0)
        total_steps = overall.get("total_steps", 0)
        return f'<div><h3 class="text-lg font-semibold text-gray-800 mb-3"><i class="fa fa-bullseye mr-2 text-blue-500"></i>命中率总览</h3><div class="grid grid-cols-2 md:grid-cols-4 gap-4 mb-4">{cards}<div class="bg-blue-50 rounded-lg p-4"><p class="text-sm text-gray-500 mb-1">非 LLM 解析</p><p class="text-3xl font-bold text-blue-600">{non_llm_rate}%</p><p class="text-xs text-gray-400 mt-1">{non_llm_steps} / {total_steps} 步</p></div></div></div>'

    @staticmethod
    def _generate_replay_html(report_data: Dict[str, Any]) -> str:
        """生成执行回放面板 HTML（截图轮播 + trace.zip 下载）。"""
        timeline = report_data.get("screenshot_timeline", [])
        trace_path = report_data.get("trace_zip_path", "")
        if not timeline and not trace_path:
            return '<div class="text-gray-400 text-center py-4">无回放数据</div>'
        # 嵌入截图时间线 JSON 供 JS 加载
        timeline_json = json.dumps(timeline, ensure_ascii=False)
        sections = ""
        sections += '<div><h3 class="text-lg font-semibold text-gray-800 mb-3"><i class="fa fa-play-circle mr-2 text-blue-500"></i>执行回放</h3>'
        if timeline:
            sections += """
            <div class="bg-gray-50 rounded-lg p-4 mb-3">
              <div class="flex items-center justify-between mb-2">
                <span id="replay-badge" class="px-3 py-1 rounded-full text-xs font-medium bg-gray-100 text-gray-500">-</span>
                <span id="replay-counter" class="text-sm text-gray-500">0 / 0</span>
              </div>
              <img id="replay-screenshot" class="w-full rounded border mb-2" style="max-height:400px;object-fit:contain;display:none;" alt="步骤截图" />
              <p id="replay-info" class="text-sm text-gray-700 font-medium mb-1"></p>
              <p id="replay-message" class="text-xs text-gray-500 mb-2"></p>
              <div class="flex gap-2">
                <button onclick="replayPrev()" class="px-4 py-2 bg-white border rounded-lg text-sm font-medium hover:bg-gray-50">上一步</button>
                <button onclick="replayNext()" class="px-4 py-2 bg-white border rounded-lg text-sm font-medium hover:bg-gray-50">下一步</button>
              </div>
            </div>
            """
        if trace_path:
            sections += f"""
            <div class="bg-blue-50 rounded-lg p-3 text-sm">
              <p class="font-medium text-blue-700 mb-1"><i class="fa fa-download mr-1"></i>Playwright Trace 文件</p>
              <p class="text-blue-600 text-xs mb-1">路径: <code>{escape(trace_path)}</code></p>
              <p class="text-gray-600 text-xs">查看方式: <code>npx playwright show-trace trace.zip</code></p>
            </div>
            """
        sections += '</div>'
        # 注入 replayData
        init_script = f'<script>replayData = {timeline_json}; replayIdx = 0; if(replayData.length) replayShow(0);</script>'
        return sections + init_script

    @staticmethod
    def _generate_failure_html(failure_analysis: Dict[str, Any]) -> str:
        """生成失败归因面板 HTML（带一键修复按钮）。"""
        if not failure_analysis or not failure_analysis.get("failures"):
            return '<div class="bg-green-50 rounded-lg p-4 text-green-700 text-center"><i class="fa fa-check-circle mr-1"></i>无失败步骤</div>'
        # 分类→操作按钮映射
        action_map = {
            "selector_stale": ("清除缓存", "clear_cache"),
            "llm_misjudgment": ("更新记忆", "update_memory"),
            "element_not_appearing": ("增加等待", "add_wait"),
            "page_navigation": ("添加规则", "add_rule"),
            "dispatch_error": ("增加超时", "add_timeout"),
            "value_validation": ("修正值", "fix_value"),
            "assertion_failure": ("修正断言", "fix_assertion"),
            "unknown": ("人工复核", "manual_review"),
        }
        rows = ""
        for f in failure_analysis["failures"]:
            cls = f.get("classification", "unknown")
            cls_color = {"selector_stale": "text-orange-600", "llm_misjudgment": "text-purple-600",
                         "element_not_appearing": "text-red-600", "page_navigation": "text-blue-600",
                         "value_validation": "text-yellow-600", "dispatch_error": "text-gray-600",
                         "assertion_failure": "text-pink-600", "unknown": "text-gray-500"}.get(cls, "text-gray-600")
            btn_label, action_type = action_map.get(cls, ("人工复核", "manual_review"))
            failure_json = json.dumps(f, ensure_ascii=False).replace('"', '&quot;')
            rows += (
                f'<tr class="border-b">'
                f'<td class="py-2 px-3 text-sm">{escape(str(f.get("step",""))[:60])}</td>'
                f'<td class="py-2 px-3 text-sm">{escape(str(f.get("intent",""))[:60])}</td>'
                f'<td class="py-2 px-3 text-sm font-semibold {cls_color}">{escape(cls)}</td>'
                f'<td class="py-2 px-3 text-xs text-gray-500">{escape(f.get("suggestion","")[:120])}</td>'
                f'<td class="py-2 px-3"><button class="px-2 py-1 rounded text-xs font-medium bg-indigo-100 text-indigo-700 hover:bg-indigo-200 cursor-pointer" data-failure="{failure_json}" data-action="{action_type}" onclick="addRepairAction(this)">{btn_label}</button></td>'
                f'</tr>'
            )
        export_btn = (
            '<div class="mt-3 text-right">'
            '<button onclick="downloadRepairActions()" class="px-4 py-2 bg-indigo-600 text-white rounded-lg text-sm font-medium hover:bg-indigo-700">导出修复清单</button>'
            '</div>'
        )
        return (
            f'<div><h3 class="text-lg font-semibold text-gray-800 mb-3"><i class="fa fa-exclamation-triangle mr-2 text-red-500"></i>'
            f'失败归因（{failure_analysis.get("total_failures",0)} 处）</h3>'
            f'<div class="overflow-x-auto"><table class="w-full text-left">'
            f'<thead class="bg-gray-100"><tr>'
            f'<th class="py-2 px-3 text-xs text-gray-500">步骤</th>'
            f'<th class="py-2 px-3 text-xs text-gray-500">意图</th>'
            f'<th class="py-2 px-3 text-xs text-gray-500">分类</th>'
            f'<th class="py-2 px-3 text-xs text-gray-500">建议</th>'
            f'<th class="py-2 px-3 text-xs text-gray-500">操作</th>'
            f'</tr></thead><tbody>{rows}</tbody></table></div>'
            f'{export_btn}</div>'
        )

    @staticmethod
    def _generate_llm_summary_html(report_data: Dict[str, Any]) -> str:
        """生成 LLM 决策追踪面板 HTML（可展开查看每步 prompt/response）。"""
        details = report_data.get("llm_call_details", [])
        summary = report_data.get("llm_call_summary", {})
        if not summary and not details:
            return ""
        total = summary.get("total_calls", 0) if summary else sum(len(s.get("llm_calls", [])) for s in details)
        header = f'<div><h3 class="text-lg font-semibold text-gray-800 mb-3"><i class="fa fa-cloud mr-2 text-indigo-500"></i>LLM 决策追踪（共 {total} 次调用）</h3>'
        if not details:
            # 降级为旧模式（仅标签）
            per_step = summary.get("calls_per_step", {}) if summary else {}
            tags = ""
            for step_idx, count in sorted(per_step.items()):
                tags += f'<span class="inline-block bg-gray-100 rounded px-2 py-1 text-xs mr-1 mb-1">步骤 {step_idx}: {count} 次</span>'
            return header + f'<div class="flex flex-wrap">{tags}</div></div>'
        # 可展开的每步详情
        sections = ""
        for step_trace in details:
            step_idx = step_trace.get("step_idx", 0)
            llm_calls = step_trace.get("llm_calls", [])
            action = step_trace.get("action", {})
            action_type = action.get("type", "")
            intent = str(action.get("intent", ""))[:80]
            success = step_trace.get("success", False)
            status_badge = (
                '<span class="px-2 py-0.5 rounded text-xs font-medium bg-green-100 text-green-700">通过</span>'
                if success else
                '<span class="px-2 py-0.5 rounded text-xs font-medium bg-red-100 text-red-700">失败</span>'
            )
            section_id = f'llm-section-{step_idx}'
            sections += f"""
            <div class="border rounded-lg mb-2">
              <div class="px-4 py-3 bg-gray-50 cursor-pointer flex items-center justify-between" onclick="toggleSection('{section_id}')">
                <div class="flex items-center gap-2">
                  <i id="{section_id}-arrow" class="fa fa-caret-right transition-transform text-gray-400" style="font-size:14px;"></i>
                  <span class="font-medium text-sm text-gray-800">步骤 {step_idx + 1}</span>
                  <span class="text-xs text-gray-500">{escape(action_type)}</span>
                  <span class="text-xs text-gray-500">{escape(intent)}</span>
                  {status_badge}
                  <span class="text-xs text-gray-400">{len(llm_calls)} 次调用</span>
                </div>
              </div>
              <div id="{section_id}" class="px-4 py-3 border-t" style="display:none;">
            """
            if not llm_calls:
                sections += '<p class="text-xs text-gray-400">无 LLM 调用</p>'
            for call_idx, call in enumerate(llm_calls):
                model = call.get("model", "")
                latency = call.get("latency_ms", 0)
                prompt_preview = call.get("prompt_preview", "")[:200]
                response_preview = call.get("response_preview", "")[:200]
                prompt_file = call.get("prompt_file", "")
                system_prompt_file = call.get("system_prompt_file", "")
                response_file = call.get("response_file", "")
                sections += f"""
                <div class="mb-3 bg-white rounded border p-3">
                  <div class="flex items-center justify-between mb-1">
                    <span class="text-xs font-medium text-gray-600">调用 #{call_idx + 1}</span>
                    <span class="text-xs text-gray-400">{escape(model)} · {latency:.0f}ms</span>
                  </div>
                  <div class="mb-1">
                    <p class="text-xs text-gray-500 font-medium">Prompt 预览:</p>
                    <p class="text-xs text-gray-700 bg-gray-50 rounded p-2 whitespace-pre-wrap">{escape(prompt_preview)}</p>
                    {f'<a class="text-xs text-indigo-600 hover:underline" href="{escape(prompt_file)}" target="_blank">查看完整 Prompt</a>' if prompt_file else ''}
                  </div>
                  <div class="mb-1">
                    <p class="text-xs text-gray-500 font-medium">Response 预览:</p>
                    <p class="text-xs text-gray-700 bg-gray-50 rounded p-2 whitespace-pre-wrap">{escape(response_preview)}</p>
                    {f'<a class="text-xs text-indigo-600 hover:underline" href="{escape(response_file)}" target="_blank">查看完整 Response</a>' if response_file else ''}
                  </div>
                  {f'<a class="text-xs text-gray-600 hover:underline" href="{escape(system_prompt_file)}" target="_blank">查看 System Prompt</a>' if system_prompt_file else ''}
                </div>
                """
            sections += '</div></div>'
        return header + f'<div class="space-y-1">{sections}</div></div>'

    @staticmethod
    def _generate_dom_summary_html(report_data: Dict[str, Any]) -> str:
        """生成 DOM 快照摘要面板 HTML。"""
        summary = report_data.get("dom_snapshot_summary", {})
        if not summary:
            return ""
        tags = ""
        for step_idx, info in sorted(summary.items()):
            node_count = info.get("node_count", 0) if isinstance(info, dict) else 0
            url = info.get("page_url", "")[:60] if isinstance(info, dict) else ""
            tags += f'<span class="inline-block bg-gray-100 rounded px-2 py-1 text-xs mr-1 mb-1">步骤 {step_idx}: {node_count} 节点 · {escape(url)}</span>'
        return f'<div><h3 class="text-lg font-semibold text-gray-800 mb-3"><i class="fa fa-sitemap mr-2 text-green-500"></i>DOM 快照</h3><div class="flex flex-wrap">{tags}</div></div>'
