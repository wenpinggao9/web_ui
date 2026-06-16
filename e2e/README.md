# e2e（Playwright TypeScript）

本目录用于**长期维护**的 Playwright e2e 工程，与 Python UI 自动化流水线配合使用。

## 目录说明

| 路径 | 说明 |
|------|------|
| `support/` | 手写维护：动作类型定义与统一执行器（提交到 Git） |
| `playwright_*.spec.ts` | Python 跑用例后**自动导出**的快照（已在 `.gitignore` 忽略） |

## 首次安装

```bash
npm install
npx playwright install chromium
```

## 运行

```bash
# 默认 baseURL=http://localhost:4173，可用环境变量覆盖
E2E_BASE_URL=http://localhost:4173 npm run test:e2e

# 有界面调试
npm run test:e2e:headed

# UI 模式
npm run test:e2e:ui
```

## 与 Python 导出的关系

- Python `PlaywrightRunner.generate_playwright_code()` 会生成**薄 spec**：只含 `ACTIONS` 数据，执行逻辑在 `support/run-actions.ts`。
- 导出文件通常**没有 selector**（规划阶段只有 intent），需手工补登录/导航/选择器后才能独立跑通。
- 长期维护建议：将稳定用例从导出快照提炼为 `e2e/cases/` 下的手写 spec（后续可按需添加）。
