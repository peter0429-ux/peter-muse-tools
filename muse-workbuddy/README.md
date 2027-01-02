# Muse WorkBuddy 连接器（muse-workbuddy）

让 Muse 通过一个自托管的 MCP 连接器管理你的 **WorkBuddy（腾讯 WorkBuddy AI 桌面工作台）** 账号：

- 用浏览器授权链接登录一个或多个 WorkBuddy 账号，**不需要把密码、验证码或 token 交给 Muse**；
- 自动刷新并轮换 access/refresh token，随时切换当前账号，或在单次调用中指定账号；
- 每天按北京时间自动签到（国内版），签到后再次查询状态与积分并写入签到账本；也可以手动查询/补签；
- 把任务委派给 WorkBuddy，把它作为子代理：
  - **api 模式（默认）**：WorkBuddy 模型 + 连接器的文件工具（可选 shell），支持异步提交、等待、取消、工作区与文件变化报告；
  - **cli 模式**：直接在连接器主机调用 WorkBuddy Code CLI，让它的智能体使用自己的技能与工具。

Muse 侧只需要一个 **Streamable HTTP MCP 地址 + 静态 Bearer token**。

> **非官方项目与风险提示**
>
> WorkBuddy 的插件/账号接口和 Code CLI 行为不是官方开放 API，可能随客户端或服务端更新而变化。项目与腾讯、WorkBuddy、Meta 均无关联，也未获认可。
>
> 自动签到、多账号管理、委派任务都可能消耗账号额度或触发服务条款/风控限制。请只使用你自己的账号，并遵守 WorkBuddy 的服务条款；出现风控信号时请停止自动重试。**是否使用由你自行判断并承担风险。**
>
> 代码已通过本地单元测试（`test/`），但**尚未用真实 Muse 账号和真实 WorkBuddy 账号做端到端联调**；首次使用时请先执行 `doctor` 和一个只读/低风险任务验证。

## 架构

```text
Muse（云电脑或远程客户端）
   │  MCP Streamable HTTP + Bearer token
   ▼
muse-workbuddy（你的常开主机 / 云电脑）
   ├─ 账号池：~/.muse-workbuddy/accounts.json（0600）
   │    ├─ 浏览器授权链接登录（插件 auth 流程）
   │    ├─ access/refresh token 自动续期与轮换（跨进程文件锁）
   │    └─ 当前活跃账号 / 按调用指定账号
   ├─ 每日签到调度器（北京时间，服务运行期间）
   │    └─ 签到 → 复查签到状态 → 查询积分 → 写账本
   ├─ 子代理：WorkBuddy 模型 + 文件/shell 工具循环
   └─ 子代理：本机 WorkBuddy Code CLI（可选）
```

需要 Node.js **22 或更新版本**。**零第三方运行时依赖**，不需要 `npm install` 来运行；只有 `npm test` 使用 Node 自带测试框架。以下命令假设 `bin/muse-workbuddy.mjs` 已 `chmod +x` 并链接到 PATH；没有链接时把 `muse-workbuddy` 换成 `node bin/muse-workbuddy.mjs`。

## 快速开始

```bash
# 1. 解压后进入目录，例如 /opt/muse-workbuddy
cd /opt/muse-workbuddy
chmod +x bin/muse-workbuddy.mjs

# 2. 初始化：配置目录、config.json 和访问令牌
muse-workbuddy init
# 等价于 node bin/muse-workbuddy.mjs init

# 3. 添加第一个 WorkBuddy 账号（浏览器授权链接，不需要密码）
muse-workbuddy login

# 4. 检查配置、账号登录与 WorkBuddy API 连通性
muse-workbuddy doctor

# 5. 启动 HTTP MCP 服务（默认 127.0.0.1:8789）
muse-workbuddy serve --http

# 6. 在另一个终端获取 Muse 要填的 Bearer token
muse-workbuddy token show
```

`login` 会打印一个 WorkBuddy 登录链接。把链接在浏览器里打开，用你自己的 WorkBuddy 账号完成登录（扫码/手机号等由 WorkBuddy 官方登录页决定），CLI 会等待并自动把账号保存到本机。**链接只给账号本人，不要转发。**

`serve --http` 默认监听 `127.0.0.1:8789`，MCP 地址为 `http://127.0.0.1:8789/mcp`，健康检查为 `/healthz`。Muse 从别处访问时，请按下面的部署方式加 HTTPS。

### 连接 Muse

