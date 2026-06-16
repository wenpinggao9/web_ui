"""UI 自动化测试路由"""

from __future__ import annotations

import json
import logging
import os
import shutil
import tempfile
import time
import zipfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Union

from fastapi import APIRouter, BackgroundTasks, Body, File, Form, HTTPException, Path as PathParam, Query, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field
from pydantic.json_schema import SkipJsonSchema

logger = logging.getLogger(__name__)

router = APIRouter()


# ============================================================================
# Pydantic Models
# ============================================================================

class LLMConfig(BaseModel):
    """LLM 配置"""
    api_key: Optional[str] = Field(None, description="API Key（覆盖配置中的值）")
    base_url: Optional[str] = Field(None, description="LLM API 地址（覆盖配置中的值）")
    model: Optional[str] = Field(None, description="模型名称（覆盖配置中的值）")
    temperature: Optional[float] = Field(None, description="温度参数（0.0-1.0，覆盖配置中的值）")
    max_tokens: Optional[int] = Field(None, description="最大输出 token 数（覆盖配置中的值）")
    timeout: Optional[float] = Field(None, description="请求超时时间（秒，覆盖配置中的值）")
    max_retries: Optional[int] = Field(None, description="最大重试次数（覆盖配置中的值）")
    retry_delay: Optional[float] = Field(None, description="重试延迟（秒，覆盖配置中的值）")


class BrowserConfig(BaseModel):
    """浏览器配置"""
    headless: Optional[bool] = Field(None, description="是否无头模式（覆盖配置中的值）")
    browser_type: Optional[str] = Field(None, description="浏览器类型：chromium/firefox/webkit（覆盖配置中的值）")
    launch_args: Optional[List[str]] = Field(None, description="浏览器启动参数列表（覆盖配置中的值）")


class UIAutomationConfig(BaseModel):
    """UI 自动化配置"""
    base_url: Optional[str] = Field(None, description="平台基础 URL（登录页面，覆盖配置中的值）")
    login_username: Optional[str] = Field(None, description="登录用户名（覆盖配置中的值）")
    login_password: Optional[str] = Field(None, description="登录密码（覆盖配置中的值）")


class UITestConfig(BaseModel):
    """UI 测试完整配置"""
    llm: Optional[LLMConfig] = Field(None, description="LLM 配置（覆盖 settings.yaml 中的 ui_test.llm）")
    browser: Optional[BrowserConfig] = Field(None, description="浏览器配置（覆盖 settings.yaml 中的 ui_test.browser）")
    ui_automation: Optional[UIAutomationConfig] = Field(None, description="UI 自动化配置（覆盖 settings.yaml 中的 ui_automation）")


class TaskSubmitResponse(BaseModel):
    """任务提交响应"""
    task_id: str = Field(..., description="任务ID")
    status: str = Field(..., description="任务状态：submitted")
    message: str = Field(..., description="提示信息")
    test_file: str = Field(..., description="上传的测试文件名")


class TaskProgress(BaseModel):
    """任务进度"""
    total_cases: int = Field(0, description="总用例数")
    completed_cases: int = Field(0, description="已完成用例数")
    current_case: Optional[str] = Field(None, description="当前执行的用例")


class TaskStatusResponse(BaseModel):
    """任务状态响应"""
    task_id: str = Field(..., description="任务ID")
    status: str = Field(..., description="任务状态：submitted/running/completed/failed")
    progress: TaskProgress = Field(..., description="任务进度")
    created_at: str = Field(..., description="创建时间（ISO格式）")
    started_at: Optional[str] = Field(None, description="开始时间（ISO格式）")
    completed_at: Optional[str] = Field(None, description="完成时间（ISO格式）")
    temp_files_cleaned: Optional[bool] = Field(None, description="临时文件是否已清理（任务结束后为 true）")


# ============================================================================
# Helper
# ============================================================================

def _get_project_root() -> Path:
    return Path(__file__).resolve().parent.parent.parent.parent


def _get_tests_dir() -> str:
    return str(_get_project_root() / "tests")


# ============================================================================
# Routes
# ============================================================================

