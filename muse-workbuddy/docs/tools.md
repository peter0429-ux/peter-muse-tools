# 工具参考

工具名都以 `workbuddy_` 开头，共 14 个；只读模式会移除 `workbuddy_checkin`、`workbuddy_delegate` 和 `workbuddy_account_remove`。MCP 成功结果的结构是：

```json
{ "content": [{ "type": "text", "text": "{\"ok\":true,...}" }] }
```

失败时带 `isError: true`，文本是：

```json
{ "ok": false, "error": { "message": "...", "code": "..." } }
```

`error` 可能还包含 `status`、`business_code`、`retryable`。任何工具都不返回 WorkBuddy access/refresh token。工具返回的登录链接是给用户本人使用的授权链接，不是连接器 token。

## 发现与连接

| 工具 | 作用 | 参数 |
| --- | --- | --- |
| `workbuddy_info` | 查看版本、账号数量、自动签到调度、子代理默认模式、api 工具（是否允许 shell）、CLI 是否可用、允许的工作区根目录 | 无 |

`workbuddy_info` 不访问 WorkBuddy 账号接口。委派任务前先调用它，能知道 workspace 应该传什么，以及当前主机能不能用 `mode="cli"`。

## 账号

| 工具 | 作用 | 参数 |
| --- | --- | --- |
| `workbuddy_accounts_list` | 列出账号 id、昵称/标签、站点、是否活跃、是否需要重新登录 | 无 |
| `workbuddy_login_start` | 生成 WorkBuddy 浏览器授权链接；把 `auth_url` 原样给用户，然后调用 login_check | `region`（`cn` 默认 / `intl`）；`label`（可选，最多 80 字符）；`activate`（默认 true） |
| `workbuddy_login_check` | 等待/检查登录；成功后保存账号，返回 account id | `login_id`（必填）；`wait_seconds`（0–50，默认 20） |
| `workbuddy_account_use` | 设置当前活跃账号 | `account`（必填；id 或唯一的 label/昵称） |
| `workbuddy_account_remove` | 删除本机保存的账号凭据；不会撤销 WorkBuddy 远端登录；只读模式禁用 | `account`（必填）；`confirm`（必须为 true） |

规则：

- 不要通过对话向用户索要密码、验证码、access token 或 refresh token；登录只能走 `workbuddy_login_start` 的浏览器链接。
- `workbuddy_login_start` 返回的 `login_id` 只在当前服务进程内存中有效；服务重启后需要重新开始登录。
- 添加多个账号时重复 login_start/login_check，用 `label` 区分。
- 登录链接大约 5 分钟过期。Muse 应把链接完整展示给用户；如果用户的客户端不能打开链接，可复制到手机或电脑浏览器。
- `workbuddy_account_use` 会改变后续默认账号，只在用户明确要求时调用。
- `workbuddy_account_remove` 不撤销 WorkBuddy 服务端会话；如果用户要退出其他设备，需要在 WorkBuddy 客户端里操作。

## 状态、签到与模型

| 工具 | 作用 | 参数 |
| --- | --- | --- |
| `workbuddy_status` | 实时查询登录是否有效、剩余积分、今日签到状态，并返回当日自动签到账本 | `account`（可选）；`all`（默认 false，查询全部） |
| `workbuddy_checkin` | 手动签到国内版账号并确认状态；返回结果摘要 | `account`（可选）；`all`（默认 false）；不能同时传 account 和 all |
| `workbuddy_models` | 查询账号可用模型（上下文/token 限制、图片/工具/思考能力、积分倍率） | `account`（可选）；`refresh`（默认 false） |

- 不传 `account` 且 `all=false` 时使用当前活跃账号。`workbuddy_status` 会为每个目标账号查询积分和签到状态；`workbuddy_checkin` 在签到前查状态、签到后复查，并把结果写入 `~/.muse-workbuddy/checkin-ledger.json`。
- 签到结果中的关键字段：`status`（`checked` / `already` / `failed` / `unsupported` / `skipped`）、`confirmed`、`confirmed_by`、`credit`、`streak_days`、`error`、`checkin_status`。
- `confirmed=true` 表示至少有一个可信依据（签到接口成功/已签到、签到前状态或签到后状态）；`confirmed_by` 记录来源。没有确认时不要向用户报告成功。
- 国际版账号的签到结果会是 `status: "unsupported"`。`workbuddy_status` 仍会查询积分。
- `workbuddy_checkin` 不需要 `confirm=true`，但它是修改账号状态的操作，只应在用户要求或自动任务中使用。自动签到由服务端调度器执行，不要为了让自动任务执行而反复调用这个工具。
- 签到风控信号（例如业务码 `11140`）会作为 `failed` + `risk: true` 返回，连接器不会进行重试轰炸。

## 委派子代理

