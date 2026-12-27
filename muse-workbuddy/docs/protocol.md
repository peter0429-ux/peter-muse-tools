# WorkBuddy 协议笔记（维护者参考）

本文件整理本连接器依赖的 WorkBuddy 接口。它来自公开的社区协议笔记、开源 DSH 插件和接口探测，**不是腾讯官方文档**。接口、字段和风控规则都可能变化；客户端升级后请先用真实账号重新验证。

本连接器默认客户端版本是 `5.5.2`（可通过 `MUSE_WORKBUDDY_CLIENT_VERSION` 覆盖）。请求头和 UA 在 `src/workbuddy/regions.mjs` 中集中生成。

## 站点

| | 国内版 | 国际版 |
| --- | --- | --- |
| Web / 插件 / 计费 | `https://www.workbuddy.cn` | `https://www.workbuddy.ai` |
| 登录 platform | `workbuddy` | `workbuddy-ai` |
| X-Domain / apiDomain | `www.workbuddy.cn` | `www.workbuddy.ai` |
| 聊天主路由 | `https://www.workbuddy.cn/v2/chat/completions` | `https://www.workbuddy.ai/v2/chat/completions` |
| 聊天备用（国内） | `https://copilot.tencent.com` | — |
| User-Agent | `WorkBuddy/<v> WorkBuddy/<v> CLI/<v>` | `WorkBuddy/<v> WorkBuddy AI/<v> CLI/<v>` |
| 每日签到 | 有 | 无 |

账号是同一套 Keycloak 体系，但不同站点的账号凭据不要混用。保存账号时会记录站点。

## 登录与 token

四个插件端点（相对站点根）：

| 方法 | 路径 | 用途 |
| --- | --- | --- |
| `POST` | `/v2/plugin/auth/state?platform=<platform>` | 获取 `state` 与 `authUrl` |
| `GET` | `/v2/plugin/auth/token?state=<state>` | 轮询换 `accessToken` / `refreshToken` |
| `GET` | `/v2/plugin/login/account?state=<state>` | 获取 uid / nickname（需 Bearer） |
| `POST` | `/v2/plugin/auth/token/refresh` | 轮换 token |

`auth/state` 需要 `X-Domain`、UA、`X-No-Authorization: true`、`X-No-User-Id`、`X-No-Enterprise-Id`、`X-No-Department-Info`。`auth/token` 在用户未完成授权时返回业务码 `11217`。登录链接会加上 `version` 和 `loginSessionId` 查询参数。连接器把链接展示给用户；浏览器登录由 WorkBuddy 官方页面完成。

`auth/token` 的 data 包含 `accessToken`、`refreshToken`、`expiresIn`、`refreshExpiresIn`、`domain` 等。连接器只把这些字段存在本机 `accounts.json`（0600）。

刷新请求：

```http
POST /v2/plugin/auth/token/refresh
Authorization: Bearer <old accessToken>
X-Refresh-Token: <refreshToken>
X-Auth-Refresh-Source: ide-main
X-Domain: www.workbuddy.cn
User-Agent: ...
```

刷新响应会返回新的 accessToken 和通常新的 refreshToken；**旧 refreshToken 会失效**。因此所有刷新都要在跨进程互斥锁内进行，并立即落盘。社区观察到服务端会在 JWT `exp` 到期前（约 20 分钟量级）提前退役 access token；连接器采用“access token 超过 2 分钟就在下一次使用前刷新”的保守策略。每个账号每次使用都只允许一个刷新在飞行；失败时不会删除 refresh token，但会将账号标记为需要重新登录。

## 计费与签到

插件 token 可用的计费路径（前缀 `/v2`）：

- `POST /v2/billing/meter/get-user-resource`：积分包；响应 `data.Response.Data.Accounts`。包字段有 `CycleCapacityRemain` / `CapacityRemain`、`CycleCapacitySize`、`CycleCapacityUsed`、`ExpiredTime`、`DeductionEndTime`、`AccountAttributes`（`grantSource` 如 `daily_checkin`）。连接器优先使用 `*Precise` 字符串字段。
- `POST /v2/billing/meter/checkin-status`：活动状态、今天是否已签、连签、每日积分、周进度。
- `POST /v2/billing/meter/daily-checkin`：领取当天积分；业务码 `0` 成功、`10001`/`1001` 今天已签到、`1002`/`1003` 无资格或活动结束、`11140` 风控。
- 部分客户端/版本使用 `POST /v2/billing/meter/checkin-activity-status` 作为签到状态路径；连接器在 `checkin-status` 不可用时会回退到它。

`checkin-status` 和 `daily-checkin` 曾出现过状态不同步（状态接口说未签，领取接口返回今天已签）。因此连接器的确认逻辑不只看一个接口：签到接口成功或返回“已签到”本身就算确认；签到前/后的状态接口也会作为补充证据。无法确认时不会标记成功。

请求头：`Authorization`、`Accept`、`Content-Type: application/json`、`X-Domain`、`X-Product: SaaS`、`X-Product-Code: workbuddy`、UA。body 是 `{}`。

