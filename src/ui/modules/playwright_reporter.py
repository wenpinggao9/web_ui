"""Playwright HTML 报告生成器：生成 Playwright 原生 HTML 报告"""

from __future__ import annotations

import json
import logging
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)


class PlaywrightReporter:
    """生成 Playwright 原生 HTML 报告"""

    def __init__(self, case_dir: Path, batch_timestamp: Optional[str] = None, task_id: Optional[str] = None, case_id: Optional[str] = None, save_debug_files: bool = True):
        """
        初始化 Playwright Reporter

        Args:
            case_dir: 用例目录
            batch_timestamp: 批次时间戳
            task_id: 任务ID（用于报告路径语义化）
            case_id: 用例ID（用于报告路径语义化）
            save_debug_files: 是否保存调试文件到本地
        """
        self.case_dir = case_dir
        self.batch_timestamp = batch_timestamp
        self.task_id = task_id or "unknown_task"
        self.case_id = case_id or "unknown_case"
        self.save_debug_files = save_debug_files

        report_subdir = f"{self.task_id}_{self.case_id}"
        self.report_dir = case_dir / "report" / report_subdir / "playwright"

    def generate_html_report(
        self,
        case_id: str,
        execution_results: List[Dict[str, Any]],
        execution_time: float,
    ) -> Path:
        """
        生成 Playwright 格式的 HTML 报告

        Args:
            case_id: 用例ID
            execution_results: 执行结果列表
            execution_time: 执行时间（秒）

        Returns:
            报告目录路径
        """
        try:
            self.report_dir.mkdir(parents=True, exist_ok=True)

            report_data = self._build_playwright_report_data(
                case_id, execution_results, execution_time
            )

            data_file = self.report_dir / "data.json"
            with data_file.open("w", encoding="utf-8") as f:
                json.dump(report_data, f, ensure_ascii=False, indent=2)

            self._generate_html_index(report_data)

            self._copy_playwright_assets()

            logger.info("Playwright HTML 报告已生成: %s", self.report_dir)
            return self.report_dir

        except Exception as e:
            logger.error("生成 Playwright HTML 报告失败: %s", e, exc_info=True)
            return self._generate_simple_html_report(case_id, execution_results, execution_time)

    def _build_playwright_report_data(
        self,
        case_id: str,
        execution_results: List[Dict[str, Any]],
        execution_time: float,
    ) -> Dict[str, Any]:
        """构建 Playwright 报告数据格式"""
        from datetime import datetime

        passed = sum(1 for r in execution_results if r.get("success"))
        failed = len(execution_results) - passed

        suites = []
        for idx, result in enumerate(execution_results, start=1):
            test_result = {
                "testId": f"{case_id}_step_{idx}",
                "title": result.get("step", f"步骤 {idx}"),
                "projectId": "default",
                "projectName": "UI Test",
                "location": {
                    "file": f"{case_id}.spec.ts",
                    "line": idx,
                    "column": 0,
                },
                "status": "passed" if result.get("success") else "failed",
                "duration": 1000,
                "annotations": [],
                "retries": 0,
            }

            if not result.get("success"):
                error = {
                    "message": result.get("message", "执行失败"),
                    "stack": result.get("message", ""),
                }
                test_result["errors"] = [error]

                if result.get("screenshot"):
                    test_result["attachments"] = [
                        {
                            "name": "screenshot",
                            "path": str(Path(result["screenshot"]).relative_to(self.case_dir)),
                            "contentType": "image/png",
                        }
                    ]

            suites.append({
                "title": f"{case_id} - 步骤 {idx}",
                "specs": [test_result],
            })

        report_data = {
            "config": {
                "projects": [
                    {
                        "id": "default",
                        "name": "UI Test",
                        "testDir": str(self.case_dir),
                    }
                ],
            },
            "suites": suites,
            "files": [
                {
                    "file": f"{case_id}.spec.ts",
                    "tests": [
                        {
                            "testId": f"{case_id}_step_{idx}",
                            "title": result.get("step", f"步骤 {idx}"),
                            "projectId": "default",
                            "projectName": "UI Test",
                            "location": {
                                "file": f"{case_id}.spec.ts",
                                "line": idx,
                                "column": 0,
                            },
                            "status": "passed" if result.get("success") else "failed",
                            "duration": 1000,
                            "annotations": [],
                            "retries": 0,
                            "errors": [] if result.get("success") else [
                                {
                                    "message": result.get("message", "执行失败"),
                                    "stack": result.get("message", ""),
                                }
                            ],
                            "attachments": [
                                {
                                    "name": "screenshot",
                                    "path": self._get_relative_screenshot_path(result["screenshot"]),
                                    "contentType": "image/png",
                                }
                            ] if result.get("screenshot") else [],
                        }
                        for idx, result in enumerate(execution_results, start=1)
                    ],
                }
            ],
            "stats": {
                "total": len(execution_results),
                "expected": passed,
                "unexpected": failed,
                "flaky": 0,
                "skipped": 0,
                "ok": failed == 0,
            },
            "startTime": datetime.now().isoformat(),
            "duration": int(execution_time * 1000),
        }

        return report_data

    def _get_relative_screenshot_path(self, screenshot_path_str: str) -> str:
        """获取截图相对于用例目录的路径"""
        try:
            screenshot_path = Path(screenshot_path_str)
            if screenshot_path.is_absolute():
                return str(screenshot_path.relative_to(self.case_dir))
            else:
                return screenshot_path_str
        except (ValueError, TypeError):
            return screenshot_path_str

    def _generate_html_index(self, report_data: Dict[str, Any]) -> None:
        """生成 HTML 报告首页"""
        try:
            data_file = self.report_dir / "data.json"

            result = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "playwright",
                    "show-report",
                    str(self.report_dir),
                    "--host",
                    "127.0.0.1",
                    "--port",
                    "0",
                ],
                capture_output=True,
                text=True,
                timeout=10,
            )

            if result.returncode != 0:
                self._generate_simple_html_index(report_data)
        except Exception as e:
            logger.warning("无法使用 playwright show-report 生成报告，使用简化版: %s", e)
            self._generate_simple_html_index(report_data)

    def _generate_simple_html_index(self, report_data: Dict[str, Any]) -> Path:
        """生成简化版 HTML 报告首页"""
        stats = report_data.get("stats", {})
        total = stats.get("total", 0)
        passed = stats.get("expected", 0)
        failed = stats.get("unexpected", 0)

        html_content = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Playwright Test Report</title>
    <style>
        body {{
            font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Oxygen, Ubuntu, Cantarell, sans-serif;
            margin: 0;
            padding: 20px;
            background: #f5f5f5;
        }}
        .header {{
            background: white;
            padding: 20px;
            border-radius: 8px;
            margin-bottom: 20px;
            box-shadow: 0 2px 4px rgba(0,0,0,0.1);
        }}
        .stats {{
            display: flex;
            gap: 20px;
            margin-top: 20px;
        }}
        .stat {{
            padding: 15px;
            border-radius: 4px;
            flex: 1;
        }}
        .stat.total {{
            background: #e3f2fd;
            color: #1976d2;
        }}
        .stat.passed {{
            background: #e8f5e9;
            color: #388e3c;
        }}
        .stat.failed {{
            background: #ffebee;
            color: #d32f2f;
        }}
        .stat-value {{
            font-size: 32px;
            font-weight: bold;
            margin-bottom: 5px;
        }}
        .stat-label {{
            font-size: 14px;
            opacity: 0.8;
        }}
        .test-list {{
            background: white;
            border-radius: 8px;
            padding: 20px;
            box-shadow: 0 2px 4px rgba(0,0,0,0.1);
        }}
        .test-item {{
            padding: 15px;
            border-bottom: 1px solid #eee;
            display: flex;
            justify-content: space-between;
            align-items: center;
        }}
        .test-item:last-child {{
            border-bottom: none;
        }}
        .test-status {{
            padding: 4px 12px;
            border-radius: 12px;
            font-size: 12px;
            font-weight: 500;
        }}
        .test-status.passed {{
            background: #e8f5e9;
            color: #388e3c;
        }}
        .test-status.failed {{
            background: #ffebee;
            color: #d32f2f;
        }}
        .test-title {{
            font-weight: 500;
            flex: 1;
        }}
        .error-message {{
            margin-top: 10px;
            padding: 10px;
            background: #ffebee;
            border-left: 3px solid #d32f2f;
            border-radius: 4px;
            font-size: 12px;
            color: #d32f2f;
        }}
    </style>
