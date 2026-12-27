# 把 muse-workbuddy 接入 Muse

本页说明如何让 Muse 通过自定义连接器（Custom Connector）管理 WorkBuddy 账号、签到和委派子代理。Muse 的 Custom Connector 入口和账号能力可能会变化；如果菜单名称不同，以你账号里实际出现的入口为准。

连接器同时支持：

- MCP **2026-07-28** 无状态协议（含 `server/discover`）
- 2025 年的 `initialize` 握手版本（2025-11-25 / 2025-06-18 / 2025-03-26 / 2024-11-05）

浏览器发起的带 `Origin` 请求会被拒绝；请让 Muse 从它的虚拟机或服务端客户端连接。

## Muse 需要什么

1. 一个能访问的 MCP 地址：`https://<你的域名>/mcp`（推荐 HTTPS）。
2. 一个 Bearer token：在连接器主机运行 `muse-workbuddy token show`，把输出填进 Muse 的安全凭据卡片，**不要发到聊天里**。
3. 连接器主机上至少有一个 WorkBuddy 账号：可以先在主机运行 `muse-workbuddy login`，也可以连接后让 Muse 调用 `workbuddy_login_start` 生成浏览器登录链接。

如果连接器和 Muse 在同一台云电脑上，且 Muse 能访问 loopback，可以使用 `http://127.0.0.1:8789/mcp`。否则用 Caddy / Nginx / Cloudflare Tunnel / Tailscale 提供 HTTPS 入口（见 README）。

## 接入步骤

```text
1. 在连接器主机运行：
     muse-workbuddy init
     muse-workbuddy login
     muse-workbuddy doctor
     muse-workbuddy serve --http
2. 配置 HTTPS，让 Muse 能访问 https://<域名>/mcp。
3. 运行 muse-workbuddy token show，把 token 只填到 Muse 的安全凭据输入框。
4. 在 Muse 对话里创建 Custom Connector，并保存为可复用技能。
```

## 在 Muse 中创建连接器

在 Muse 对话里发送类似下面的请求。**不要**把 token 写进这段文字。

```text
请为我把一个 MCP 服务接入为 Muse 的自定义连接器（Custom Connector），成功后保存成可复用技能。

名称：muse-workbuddy
传输：Streamable HTTP
MCP URL：https://workbuddy.example.com/mcp
认证：Bearer token（静态 token）。需要凭据时请弹出安全凭据输入卡片，我会在卡片里填写。
请不要在对话中向我索要 token，也不要把 token 写进聊天、文件或日志。

这个连接器用于管理我的 WorkBuddy 账号和把任务委派给 WorkBuddy 子代理。

连接后请先调用 tools/list，再调用 workbuddy_info 和 workbuddy_accounts_list 验证连通性。
如果还没有账号，请调用 workbuddy_login_start，把返回的 auth_url 原样展示给我本人；
我会在浏览器里完成 WorkBuddy 登录，然后你调用 workbuddy_login_check 等待成功。
不要让其他人访问这个链接，也不要向我索要密码、验证码、access token 或 refresh token。

请保存以下工作流：
- 查看账号用 workbuddy_accounts_list；不传 account 的工具调用默认使用当前活跃账号。
- 只有我明确要求切换默认账号时才调用 workbuddy_account_use；单次任务用 account 参数指定账号。
- 服务端会每天北京时间自动签到并复查状态，不要为了追求自动任务去频繁调用 workbuddy_checkin。
  如果我询问今天签到了没有，先调用 workbuddy_status（看实时签到状态和账本），需要补签时再调用 workbuddy_checkin。
- 国际版账号没有每日签到接口；国内版才有。
- 委派任务前先调用 workbuddy_info，确认 allowed_workspace_roots 和可用模式。
  用 workbuddy_delegate 提交自包含任务，再用 workbuddy_task_wait 循环等待到 succeeded/failed/cancelled；
  不要在没有终态时汇报结果，不要紧轮询。
- 子代理任务会消耗所选 WorkBuddy 账号的额度。api 模式默认只有文件工具，shell 需要连接器配置允许且任务显式传 shell=true。
  只有在我明确同意时才使用 shell 或 cli 真代理模式。
- 删除账号必须传真 confirm=true，并且先向我确认。
- 不要输出、询问或记录 WorkBuddy token、连接器 Bearer token、登录链接以外的凭据。
```

Muse 可能追问：

- **Transport**：选 Streamable HTTP（不是 stdio）。
- **MCP URL**：填 `https://<域名>/mcp`。
- **Auth**：选 Bearer token / Static token。在安全凭据卡片里填 `muse-workbuddy token show` 的输出。
- **OAuth**：连接器不支持 OAuth。如果某个入口只允许 OAuth，需要在支持自定义 Authorization 头的 MCP 客户端（例如 Muse Code 或本地测试客户端）里使用 Bearer token。

创建成功后，先做只读检查：

```text
请调用 muse-workbuddy 连接器的 tools/list、workbuddy_info 和 workbuddy_accounts_list，告诉我版本、账号数量、当前活跃账号、自动签到配置，以及是否检测到 WorkBuddy Code CLI。
```

## 添加账号