1. 用 Caddy / Nginx / Cloudflare Tunnel / Tailscale 把 `127.0.0.1:8789` 暴露为 HTTPS，例如 `https://workbuddy.example.com/mcp`。
2. 在 Muse 对话中创建 **Custom Connector**：
   - Transport：Streamable HTTP
   - MCP URL：`https://workbuddy.example.com/mcp`
   - Auth：Bearer token（静态 token），在 Muse 的安全凭据卡片里填入 `muse-workbuddy token show` 的输出。不要把 token 发到聊天里。
3. 连接后先让 Muse 调用 `tools/list`，再调用 `workbuddy_info` 和 `workbuddy_accounts_list` 验证。

完整接入提示词和示例见 [docs/muse.md](docs/muse.md)。可安装为 Muse 技能的正文见 [skills/muse-workbuddy/SKILL.md](skills/muse-workbuddy/SKILL.md)。

## 能做什么

工具名都以 `workbuddy_` 开头，共 14 个（只读模式会移除签到、委派和账号删除三个）。工具参数和返回值见 [docs/tools.md](docs/tools.md)；接口和 token 刷新细节见 [docs/protocol.md](docs/protocol.md)。

### 账号管理

- 浏览器授权链接登录，支持国内版（`cn`）和国际版（`intl`）账号；可添加多个。
- 账号池写入 `~/.muse-workbuddy/accounts.json`，文件权限 `0600`。每次 API 调用前检查 access token 年龄并在需要时用 refresh token 轮换；所有刷新在跨进程文件锁内完成，避免多个进程同时轮换导致互相踢掉。
- 当前活跃账号 + 单次调用指定账号（`account` 参数）两种用法。
- `workbuddy_account_use` 只应在用户明确要求切换默认账号时调用。一次性任务请传 `account`。
- 支持从包含 `accessToken` / `refreshToken` 的 JSON 导入（CLI 命令），但 WorkBuddy 桌面端较新版本的 `$wbEncrypted` 加密信封无法解密；推荐始终用浏览器登录。

### 每日签到与状态确认

- 默认在 **北京时间 09:05** 对全部国内版账号自动签到；若失败或仍有未确认账号，在 **20:05** 再进行一次（每天最多两次）。配置项见下方。
- 签到前先查询当天状态；签到后再次查询 `checkin` 状态并查询积分包，写入 `~/.muse-workbuddy/checkin-ledger.json`。
- 业务码 `10001`/`1001`（今天已签到）和安全接口返回成功都会被视为已确认；每次结果记录 `confirmed` 和确认来源，不会把失败写成已签。
- 服务重启后如果当天还没成功，会在下一次允许的时间窗口补做；已经确认成功的账号当天不会再重复请求。
- **国际版没有每日签到接口**，会被标记为 `unsupported`，不会请求签到接口。
- 自动签到只在服务进程运行期间发生；如果把服务停掉，当天就不会执行。结果可通过 `workbuddy_status`（实时状态 + 当日账本）或 `muse-workbuddy status` 查看。没有主动推送 Muse 的功能。

关闭自动签到：把 `config.json` 的 `checkin.auto` 设为 `false`，或设置 `MUSE_WORKBUDDY_AUTO_CHECKIN=0` 后重启服务。手动签到仍可用 `workbuddy_checkin` / `muse-workbuddy checkin`。

### 账号切换

```text
Muse: 切换 WorkBuddy 活跃账号到「工作号」
  → workbuddy_accounts_list 找到账号 id
  → workbuddy_account_use(account=...)
  → 之后不传 account 的调用都会用这个账号

Muse: 用「海外号」跑这个任务（不改变默认账号）
  → workbuddy_delegate(task=..., account="海外号")
```

### WorkBuddy 作为子代理

`workbuddy_delegate` 提交自包含任务，返回 task id；随后用 `workbuddy_task_wait` 轮询到 `succeeded` / `failed` / `cancelled`。

**api 模式（默认）**

- 调用所选 WorkBuddy 账号的模型（`/v2/chat/completions`，SSE），在连接器内跑工具循环。
- 文件工具限制在任务工作区内，不跟随符号链接，拒绝写 `.git` 等元数据，并保护连接器和系统的凭据目录。
- 默认只有文件工具。要在 api 模式使用 shell：在 `config.json` 中把 `subagent.tools` 改为 `["files", "shell"]`，重启服务；然后在具体任务里传 `shell=true`。不传时 shell 仍关闭。
- 工作区：可以传 `allowed_workspace_roots` 中已存在的绝对路径；不传则使用 `workspace.default` 或创建一次性的 scratch 工作区。默认允许根是 `~/workspace`，需要修改时编辑配置。
- 子代理不能向调用方提问；任务要在 `task` 里写清输入、验收标准、约束和不许做的事。