## 模型目录

- 账号维度：`GET /console/enterprises/personal/models`
- 部署维度：`GET /v3/config`

两者都可能在某些站点/版本失败（例如国际版账号维度和国内版 `/v3/config` 可能返回 500/12403），连接器并行请求并合并可用字段。模型条目包含 `id`、`name`、`maxInputTokens`、`maxOutputTokens`、`contextWindow`、`supportsImages`、`supportsToolCall`、`supportsReasoning`、`reasoning.supportedEfforts`、`credits`、`tags`、`descriptionZh`。连接器会过滤明显不是对话模型的条目（如 `text-to-image`、极低输出上限的条目）。

## 聊天

```http
POST /v2/chat/completions
Authorization: Bearer <accessToken>
Accept: text/event-stream
Content-Type: application/json
X-Domain: <聊天主机>
X-Product: SaaS
X-Product-Code: workbuddy
X-Agent-Purpose: conversation
X-Agent-Intent: craft
X-Agent-Runtime: local-agent
X-IDE-Name: WorkBuddy
X-IDE-Type: WorkBuddy
X-IDE-Version: <client version>
X-Session-ID / X-Conversation-ID: <conversation id>
X-Model-ID: <model id>
X-Conversation-Message-ID / X-Conversation-Request-ID / X-Request-ID: <message id>
User-Agent: ...
```

请求体：

- `model`、`messages`、`stream: true`（非流式会被拒绝）；
- `messages` 的第一条必须是 `system`；
- `tools` 使用 OpenAI function 格式；工具结果用 `role: "tool"` + `tool_call_id`；
- `stream_options: { include_usage: true }`、`prompt_cache_key`；
- 思考模型可选 `reasoning_effort`（必须在目录的 `supportedEfforts` 中，或者让服务端使用默认）；
- 输出上限可选 `max_tokens`。

SSE 以 `data: [DONE]` 结束。工具调用按 `delta.tool_calls[].index` 聚合，参数是增量 JSON 字符串。连接器会在 HTTP 响应头阶段做鉴权重试、在流式阶段做空闲超时。没有 `[DONE]` 且没有 `finish_reason` 的流会被当作截断；`refusal` / `content_filter` 不重试；空响应会被报告为错误。

WorkBuddy 的国内网关有基于系统提示词字面的渠道校验。DSH 社区观察到特定品牌句和 `@` 文件引用段落会被 `11128` 拒绝；本连接器使用的子代理系统提示词不包含这些句子的组合，并且发送前会把 `DeepSeek Harness` 换成 `this harness` 作为防御性最小处理。

## WorkBuddy Code CLI 模式

连接器通过环境变量注入账号认证，而不是修改主机上 CLI 的登录态：

```text
CODEBUDDY_AUTH_TOKEN=<所选账号 accessToken>
CODEBUDDY_API_KEY_DISABLED=1
CODEBUDDY_INTERNET_ENVIRONMENT=internal|external
```

启动参数（CLI 自己的 `-p` 非交互模式）：

```text
codebuddy -p --dangerously-skip-permissions --output-format json --model <model>
```

任务文本通过 stdin 传入，不放在 argv 中。CLI 输出 JSON 后连接器优先取 `response` / `result` / `text` 等字段。`subagent.cli.command` 可以指定可执行文件路径；默认自动查找 `codebuddy` 或 `cbc`。这条路径不是连接器文件沙箱，CLI 使用主机用户权限。

已知限制：CLI 只拿到静态 access token，不会自动带 refresh token；连接器每次启动 CLI 任务前会强制刷新一次，并将默认超时设为 20 分钟，以避开常见的 access token 提前退役窗口。超长 CLI 任务仍可能需要重新提交，或改用 api 模式。容器镜像不包含 WorkBuddy Code CLI。

## 风险

Sign-in、签到、多账号和委派都属于第三方自动化。接口可能变，账号可能被限制，代理的 shell/CLI 模式可能修改主机文件。只在自己拥有、可控的主机和账号上使用；不要把凭据写进聊天、任务文本、日志或提交到仓库。

## 参考来源

- `@kukonce/dsh-workbuddy` 的 `docs/workbuddy-protocol.md`（接口、token、模型目录、SSE 和渠道限制的公开笔记）
- `dingminhua/dsh-connect-workbuddy`、`weibaohui/dsh-workbuddy-xdpool`（账号池、签到、积分与模型目录行为）
- `lxy579/workbuddy-auto-checkin`、`88lin/workbuddy-auto-signin`（签到接口、refresh 轮换和风险信号）
- `LinHaiJ/workbuddy-mcp`（WorkBuddy Code CLI `-p` 无头调用方式）
- `@tencent-ai/codebuddy-code` 包的 `CODEBUDDY_AUTH_TOKEN` / `CODEBUDDY_API_KEY_DISABLED` 认证设计

这些来源是社区研究，不是官方保证。详见 [THIRD_PARTY_NOTICES.md](../THIRD_PARTY_NOTICES.md)。