### 方式 A：在 Muse 里完成（推荐）

1. Muse 调用 `workbuddy_login_start`（可选 `region: "cn"` 或 `"intl"`，可选 `label`）。
2. Muse 把返回的 `auth_url` 原样展示给用户。
3. 用户在自己的浏览器登录 WorkBuddy 并确认；无论用微信、手机号还是其他 WorkBuddy 登录方式，都在 WorkBuddy 官方页面上完成。
4. Muse 调用 `workbuddy_login_check`，传 `login_id`，等待成功；成功后保存账号并返回账号 id。
5. 重复以上步骤可以添加多个账号，用 `label` 区分。
6. 如果用户只想用这个账号跑一次性任务，不用切换活跃账号；后续工具传 `account` 即可。

`auth_url` 大约 5 分钟过期；服务重启会丢失未完成的 login_id，需要重新开始。不要把登录链接转发给其他人。

### 方式 B：在连接器主机运行 CLI

```bash
muse-workbuddy login --region cn --label 工作号
```

CLI 会打印链接并在终端等待结果；把链接复制到自己的浏览器中完成登录。不要用脚本批量登录别人的账号。

## 使用示例

### 查看今天是否签到

```text
请查看我的 WorkBuddy 账号今天是否都签到了，列出每个账号的积分和今天签到账本；
如果有需要补签的国内版账号，先问我是否补签，不要直接操作。
```

Muse 应调用 `workbuddy_status`（可传 `all: true`）。

### 补签

```text
请给「工作号」补签今天的 WorkBuddy 签到，并确认签到状态。
```

Muse 应调用 `workbuddy_checkin(account="工作号")`，然后读取 `confirmed`、`confirmed_by` 和 `credit`。

### 切换默认账号

```text
以后不特别指定账号时，请默认使用 WorkBuddy 的「工作号」。
```

Muse 应调用 `workbuddy_account_use(account="工作号")`，然后告诉用户当前活跃账号。

一次性任务不要切换默认账号：

```text
用「海外号」帮我分析 /srv/projects/demo 的测试失败原因，不要修改文件。
```

Muse 应调用 `workbuddy_delegate(task=..., account="海外号", workspace="/srv/projects/demo", shell=false)`，然后循环 `workbuddy_task_wait`。

### api 模式子代理

```text
请把下面任务交给 WorkBuddy 子代理：
在工作区 /srv/projects/demo 中找出 npm test 失败的原因，写一个分析文件 report.md，
不要修改业务代码，完成后把结果和文件变化告诉我。
```

Muse 应：

1. `workbuddy_info` 确认 `/srv/projects/demo` 在 allowed_roots 中。
2. `workbuddy_delegate(task=..., workspace="/srv/projects/demo", mode="api")`。
3. `workbuddy_task_wait` 循环到终态。
4. 读取 `result`、`files_changed`，如实向用户汇报。

### CLI 模式子代理（需要主机安装 WorkBuddy Code CLI）

```text
用 WorkBuddy 的 Code CLI 模式，针对 /srv/projects/demo 做一个只读代码审查，
只说明问题，不修改文件；使用我的「工作号」账号。不要开启 shell 时先问我。
```

Muse 应先调用 `workbuddy_info` 看 `cli_available`，再调用 `workbuddy_delegate(mode="cli", ...)`。CLI 模式就是 WorkBuddy Code CLI 自己的智能体，会使用它自己的技能与工具；开始前要告知用户它会以主机用户权限操作文件。

## 自动签到说明

自动签到由连接器服务进程内的调度器执行，而不是 Muse 在对话中定时触发。因此：

- 连接器常开主机/云电脑必须保持在线，服务必须保持运行；
- 每天北京时间 09:05 默认执行，若失败或有未确认账号 20:05 再补一次；
- 重启后会补做当天尚未成功的账号；
- 结果记录在 `checkin-ledger.json`，`workbuddy_status` 会返回当日账本；
- 目前不会主动向 Muse 推送完成消息。用户询问时再查询状态即可。

如果服务容器/进程被回收，自动签到不会发生。需要外部定时器时可以在主机 cron 里运行 `muse-workbuddy checkin --all`，但要避免和内部调度同时运行造成重复（签到接口本身幂等，但会多打请求）。

## 安全边界

- Muse 只拿到这个连接器的 Bearer token；WorkBuddy 的 access/refresh token 留在连接器主机，工具返回值不会包含它们。
- 登录链接只给用户本人，不要转发；不要向 Muse 索要或粘贴 WorkBuddy token。
- 删除账号凭据需要 `confirm=true`，它会删除本机账号并停止后续签到/委派，但不会撤销 WorkBuddy 远端会话。
- api 模式的 shell 工具要求连接器配置显式开启，并且每个任务显式 `shell=true`；cli 模式属于主机级真代理，权限更高。
- 如果只需要查看状态，可以使用只读模式（`--read-only` 或 `MUSE_WORKBUDDY_READ_ONLY=1`）；此时签到、委派、账号删除和自动签到都会关闭。
- 不要在一个不可信/共享的主机上开放这个连接器；拿到 Bearer token 的人可以管理本机的 WorkBuddy 账号并消耗额度。
