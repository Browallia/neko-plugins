# 接入自定义 AI 模型

在 Neko 内可点击插件的「配置指南」查看[同一份教程](docs/index.md)。

此插件适用于 Neko 1.5.0 及以上版本，可把 OpenAI / Anthropic 兼容中转站、本地模型网关或独立 Codex Profile 添加为执行器，供主聊和后台子任务使用。请只连接你信任的服务：选中执行器后，它会收到该轮对话或分派给它的任务内容。

## 快速上手

安装并启用 **接入自定义 AI 模型**，打开插件设置。只接入一个已知模型时用方式 A；要配置多个执行器、自动拉取模型列表或读取 Codex 模型目录时用方式 B。

### 方式 A · 单实例快速添加

1. 清空「批量配置文件」，然后填写以下四项。这里以支持 OpenAI Chat Completions 的中转站为例：

   | 表单项 | 怎么填 |
   | --- | --- |
   | 服务简称 | `my-gateway`。用小写字母开头，后接小写字母、数字、连字符或下划线，共 2–40 个字符；不要使用内置执行器的 ID。 |
   | 接口类型 | 选「OpenAI 兼容（聊天接口）」。按服务提供的接口选协议，而不是按模型品牌选。 |
   | 服务地址 | `https://your-oneapi.example.com/v1`。换成服务的实际 API 基础地址，不要在末尾加 `/chat/completions`。 |
   | 模型名称（服务商提供） | `gpt-4o-mini`。以服务实际提供的模型 ID 为准。快速添加只登记这一个模型，不会自动拉列表。 |

2. 需要 API Key 时，在「密钥备注名（可选）」填 `provider_my-gateway_api_key`，在「服务密钥（可选）」填真实 Key。不需要鉴权时，留空凭证引用，并清除以前填写的临时凭证。
3. 依次点击 **保存设置**（界面按钮可能显示为「保存配置」）→ **应用模型配置** → **刷新模型**。导入会新增或更新同 ID 的执行器，保留其他执行器。
4. 导入成功后，可以点「清除凭证」再保存，清除的是表单里的临时值，不会删除已存进插件 Vault 的 Key。

### 方式 B · 批量配置文件

1. 把下面某个示例的完整 JSON 数组粘贴到「批量配置文件（JSON，高级）」。配置多个执行器时，把各示例中的对象放在**同一个数组**里，用逗号分隔，ID 不可重复，最多 16 个实例。
2. 需要鉴权时，JSON 只写 `auth.secret_name`（例如 `provider_openrouter_api_key`）。将同一个名字填入「密钥备注名（可选）」，真实 Key 只填在密码框「服务密钥（可选）」。导入时插件会把值写入自己的 Vault。不要把明文 Key 写进 JSON、服务 URL、`custom_headers` 或工具调用参数；敏感请求头应通过 `custom_header_secrets` 引用 Vault。
3. 点击 **保存设置**（或「保存配置」）→ **应用模型配置** → **刷新模型**。如果有多个新的 Key，保留完整数组，每次只填一组引用和值，分别保存并导入；都成功后清除表单的临时凭证并保存。

> **导入非空 JSON 草稿会替换整份执行器列表。** 草稿中没列出的实例会被移除，同时删除它们绑定的 Vault 凭证。想加一个实例但不替换其他实例，请用方式 A，或在草稿中保留所有要继续使用的实例。非空草稿优先于快速添加字段。

## 5 个常见 Router / 网关配置示例

以下是可粘贴的草稿模板。含 `example.com` 的地址是占位示例；请替换成实际网关地址，并按需更换模型 ID。没有鉴权的回环示例只适用于你信任、且确实无需 Key 的本地服务。

### 1. OpenRouter：自动拉取模型列表

先按方式 B 保存 OpenRouter 的 API Key。刷新时，插件会用该凭证请求 `https://openrouter.ai/api/v1/models`。

```json
[
  {
    "id": "openrouter",
    "display_name": "OpenRouter",
    "protocol": "openai-chat",
    "base_url": "https://openrouter.ai/api/v1",
    "auth": {"type": "api_key", "secret_name": "provider_openrouter_api_key"},
    "model_discovery": {"mode": "models_endpoint", "endpoint_path": "/models"}
  }
]
```

### 2. OneAPI / NewAPI 中转站：自动拉取模型列表

替换站点域名，并在表单中导入中转站发放的 Key。刷新时会请求基础地址下的 `/models`；如果站点未开放模型列表，可改用 `static_list`，填写站点公布的模型 ID。

```json
[
  {
    "id": "oneapi",
    "display_name": "OneAPI / NewAPI",
    "protocol": "openai-chat",
    "base_url": "https://your-oneapi.example.com/v1",
    "auth": {"type": "api_key", "secret_name": "provider_oneapi_api_key"},
    "model_discovery": {"mode": "models_endpoint", "endpoint_path": "/models"}
  }
]
```