@router.post(
    "/api/v1/ui-test/run",
    response_model=TaskSubmitResponse,
    summary="提交UI测试任务",
    description="""
    上传测试用例文件（.md），创建异步测试任务。

    **使用说明**：
    1. 选择测试用例文件（.md 格式）
    2. 可选传入配置覆盖（JSON 字符串格式），支持覆盖：
       - `llm`: LLM 配置（api_key, base_url, model, temperature, max_tokens, timeout, max_retries, retry_delay）
       - `browser`: 浏览器配置（headless, browser_type, launch_args）
       - `ui_automation`: UI 自动化配置（base_url, login_username, login_password）
    3. 可选指定执行模式：
       - `server`（默认）：服务器端执行，使用无头浏览器
       - `local_worker`：本地 Runtime Worker 执行，使用有头浏览器
    4. 可选上传资源文件（用于 Markdown 中 source="upload" 的资源）
    5. 可选提供本地文件配置（用于 Markdown 中 source="local" 的资源，仅 local_worker 模式）
    """,
    tags=["UI自动化测试"]
)
async def run_ui_test_api(
        file: UploadFile = File(..., description="测试用例文件（.md）"),
        config: Optional[str] = Form(None, description="配置覆盖（JSON 字符串格式，可选）"),
        execution_mode: Optional[str] = Form("server", description="执行模式：'server' 或 'local_worker'"),
        upload_files: Optional[List[Union[UploadFile, SkipJsonSchema[str]]]] = File(
            None,
            description="上传的资源文件列表",
        ),
        local_file_config: Optional[str] = Form(None, description="本地文件配置（JSON 字符串格式）"),
):
    allowed_extensions = ['.md']
    file_ext = os.path.splitext(file.filename)[1].lower()
    if file_ext not in allowed_extensions:
        raise HTTPException(
            status_code=400,
            detail=f"只支持 .md 文件，当前文件: {file_ext}"
        )

    try:
        tests_dir = _get_tests_dir()
        timestamp = int(time.time())
        temp_filename = f"ui_test_{timestamp}_{file.filename}"
        temp_file_path = os.path.join(tests_dir, temp_filename)

        os.makedirs(tests_dir, exist_ok=True)

        with open(temp_file_path, "wb") as f:
            shutil.copyfileobj(file.file, f)

        # 处理上传的资源文件
        upload_files_map: Dict[str, Path] = {}
        if upload_files:
            upload_files_dir = os.path.join(tests_dir, f"upload_files_{timestamp}")
            os.makedirs(upload_files_dir, exist_ok=True)

            for upload_file in upload_files:
                if isinstance(upload_file, str):
                    continue
                if not upload_file.filename:
                    continue
                upload_file_path = os.path.join(upload_files_dir, upload_file.filename)
                with open(upload_file_path, "wb") as f:
                    shutil.copyfileobj(upload_file.file, f)
                upload_files_map[upload_file.filename] = Path(upload_file_path)
                logger.info(f"已保存上传文件: {upload_file.filename} -> {upload_file_path}")

        # 解析本地文件配置
        local_file_config_map: Dict[str, str] = {}
        if local_file_config:
            try:
                local_file_config_map = json.loads(local_file_config)
                if not isinstance(local_file_config_map, dict):
                    raise ValueError(f"本地文件配置必须是字典格式，当前类型: {type(local_file_config_map).__name__}")
            except json.JSONDecodeError as e:
                raise HTTPException(status_code=400, detail=f"本地文件配置 JSON 格式错误: {str(e)}")

        # 解析配置覆盖
        config_override = {}
        if config:
            config = config.strip()
            if not config:
                raise HTTPException(status_code=400, detail="配置参数不能为空字符串。")
            try:
                config_override = json.loads(config)
                if not isinstance(config_override, dict):
                    raise HTTPException(status_code=400, detail=f"配置必须是 JSON 对象格式")
            except json.JSONDecodeError as e:
                raise HTTPException(status_code=400, detail=f"配置 JSON 格式错误: {str(e)}")

        # 验证 execution_mode
        if execution_mode and execution_mode not in ["server", "local_worker"]:
            raise HTTPException(status_code=400, detail=f"execution_mode 必须是 'server' 或 'local_worker'")

        # 创建并启动任务
        from src.ui.modules.task_manager import get_task_manager
        task_manager = get_task_manager()
        task_id = task_manager.create_task(
            temp_file_path,
            config_override,
            execution_mode=execution_mode or "server",
            upload_files=upload_files_map,
            local_file_config=local_file_config_map,
        )
        task_manager.start_task(task_id)

        return JSONResponse({
            "task_id": task_id,
            "status": "submitted",
            "message": "测试任务已提交",
            "test_file": file.filename,
        })

    except HTTPException:
        raise
    except Exception as e:
        if 'temp_file_path' in locals() and os.path.exists(temp_file_path):
            try:
                os.unlink(temp_file_path)
            except Exception:
                pass
        raise HTTPException(status_code=500, detail=f"创建任务失败: {str(e)}")