**cli 模式**

- 在运行连接器的机器上调用 WorkBuddy Code CLI（默认自动查找 `codebuddy` 或 `cbc`，也可用 `subagent.cli.command` 指定绝对路径）。它使用自己的技能、模型和工具，不只是对话模型。
- 连接器会把当前所选账号的 access token 注入**子进程环境**（`CODEBUDDY_AUTH_TOKEN`，并设置 `CODEBUDDY_API_KEY_DISABLED=1` 与 `CODEBUDDY_INTERNET_ENVIRONMENT`），按账号切换；token 不出现在命令行参数或任务文本中。
- 需要先在主机安装并初始化 WorkBuddy Code CLI（`npm i -g @tencent-ai/codebuddy-code`，然后按官方文档登录/配置一次；`workbuddy_info` 会报告是否检测到命令）。
- CLI 模式会绕过连接器的文件工具沙箱：它以自己的权限在主机上读写/执行。**只在可信环境、可信任务里使用**，并尽量通过 `workspace` 限制工作目录。
- CLI 任务的默认超时是 20 分钟。WorkBuddy access token 可能被服务端提前退役，超长任务可能中途失败；失败后重新提交会重新取 token。需要超长自主任务时，优先考虑 api 模式（每次模型轮次都会刷新 token）。
- Docker 镜像不含 WorkBuddy Code CLI，因此容器里的 cli 模式默认不可用。

## 配置

首次运行 `init` / `serve` 会在 `~/.muse-workbuddy/config.json` 创建默认配置；用 `MUSE_WORKBUDDY_HOME` 可以换目录。修改 `server`、`checkin`、`subagent`、`workspace`、`limits` 后需重启服务。

```json
{
  "version": 1,
  "server": { "host": "127.0.0.1", "port": 8789 },
  "limits": {},
  "workspace": {
    "allowedRoots": ["~/workspace"],
    "denyPaths": [],
    "snapshot": true
  },
  "checkin": {
    "auto": true,
    "time": "09:05",
    "retryTime": "20:05",
    "concurrency": 2
  },
  "subagent": {
    "mode": "api",
    "model": "auto",
    "tools": ["files"],
    "systemPrompt": "",
    "cli": {
      "command": "auto",
      "args": [],
      "env": {},
      "timeoutSeconds": 1200,
      "skipPermissions": true,
      "resultFormat": "json"
    },
    "api": {
      "idleTimeoutMs": 120000,
      "maxOutputTokens": null,
      "reasoningEffort": null
    }
  }
}
```

- `checkin.time` / `retryTime` 使用 24 小时制，按 `Asia/Shanghai`（UTC+8）解释。`retryTime: null` 关闭补签，只自动运行一次。
- `subagent.tools` 只接受 `files`、`shell`；shell 必须显式加入配置并且每个任务还要传 `shell=true`。
- `subagent.api.maxOutputTokens` 传 `null` 表示不指定，让 WorkBuddy 用自身默认；`reasoningEffort` 可填模型支持的档位（如 `low` / `high` / `max`）。
- `workspace.allowedRoots` 里的目录必须存在才能作为显式工作区；不存在的根只影响显式路径，scratch 工作区仍可用。
- `limits` 控制任务并发、最大步骤、任务超时、文件工具大小限制等，默认值见 `src/config.mjs`。

常用环境变量：`MUSE_WORKBUDDY_HOME`、`MUSE_WORKBUDDY_TOKEN`（覆盖 token 文件）、`MUSE_WORKBUDDY_READ_ONLY=1`、`MUSE_WORKBUDDY_AUTO_CHECKIN=0`、`MUSE_WORKBUDDY_CHECKIN_TIME`、`MUSE_WORKBUDDY_SUBAGENT_MODE`、`MUSE_WORKBUDDY_MODEL`、`MUSE_WORKBUDDY_CLI_COMMAND`、`MUSE_WORKBUDDY_CLI_SKIP_PERMISSIONS=0`、`MUSE_WORKBUDDY_HOST`、`MUSE_WORKBUDDY_PORT`、`MUSE_WORKBUDDY_ALLOW_URL_TOKEN=1`、`MUSE_WORKBUDDY_LOG_LEVEL`。完整示例见 `deploy/muse-workbuddy.env.example`。

## 命令行