| 工具 | 作用 | 参数 |
| --- | --- | --- |
| `workbuddy_delegate` | 提交一个自包含任务，返回 task id | `task`（必填）；`account`；`mode`（`api` / `cli`）；`model`；`workspace`；`shell`（默认 false，仅 api）；`max_steps`；`wait_seconds`（0–25，默认 0） |
| `workbuddy_task_wait` | 最多等待 25 秒并返回任务记录 | `task_id`（必填）；`timeout_seconds`（0–25，默认 20） |
| `workbuddy_task_status` | 查看任务当前状态/结果/错误/进度/文件变化 | `task_id`（必填） |
| `workbuddy_task_list` | 列出最近任务（按时间倒序） | `status`（可选过滤）；`limit`（默认 20，最大 100） |
| `workbuddy_task_cancel` | 请求取消任务 | `task_id`（必填） |

工作流：

1. `workbuddy_info` → 看 `allowed_roots`、`subagent` 和 `cli_available`。
2. `workbuddy_accounts_list` → 选账号；不需要切换默认账号时直接给 `workbuddy_delegate` 传 `account`。
3. `workbuddy_delegate` → 拿到 `task.id`。
4. 如果状态还是 `queued` / `running`，循环调用 `workbuddy_task_wait`，每次最多 25 秒；直到 `succeeded` / `failed` / `cancelled`。
5. 终态后读取 `result`、`files_changed`、`error`。不要在没有终态时汇报结果。

任务记录的关键字段：

- `status`：`queued`、`running`、`succeeded`、`failed`、`cancelled`
- `provider_label`、`account`、`account_label`、`mode`、`model`
- `workspace`、`workspace_is_scratch`
- `result`、`error`、`usage`、`steps`、`files_changed`
- `progress`：最近进度事件
- `hint` 由工具返回，给出下一步建议

注意：

- `task` 必须自包含；子代理不能向调用方追问。
- **任务会消耗所选 WorkBuddy 账号的额度**（API 模式按模型计费，CLI 模式按 WorkBuddy 账号/模型计费）。
- `mode="api"` 是默认模式；`shell=true` 要求配置里 `subagent.tools` 包含 `shell`，否则报错。shell 命令不受操作系统沙箱保护。
- `mode="cli"` 会在连接器主机启动 WorkBuddy Code CLI，使用它自己的工具与技能；文件访问权限由 CLI 所在系统和其权限决定。连接器仍会给它一个工作目录，但不能从 OS 层面保证它只访问该目录。
- `workspace` 必须已存在并且位于 `allowed_roots` 下；不传就使用默认或 scratch 工作区。显式工作区不会自动创建。
- 默认 api 模式文件工具保护 `.git`、连接器 home 和系统凭据目录；不跟随符号链接。
- `workbuddy_task_cancel` 对运行中的任务可能需要几秒收尾；用 wait/status 确认最终态。

## 自动签到账本

`workbuddy_status` 返回每个账号当天的 `checkin_ledger`，以及整体 `automation`：

```json
{
  "enabled": true,
  "configured_auto": true,
  "time": "09:05",
  "retry_time": "20:05",
  "timezone": "Asia/Shanghai",
  "next_run_at": "2026-12-26T01:05:00.000Z",
  "read_only": false
}
```

账本文件是 `~/.muse-workbuddy/checkin-ledger.json`，按北京时间日期记录每个账号的 `status`、`confirmed`、`confirmed_by`、`credit`、`attempts`、`last_attempt_at`、`message`、`error`，以及每次运行的摘要。保留最近 90 天。

## 错误码

| code | 含义 |
| --- | --- |
| `ACCOUNT_REQUIRED` | 还没有保存任何账号 |
| `ACCOUNT_NOT_FOUND` / `ACCOUNT_AMBIGUOUS` | account 参数没有匹配到唯一账号 |
| `ACCOUNT_LOGIN_REQUIRED` | 账号需要重新走浏览器登录；refresh 失败或刷新后的请求仍被拒绝 |
| `INVALID_REGION` | region 不是 `cn` / `intl` |
| `LOGIN_NOT_FOUND` / `LOGIN_START_FAILED` | 登录会话不存在或开始登录失败 |
| `UPSTREAM_*` | WorkBuddy 接口业务码或 HTTP 错误；`UPSTREAM_NETWORK` / `UPSTREAM_TIMEOUT` 可重试 |
| `CHECKIN_RISK_SIGNAL` / `CHECKIN_INACTIVE` / `CHECKIN_UNCONFIRMED` | 签到被风控、活动不可用，或没有确认成功 |
| `READ_ONLY` | 只读模式下禁止该操作 |
| `SHELL_NOT_AVAILABLE` | 配置未启用 api shell |
| `CLI_NOT_INSTALLED` / `CLI_TIMEOUT` / `CLI_EXIT_ERROR` | WorkBuddy Code CLI 缺失、超时或非零退出 |
| `TASK_NOT_FOUND` / `TASK_TIMEOUT` / `TASK_CANCELLED` / `TASK_SHUTDOWN` | 任务管理错误 |
| `CONFIRMATION_REQUIRED` | 删除账号没有传 confirm=true |
| `INVALID_ARGUMENT` | 参数类型或取值范围错误 |
