"""UI Automation v3 - FastAPI 应用入口（仅 UI 自动化测试）"""

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.openapi.docs import get_swagger_ui_html
from textwrap import dedent
import logging
import os
from pathlib import Path

# 配置日志
if not logging.root.handlers:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s - %(message)s"
    )

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
TESTS_DIR = str(PROJECT_ROOT / "tests")
os.makedirs(TESTS_DIR, exist_ok=True)

app = FastAPI(
    title="UI Automation v3 API",
    version="3.0.0",
    description=dedent("""
    **UI Automation v3** - UI 自动化测试服务

    使用说明：
    - 本系统专注于 UI 自动化测试能力
    - 如有问题或建议，请联系项目维护者

    ## 功能模块

    ### UI 自动化测试
    - 支持上传测试用例文件（.md）
    - 异步执行测试任务
    - 实时查询任务状态和进度
    - 下载测试报告（ZIP格式）
    - 支持 server（无头）和 local_worker（有头可视化）两种执行模式
    - 支持 dom（选择器）和 vision（图像识别）两种元素定位策略
    """),
    docs_url=None,
    redoc_url="/redoc",
    openapi_url="/openapi.json",
)


@app.get("/docs", include_in_schema=False)
async def custom_swagger_ui():
    return get_swagger_ui_html(
        openapi_url=app.openapi_url,
        title=f"{app.title} - Swagger UI",
        swagger_js_url="https://cdn.jsdelivr.net/npm/swagger-ui-dist@5.9.0/swagger-ui-bundle.js",
        swagger_css_url="https://cdn.jsdelivr.net/npm/swagger-ui-dist@5.9.0/swagger-ui.css",
    )


# 配置CORS
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# 引入 UI 测试路由
from src.api.routers.ui_test_router import router as ui_test_router
app.include_router(ui_test_router)