```text
muse-workbuddy init [--allowed-root DIR]... [--show-token]
muse-workbuddy login [--region cn|intl] [--label 名称] [--no-activate]
muse-workbuddy accounts list [--json]
muse-workbuddy accounts use <账号>
muse-workbuddy accounts remove <账号> --yes
muse-workbuddy accounts import --file <json> [--region cn|intl] [--label 名称] [--no-activate] [--verify]
muse-workbuddy status [--account 账号] [--all] [--json]
muse-workbuddy checkin [--account 账号] [--all] [--json]
muse-workbuddy token show|rotate
muse-workbuddy serve [--http|--stdio] [--host HOST] [--port PORT] [--read-only]
muse-workbuddy doctor
muse-workbuddy version
```

`--account` 可以传账号 id，也可以传唯一的 label 或昵称。`--json` 输出便于脚本处理。`serve --stdio` 适合其他本地 MCP 客户端；同一个 home 同时只能有一个 serve 进程（HTTP 或 stdio）。

## 部署

### systemd（推荐）

```bash
# 如果系统中还没有专用的 muse 用户：
sudo useradd --system --create-home --shell /usr/sbin/nologin muse

sudo install -d -o muse -g muse -m 700 /home/muse
sudo install -d /opt/muse-workbuddy
sudo cp -a . /opt/muse-workbuddy/
sudo chown -R muse:muse /opt/muse-workbuddy
sudo ln -sfn /opt/muse-workbuddy/bin/muse-workbuddy.mjs /usr/local/bin/muse-workbuddy
sudo -u muse -H muse-workbuddy init
sudo -u muse -H muse-workbuddy login
sudo install -m 0644 deploy/muse-workbuddy.service /etc/systemd/system/
sudo install -d /etc/muse-workbuddy
sudo cp deploy/muse-workbuddy.env.example /etc/muse-workbuddy/env
sudo systemctl enable --now muse-workbuddy
sudo systemctl status muse-workbuddy
```

`deploy/muse-workbuddy.service` 默认使用 `muse` 用户和 `/usr/bin/node`。如果你的 node 路径不同，改 `ExecStart`。服务运行在 `muse` 用户下时，`sudo -u muse -H muse-workbuddy token show` 看到的才是服务用户的 token/账号配置；以 root 运行命令看到的是 root 的 `~/.muse-workbuddy`。

如果要用 cli 子代理模式，systemd 服务进程的 PATH 可能不包含 npm 全局目录。请把 `subagent.cli.command` 设为可执行文件的绝对路径，或在 `/etc/muse-workbuddy/env` 中设置 `MUSE_WORKBUDDY_CLI_COMMAND`；仅在交互终端里能找到 `codebuddy` 不代表守护进程也能找到。

自动签到由服务进程内的调度器执行，所以服务必须保持运行。机器休眠或服务停止期间不会执行。

### Docker

```bash
cp deploy/muse-workbuddy.env.example deploy/muse-workbuddy.env
docker compose up -d --build
# 查看服务用户（容器内）的 token；也可以直接通过 MCP 的登录工具添加账号
docker compose exec connector node bin/muse-workbuddy.mjs token show
```

数据保存在 `muse-workbuddy-data` 卷的 `/data`。Docker 镜像不含 WorkBuddy Code CLI，因此 cli 子代理模式不可用；api 模式可用。容器内运行首次 `login` 时可以：

```bash
docker compose run --rm connector node bin/muse-workbuddy.mjs login
```

或者直接让 Muse 调用 `workbuddy_login_start`。

### HTTPS

```caddy
# deploy/Caddyfile 默认示例
workbuddy.example.com {
    reverse_proxy 127.0.0.1:8789
}
```

**不要把 8789 明文暴露到公网。** 使用 HTTPS 反向代理或隧道；Bearer token 用来保护 MCP 端点。MCP 服务默认拒绝带浏览器 `Origin` 头的请求，并检查协议头和 HTTP 方法。

### Windows

在 WorkBuddy 桌面所在的 Windows 电脑上也可以运行：

```powershell
node bin\muse-workbuddy.mjs init
node bin\muse-workbuddy.mjs login
node bin\muse-workbuddy.mjs serve --http
```

用 NSSM、Windows 计划任务或其他进程管理器让 `serve --http` 开机常驻。Muse 需要能通过 HTTPS 隧道访问它。`subagent.cli.command` 可以填 `codebuddy.cmd` 的完整路径；`.cmd` 通过 shell 执行。Windows 下 CLI 子进程的树形终止可能不如 POSIX 完整，长时间 CLI 任务建议改用 api 模式。