</head>
<body>
    <div class="header">
        <h1>Playwright Test Report</h1>
        <div class="stats">
            <div class="stat total">
                <div class="stat-value">{total}</div>
                <div class="stat-label">Total</div>
            </div>
            <div class="stat passed">
                <div class="stat-value">{passed}</div>
                <div class="stat-label">Passed</div>
            </div>
            <div class="stat failed">
                <div class="stat-value">{failed}</div>
                <div class="stat-label">Failed</div>
            </div>
        </div>
    </div>

    <div class="test-list">
        <h2>Test Results</h2>
        {self._generate_test_items_html(report_data)}
    </div>

    <script>
        console.log('Playwright Test Report loaded');
    </script>
</body>
</html>
"""

        index_file = self.report_dir / "index.html"
        index_file.write_text(html_content, encoding="utf-8")
        return index_file

    def _generate_test_items_html(self, report_data: Dict[str, Any]) -> str:
        """生成测试项 HTML"""
        html = ""
        files = report_data.get("files", [])
        for file_data in files:
            tests = file_data.get("tests", [])
            for test in tests:
                status = test.get("status", "unknown")
                title = test.get("title", "Unknown Test")
                errors = test.get("errors", [])
                attachments = test.get("attachments", [])

                error_html = ""
                if errors:
                    error_html = f'<div class="error-message">{errors[0].get("message", "执行失败")}</div>'

                attachment_html = ""
                if attachments:
                    for att in attachments:
                        if att.get("contentType") == "image/png":
                            screenshot_path_str = att.get("path", "")
                            if screenshot_path_str:
                                if Path(screenshot_path_str).is_absolute():
                                    screenshot_path = Path(screenshot_path_str)
                                else:
                                    screenshot_path = self.case_dir / screenshot_path_str

                                if screenshot_path.exists():
                                    try:
                                        rel_path = screenshot_path.relative_to(self.case_dir)
                                        attachment_html += f'<div style="margin-top: 10px;"><img src="../../../{rel_path.as_posix()}" style="max-width: 100%; border: 1px solid #ddd; border-radius: 4px;" /></div>'
                                    except ValueError:
                                        attachment_html += f'<div style="margin-top: 10px;"><p>截图: {screenshot_path}</p></div>'

                html += f"""
                <div class="test-item">
                    <div style="flex: 1;">
                        <div class="test-title">{title}</div>
                        {error_html}
                        {attachment_html}
                    </div>
                    <span class="test-status {status}">{status.upper()}</span>
                </div>
                """

        return html

    def _copy_playwright_assets(self) -> None:
        """复制 Playwright 报告的静态资源（如果可用）"""
        pass

    def _generate_simple_html_report(
        self,
        case_id: str,
        execution_results: List[Dict[str, Any]],
        execution_time: float,
    ) -> Path:
        """生成简化版 HTML 报告（备用方案）"""
        report_data = self._build_playwright_report_data(case_id, execution_results, execution_time)
        return self._generate_simple_html_index(report_data)


__all__ = ["PlaywrightReporter"]