@router.get(
    "/api/v1/ui-test/status/{task_id}",
    response_model=TaskStatusResponse,
    summary="查询任务状态",
    tags=["UI自动化测试"]
)
async def get_ui_test_status(
        task_id: str = PathParam(..., description="任务ID")
):
    from src.ui.modules.task_manager import get_task_manager
    task_manager = get_task_manager()
    task = task_manager.get_task_status(task_id)

    if task is None:
        raise HTTPException(status_code=404, detail=f"任务不存在: {task_id}")

    return JSONResponse({
        "task_id": task_id,
        "status": task["status"],
        "progress": task["progress"],
        "created_at": task["created_at"],
        "started_at": task.get("started_at"),
        "completed_at": task.get("completed_at"),
        "temp_files_cleaned": task.get("temp_files_cleaned"),
    })


@router.post(
    "/api/v1/ui-test/task/{task_id}/complete",
    summary="任务完成回调（Agent 主动上报）",
    tags=["UI自动化测试"]
)
async def ui_test_task_complete(
        task_id: str = PathParam(..., description="任务ID"),
        payload: Dict[str, Any] = Body(..., description="body: result (必填), agent_name (可选)"),
):
    from src.ui.modules.task_manager import get_task_manager
    task_manager = get_task_manager()
    result = payload.get("result")
    agent_name = payload.get("agent_name")
    if result is None:
        raise HTTPException(status_code=400, detail="body 必须包含 result 字段")
    updated = task_manager.report_complete(task_id, result, agent_name=agent_name)
    return JSONResponse({
        "status": "ok",
        "message": "任务状态已更新" if updated else "任务不存在或已处理（幂等）",
    })


@router.get(
    "/api/v1/ui-test/result/{task_id}",
    summary="获取测试结果",
    tags=["UI自动化测试"]
)
async def get_ui_test_result(
        task_id: str = PathParam(..., description="任务ID"),
        batch_timestamp: Optional[str] = Query(None, description="批次时间戳（可选）")
):
    from src.ui.modules.task_manager import get_task_manager, TaskStatus
    task_manager = get_task_manager()
    result = task_manager.get_task_result(task_id)

    if result is None:
        task = task_manager.get_task_status(task_id)
        if task is None:
            raise HTTPException(status_code=404, detail=f"任务不存在: {task_id}")
        else:
            raise HTTPException(status_code=400, detail=f"任务尚未完成，当前状态: {task['status']}")

    response_data = {
        "task_id": task_id,
        "status": result["status"],
        "created_at": result["created_at"],
        "started_at": result["started_at"],
        "completed_at": result["completed_at"],
        "temp_files_cleaned": result.get("temp_files_cleaned"),
    }

    if result["status"] == TaskStatus.COMPLETED:
        response_data["result"] = result["result"]
        if result["result"] and "batch_timestamp" in result["result"]:
            response_data["batch_timestamp"] = result["result"]["batch_timestamp"]
        response_data["report_url"] = f"/api/v1/ui-test/report/{task_id}"
    elif result["status"] == TaskStatus.FAILED:
        response_data["error"] = result.get("error", "未知错误")

    return JSONResponse(response_data)


