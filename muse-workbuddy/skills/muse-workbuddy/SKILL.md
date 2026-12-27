---
name: workbuddy-accounts-and-subagents
description: 通过 muse-workbuddy 连接器管理 WorkBuddy 账号、每日签到、账号切换，并把任务委派给 WorkBuddy 子代理（api 文件工具模式或 WorkBuddy Code CLI 模式）。When the user mentions WorkBuddy, asks about a daily check-in, wants to switch accounts, or wants to delegate a task to WorkBuddy, use this workflow.
---

# WorkBuddy 账号与子代理

你可以通过 `workbuddy_*` MCP 工具管理用户的 WorkBuddy 账号，并把完整任务委派给 WorkBuddy。只使用这个连接器提供的工具，不要自己访问 WorkBuddy 站点或索要凭据。

## 1. 先确认账号

- 先调用 `workbuddy_accounts_list`，查看账号 id、站点、活跃账号和是否需要重新登录。
- 如果还没有账号：
  1. 调用 `workbuddy_login_start`（可选 `region: "cn" | "intl"`、`label`）。
  2. 把返回的 `auth_url` 原样展示给用户本人，请用户在浏览器中完成 WorkBuddy 官方登录。
  3. 调用 `workbuddy_login_check`（传 `login_id`）等待成功。
- 用户必须在浏览器里自己完成登录；不要向用户索要密码、验证码、access token 或 refresh token，也不要写进聊天或文件。
- 登录链接只给用户本人，不要转发或写入代码仓库。

## 2. 切换或指定账号

- 不传 `account` 的工具使用当前活跃账号。
- `workbuddy_account_use` 会改变默认账号。只有在用户明确要求“以后默认用某个账号”时才调用。
- 一次性任务（签到、状态、模型、委派）请直接传 `account`，不要改变默认账号。
- 删除账号必须在用户明确同意后传 `confirm=true`；它只删除本机凭据，不会撤销 WorkBuddy 远端会话。

## 3. 签到与状态

- 服务端会按北京时间自动签到并复查状态。不要为了让自动任务运行而反复调用 `workbuddy_checkin`。
- 用户问“今天签到了没有”或要核对结果时，调用 `workbuddy_status`（可传 `all: true`），读取每个账号的实时签到状态、积分和 `checkin_ledger`。
- 用户要求手动补签时，调用 `workbuddy_checkin`（可传 `account` 或 `all: true`）。
- 只有 `confirmed=true` 才能说签到成功；否则如实说明 `status`、`error` 或 `confirmed_by`。国内版可能有签到接口，国际版一定没有（返回 `unsupported`）。
- 出现 `risk: true` 或风控文案时立即停止重试；不要用循环调用去“碰运气”。
- 签到会修改账号状态；手动补签前如果用户没有明确要求，先确认。

## 4. 委派任务给 WorkBuddy 子代理

1. 调用 `workbuddy_info` 查看 allowed workspace roots、当前默认模式和 CLI 是否可用。
2. 选择账号：不传 `account` 用活跃账号；一次性任务直接传 `account`。
3. 选择模式：
   - `mode: "api"`（通常默认）：WorkBuddy 模型 + 连接器文件工具。任务必须自包含；文件操作限制在 workspace 内。
   - `mode: "cli"`：调用主机上的 WorkBuddy Code CLI，使用它自己的智能体和技能。只有 `cli_available=true` 时可用；运行前告知用户它会以主机用户权限操作文件。
4. 可选：`workspace`（必须是 allowed_roots 下已存在的绝对路径；省略则使用默认或 scratch）、`model`（来自 `workbuddy_models` 或 `auto`）、`max_steps`。
5. `shell` 默认关闭。只有连接器配置允许 shell 且任务确实需要执行命令时，先向用户说明，再传 `shell: true`。
6. 调用 `workbuddy_delegate`，保存返回的 `task.id`。可以传 `wait_seconds` 但最多只会阻塞 25 秒。
7. 任务还未结束时，循环调用 `workbuddy_task_wait`，每次最多 25 秒；不要紧轮询，也不要在 `queued` / `running` 时声称完成。
8. 终态后读取 `result`、`files_changed`、`error`。任务失败就如实报告；不要重试高风险操作或风控相关操作。
9. 任务会消耗所选 WorkBuddy 账号的额度；提交前向用户说明。

## 5. 安全规则

- 永远不要向用户索要 WorkBuddy token、密码或验证码；也不要在回复、文件或日志中输出 token。
- `task` 不要包含任何密码、验证码或 token。
- 不要在未确认的情况下声称签到、文件写入或命令执行成功。
- 只代理用户自己的账号；不要用这个连接器登录或管理他人的账号。
- 如果工具返回错误，读取 `error.message` 和 `error.code`，用通俗语言解释；不要编造完成结果。
