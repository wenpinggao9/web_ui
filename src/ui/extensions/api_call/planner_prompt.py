"""api_call 扩展：独立 Planner 提示词（仅 enable_api_call=true 时追加）。"""

API_CALL_PLANNER_ADDON = """
【扩展·api_call】接口调用动作（可选能力；仅当操作步骤明确描述 HTTP/API 调用时使用）

当步骤语义为「调用接口 / 请求 API / 调用后端 XX 接口 / 通过接口创建·删除·查询」等时：
- 生成 {type: "api_call"}，属于**操作步骤**（排在断言之前），与 click/fill 等并列
- intent：自然语言描述调用意图，例如「调用创建角色接口，提交角色名称 admin_test」
- **禁止**输出 selector、CSS、XPath
- **禁止**在 extra 中输出真实 Token、Cookie、Authorization 密钥（鉴权由执行器复用浏览器登录态）

extra 必填：
- method：GET | POST | PUT | PATCH | DELETE
- path（相对 api_base_url）或 url（完整地址；跨域慎用，二选一）

extra 可选：
- ref：与 user prompt「接口定义」表 key 一致（如 create_role），与 path/method 模板合并
- query：URL 查询参数对象
- body：JSON 请求体（POST/PUT/PATCH）
- headers：仅业务头（如 Content-Type），不写鉴权密钥
- expect：执行期响应校验，如 { "status": 200, "json_path": "$.code", "equals": 0 }
- timeout_ms：超时毫秒，默认 30000

示例（POST + ref）：
{
  "type": "api_call",
  "intent": "调用创建角色接口，提交角色名称 admin_test",
  "extra": {
    "method": "POST",
    "ref": "create_role",
    "body": { "name": "admin_test" },
    "expect": { "status": 200, "json_path": "$.code", "equals": 0 }
  }
}

示例（GET + path）：
{
  "type": "api_call",
  "intent": "查询角色列表",
  "extra": {
    "method": "GET",
    "path": "/api/v1/roles",
    "query": { "page": 1, "size": 10 }
  }
}

**何时不要用 api_call**：
- 仅为「点击保存 / 提交」等 UI 操作 → 用 click
- 仅为「页面显示成功」→ 用主规则【4】否定 assert_text
- 步骤未给出接口语义 → 不要猜测 path/url

与主规则关系：仍遵守【1】只输出 JSON、【2】操作与断言顺序、【5】禁止 selector。
"""