## 安全与隐私

- **凭证**：账号 access/refresh token 只保存在连接器主机的 `~/.muse-workbuddy/accounts.json`（`0600`）。Muse 只拿到连接器的 Bearer token，工具返回值不含 WorkBuddy token。
- **登录链接**：auth_url 含一次性登录 state，只应展示给账号本人，不要转发或粘贴到公共场所。
- **HTTP token**：`token` 文件权限 `0600`；也可以用 `MUSE_WORKBUDDY_TOKEN` 环境变量注入。`/mcp/<token>` URL 认证默认关闭，只在可信网络中通过 `MUSE_WORKBUDDY_ALLOW_URL_TOKEN=1` 启用。
- **只读模式**：`--read-only` 或 `MUSE_WORKBUDDY_READ_ONLY=1` 会移除 `workbuddy_checkin`、`workbuddy_delegate`、`workbuddy_account_remove`，并且不启动自动签到；账号登录/切换/列表/状态仍可用。
- **子代理**：api 模式的 shell 工具需要配置显式开启，而且每个任务显式 `shell=true`；文件工具不跟随符号链接并保护 `.git` 和凭据目录。cli 模式是真正的本机代理，拥有 CLI 所在用户的权限，不属于连接器的文件沙箱。
- **风控**：签到接口返回 `11140` 或明确的风控/账号受限信号时，连接器会停止重试并把它记为失败；不要反复重试。多账号自动化可能违反 WorkBuddy 条款。

## 故障排查

| 现象 | 处理 |
| --- | --- |
| 401 / 账号需要重新登录 | 运行 `muse-workbuddy login` 重新授权，或让 Muse 调用 `workbuddy_login_start`。旧 refresh token 可能已失效或被其他工具轮换。 |
| 账号显示不需要登录但接口失败 | 运行 `muse-workbuddy doctor`；它会实际查询每个账号的登录与积分状态。 |
| `integration` 说找不到 WorkBuddy CLI | 在主机安装 WorkBuddy Code CLI，或把 `subagent.cli.command` 指向可执行文件；不需要 cli 模式可以保持默认 api 模式。 |
| 登录链接打不开/过期 | 重新运行 `login` 或 `workbuddy_login_start`；链接约 5 分钟有效。 |
| 自动签到没跑 | 服务要一直运行；检查 `workbuddy_info` 的 `checkin.enabled`、`next_run_at`，以及 `workbuddy_status` 的账本。也可以用 `muse-workbuddy checkin` 手动补。 |
| `Another muse-workbuddy service process ... is using this home` | 同一个 home 已经有一个 serve 进程；使用它的 MCP 地址，或先停止它。 |
| 模型返回空 / 截断 | 换模型、提高 `subagent.api.maxOutputTokens`，或让 api 模式重试。WorkBuddy 部分模型偶发空回复属于上游行为。 |
| `11128` / 渠道拒绝 | 这是 WorkBuddy 网关对请求上下文的限制。连接器的系统提示已做最小化处理；仍出现时换模型或稍后再试。 |

## 测试

```bash
npm test              # 标准 Node 22 主机
# 一些嵌入式运行时不允许 --test 选项，可以逐个运行：
node test/config.test.mjs
node test/accounts.test.mjs
node test/checkin.test.mjs
node test/chat-subagent.test.mjs
node test/scheduler.test.mjs
node test/import.test.mjs
node test/mcp.test.mjs
node test/cli-login.test.mjs
```

测试使用 fake fetch / fake WorkBuddy CLI，不访问真实 WorkBuddy 账号，也不会消耗额度。

## 许可

MIT。第三方研究来源与代码适配说明见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。

## 已知问题（Known Issues）

- **签到可能通用失败**：账号显示已登录但签到接口仍可能返回通用失败，不要据此判断登录失效，也不要当天反复重试；先用 `doctor` 查登录与积分状态。
- **风控信号停重试**：返回 `11140` 或明确风控/账号受限时停止自动重试；多账号自动化可能触发服务条款/风控，风险自担。
- **登录链接短时有效**：登录链接约 5 分钟过期，打不开就重新运行 `login`。
- **`11128` 渠道拒绝**：网关对请求上下文的限制，换模型或稍后再试。
- **CLI 模式权限大**：CLI 任务绕过文件沙箱，只在可信环境/可信任务使用；超长任务可能因 token 退役中途失败，优先 api 模式。
