# api_call 扩展

可选能力：`enable_api_call: true` 时启用 HTTP 接口步骤。

## 启用

```yaml
ui_automation:
  enable_api_call: true
  api_base_url: "https://api.example.com"   # 可选，默认同 base_url 的 origin
  api_catalog_file: "config/api_catalog.yaml"
```

## 删除本能力

1. 删除 `src/ui/extensions/api_call/`
2. 执行 `rg "enable_api_call|api_call|extensions.api_call" src config` 清理 hook
3. 删除 `config/api_catalog.yaml.example`（若存在）