@router.get(
    "/api/v1/ui-test/report/{task_id}",
    summary="下载测试报告",
    tags=["UI自动化测试"],
    response_class=FileResponse
)
async def download_ui_test_report(
        task_id: str = PathParam(..., description="任务ID"),
        batch_timestamp: Optional[str] = Query(None, description="批次时间戳（可选）"),
        background_tasks: BackgroundTasks = BackgroundTasks()
):
    from src.ui.modules.task_manager import get_task_manager, TaskStatus
    task_manager = get_task_manager()
    result = task_manager.get_task_result(task_id)

    if result is None:
        task = task_manager.get_task_status(task_id)
        if task is None:
            raise HTTPException(status_code=404, detail=f"任务不存在: {task_id}")
        else:
            raise HTTPException(status_code=400, detail=f"任务尚未完成，当前状态: {task['status']}")
    else:
        if result["status"] != TaskStatus.COMPLETED:
            raise HTTPException(status_code=400, detail=f"任务未成功完成，状态: {result['status']}")
        batch_timestamp = result["result"].get("batch_timestamp") or batch_timestamp

    if not batch_timestamp:
        raise HTTPException(status_code=404, detail="批次时间戳不存在")

    try:
        project_root = _get_project_root()
        batch_dir = os.path.join(str(project_root), "output", "ui_test", batch_timestamp)

        if not os.path.isdir(batch_dir):
            raise HTTPException(status_code=404, detail="测试报告文件不存在")

        zip_filename = f"ui_test_report_{task_id}.zip"
        zip_path = os.path.join(str(project_root), "output", zip_filename)
        os.makedirs(os.path.dirname(zip_path), exist_ok=True)

        with zipfile.ZipFile(zip_path, 'w', zipfile.ZIP_DEFLATED) as zipf:
            for root, dirs, files in os.walk(batch_dir):
                for file in files:
                    file_full_path = os.path.join(root, file)
                    arcname = os.path.relpath(file_full_path, batch_dir)
                    zipf.write(file_full_path, arcname)

        def cleanup_file():
            try:
                if os.path.exists(zip_path):
                    os.unlink(zip_path)
            except Exception:
                pass

        background_tasks.add_task(cleanup_file)

        return FileResponse(
            path=zip_path,
            filename=zip_filename,
            media_type='application/zip'
        )

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"生成报告失败: {str(e)}")


@router.get(
    "/api/v1/ui-test/tasks",
    summary="列出所有任务",
    tags=["UI自动化测试"]
)
async def list_ui_test_tasks(
        status: Optional[str] = Query(None, description="任务状态过滤（submitted/running/completed/failed）")
):
    from src.ui.modules.task_manager import get_task_manager, TaskStatus
    task_manager = get_task_manager()

    status_filter = None
    if status:
        try:
            status_filter = TaskStatus(status.lower())
        except ValueError:
            raise HTTPException(status_code=400, detail=f"无效的状态值: {status}")

    tasks = task_manager.list_tasks(status_filter)
    return JSONResponse({
        "tasks": tasks,
        "total": len(tasks),
    })


@router.post(
    "/api/v1/agent/heartbeat",
    summary="Agent 心跳",
    tags=["Agent管理"]
)
async def agent_heartbeat(
        payload: Dict[str, Any] = Body(..., description="心跳数据"),
):
    agent_name = payload.get("agent_name")
    agent_url = payload.get("agent_url")
    status = payload.get("status", "idle")

    if not agent_name:
        raise HTTPException(status_code=400, detail="agent_name 不能为空")

    from src.ui.agents.server_agent_registry import ServerAgentRegistry
    ServerAgentRegistry.remove_expired_agents()
    ServerAgentRegistry.upsert_agent(
        agent_name=agent_name,
        agent_url=agent_url,
        status=status,
    )

    logger.info("收到 Agent 心跳 | agent_name=%s, agent_url=%s, status=%s", agent_name, agent_url, status)

    return JSONResponse({
        "status": "ok",
        "message": "心跳已接收",
        "agent_name": agent_name,
    })