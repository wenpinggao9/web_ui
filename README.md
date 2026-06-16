# ui-automation-v3

LLM + Playwright 驱动的 UI 自动化测试框架：解析 Markdown 用例 → 规划动作 → 语义 DOM 定位 → 执行并生成报告。

## 快速开始

```bash
cp config/settings.yaml.example config/settings.yaml
# 编辑 config/settings.yaml：LLM、base_url、登录账号等（勿提交真实密钥）

pip install -r requirements.txt
playwright install chromium

PYTHONPATH=. python -m src.app --file tests/sample_ui_testcase.md --headed
```

可选：复制 `.env.example` 为 `.env`，通过环境变量注入 LLM API Key。

## 接入你自己的系统

| 配置项 | 说明 |
|--------|------|
| `ui_automation.base_url` | 被测系统登录页或首页 |
| `ui_automation.feature_mapping_file` | 模块导航映射（见 `config/feature_selectors.example.py`） |
| `ui_automation.test_files_library_dir` | 上传用例的资源目录，默认 `test_assets/` |
| `ui_automation.upload_ref_key` | 自动注入上传资源的 ref 名，默认 `upload_file` |
| `ui_automation.enable_flow_canvas` | 是否启用流程画布专项动作，默认 `false` |
| `ui_automation.flow_canvas` | 画布 iframe、`canvas_root_selectors`、节点子选择器等（见 `settings.yaml.example`） |

## 目录结构

```
src/agents/          # UITestAgent 主流程
src/ui/runtime/      # 元素解析、规则引擎、缓存
src/ui/runtime_worker/  # 本地有头执行 Worker（API 模式 execution_mode=local_worker）
src/ui/skills/       # 组件库 Skills（el-select、树、复选框等）
src/ui/modules/      # Playwright 执行、Prompt、报告
src/api/             # FastAPI 异步任务接口
tests/               # 示例用例 Markdown
test_assets/         # 上传测试文件目录（自行放置 sample.pdf 等）
config/              # 配置模板与导航映射示例
```

## 分布式执行（可选）

API 提交任务时 `execution_mode` 支持：

| 模式 | 说明 |
|------|------|
| `server` | 服务端无头浏览器执行（默认） |
| `local_worker` | 分发到已注册的 Runtime Worker（有头、可访问本机文件） |

启动 Worker：

```bash
PYTHONPATH=. python -m src.ui.runtime_worker.cli \
  --server http://127.0.0.1:8000 --token YOUR_TOKEN --name worker-1
```

## 开源说明

- 请勿将 `config/settings.yaml`、`.env` 或含真实密钥的文件提交到版本库。
- 运行产物默认写入 `output/ui_test/`（已在 `.gitignore` 中忽略）。
- 开源版自带**最小 Skills 包**（`SKILL.md` + 精简提示词）；扩展 `component_structures` 可手动编辑 `SKILL.md` frontmatter。
- **报告水印**：在 `config/settings.yaml` 的 `ui_automation.watermark` 配置顶栏/页脚/斜向大字，并写入 JSON 报告的 `_watermark` 字段。

## License

MIT — 见 [LICENSE](LICENSE)。