### 3. Anthropic / Claude 中转站：手动列出模型

适用于兼容 Anthropic Messages API 的站点；插件默认使用 `x-api-key` 请求头。将 `static_models` 替换为站点支持的模型 ID。若中转站实际提供的是 OpenAI Chat Completions 接口，应改用 `openai-chat`。

```json
[
  {
    "id": "claude-relay",
    "display_name": "Claude 中转站",
    "protocol": "anthropic-messages",
    "base_url": "https://your-claude-relay.example.com/v1",
    "auth": {"type": "api_key", "secret_name": "provider_claude-relay_api_key"},
    "model_discovery": {"mode": "static_list", "static_models": ["claude-sonnet-4-5"]}
  }
]
```

### 4. 本地 vLLM / Ollama / LiteLLM：无鉴权的 OpenAI 兼容网关

在插件设置里勾选 `allow_loopback_http`；它是插件级设置，不要写进草稿对象。这里假定服务已在 Neko 后端可访问的回环地址 `localhost:<port>` 监听，并提供 `/v1/models` 和 `/v1/chat/completions`。保存前将 `<port>` 替换为实际端口；Ollama 要用 OpenAI 兼容接口，而不是原生 `/api`。

```json
[
  {
    "id": "local-gateway",
    "display_name": "本地模型网关",
    "protocol": "openai-chat",
    "base_url": "http://localhost:<port>/v1",
    "auth": {"type": "none"},
    "model_discovery": {"mode": "models_endpoint", "endpoint_path": "/models"}
  }
]
```

### 5. 本地 Responses 代理：独立 Codex Profile

1. 在运行 Neko 后端的机器上安装可用的 Codex CLI，启动兼容 OpenAI Responses API 的本地代理，并勾选 `allow_loopback_http`。Neko 为此执行器管理独立的 Codex Profile，不会覆盖默认 Profile。
2. 准备模型目录文件，例如将下方内容保存为 `codex-models.json`，并把 `slug` 换成代理实际支持的模型 ID。若已有适用于 Codex 的模型目录，可以直接使用。

   ```json
   {
     "models": [{"slug": "gpt-5-mini", "display_name": "GPT-5 mini"}]
   }
   ```

3. 将 `<port>` 替换为本地代理的实际端口，把草稿里的 `/path/to/codex-models.json` 换成 Neko 后端可读的实际绝对路径。`catalog_file` 指向的必须是已存在的普通 JSON 文件（不能是符号链接），保存设置时就会校验。这个目录文件的内容不要一起粘贴进草稿。

```json
[
  {
    "id": "local-codex",
    "display_name": "本地 Codex Profile",
    "protocol": "codex-cli-profile",
    "base_url": "http://localhost:<port>/v1",
    "auth": {"type": "none"},
    "protocol_options": {"wire_api": "responses"},
    "model_discovery": {"mode": "catalog_file", "catalog_file": "/path/to/codex-models.json"}
  }
]
```

## 常见问题与排错

- **本地 HTTP 保存失败？** 检查是否勾选 `allow_loopback_http`。HTTP 仅允许回环地址（`localhost`、`127.0.0.1` 或 `[::1]`），其他地址须用 HTTPS。如果 Neko 在容器中运行，回环地址指的是后端所在的容器，不是浏览器或宿主机。
- **导入后没有模型？** 再点一次「刷新模型」或「检测连通性」，然后查看「已接入的模型服务」页的状态和模型数。自动发现失败时检查基础地址、`/models` 和鉴权；手动列表能显示模型，并不代表上游一定能生成，建议发一条简短消息验证。
- **出现 401 / 403？** 检查凭证是否有效、权限是否足够，以及表单里的引用是否与草稿中的 `auth.secret_name` 完全一致。确认执行过「应用模型配置」，仅保存设置不会把临时凭证写入执行器的 Vault 引用。
- **在哪里选择新执行器？** 主聊在输入区的模型选择器中选新执行器和模型；子任务在「新建后台任务」中选「执行器」和「子任务模型」，也可以在「后台执行器」设置中修改默认子任务路由。看不到时，先确认插件和实例已启用、已有可用模型，再检查草稿是否把 `allow_main_chat` 或 `allow_subtasks` 设成了 `false`。

### 后台整理与摘要

向导的独立开关或批量配置中的 `supports_auxiliary` 仅在显式设为 `true` 时授权后台使用，不影响主聊与子任务。模型工具无权修改此项。SDK 1.5 旧宿主仍可能枚举这些路由；插件会在调用 HTTP 或 CLI 前跳过未授权的非流式辅助请求。候选排序和预算扣除仍需宿主按此能力过滤。连续两次健康或发现失败后暂停探测 5–10 分钟，成功后重置。手动检测、刷新模型或更换关联密钥可立即重试。
