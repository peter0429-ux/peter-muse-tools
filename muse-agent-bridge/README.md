# Muse Agent Bridge

把 Meta Muse 接到你自己配置的第三方 agent 上的自托管 MCP / REST 桥。

Muse 可以通过标准的 MCP Streamable HTTP 连接器，把任务交给桥；由桥调用 **OpenAI 兼容 API、Anthropic、Gemini 或本机 CLI agent**（如 Claude Code、Codex CLI），等待完成后把最终结果、文件变更和用量交回 Muse。每个 provider 的 API Key 都由你在云电脑上配置，**不会出现在 Muse 的聊天记录里**。

> 这是非 Meta 官方项目，不模拟 Muse 登录、不调用非官方接口，也不保存 Muse 账号会话。它依赖 Muse 的 Custom Connector 能力；Muse 的自定义连接器入口仍在变化，详见 [docs/muse.md](docs/muse.md)。
>
> 当前版本：`0.1.0`。已经在本地/自托管环境测试了 MCP 协议、HTTP API 和多种 provider 适配器；尚未用真实 Muse 账号做端到端连接验证。

## 它能做什么

- **异步子代理**：`muse_delegate` 提交任务立即返回，`muse_task_wait` 轮询等待；支持并发队列、超时、取消。
- **任意数量的模型 provider**：每个 provider 可有独立的 base URL、模型 ID、API Key、请求头和超时；兼容 OpenAI Chat Completions 的服务都能接。
- **本地 CLI agent**：配置 `claude`、`codex` 或其他 CLI 命令后，把任务作为一次性子代理运行。
- **文件工具**：读、写、搜索、替换、删除文件；路径限制在工作区、不跟随符号链接，并保护 `.git` 和凭据目录。
- **可选 shell**：API provider 可配置 `shell` 工具；默认跟随 provider 配置，也可对单个任务关闭。
- **MCP 与 REST 双入口**：`POST /mcp` 为 Streamable HTTP MCP；同时提供 `/v1/*` 简单 REST 和 OpenAPI 文档，便于调试或接入其他客户端。
- **密钥隔离**：provider API Key 存在桥主机上（环境变量、`secrets.json` 或文件），Muse 只拿到桥的 Bearer token。
- **审计线索**：每个任务记录最终结果、用量、进度尾部、错误和变化文件；结果中的已知密钥会被脱敏。
- **零第三方运行时依赖**：Node.js 22+ 即可运行。没有 npm install 依赖这一步。

工具列表（MCP）：

| 工具 | 作用 |
| --- | --- |
| `muse_list_providers` | 列出 provider、是否 ready、可用工具，以及允许的工作区根目录 |
| `muse_delegate` | 提交子代理任务，返回 task id |
| `muse_task_wait` | 最多等待 25 秒，返回任务状态 |
| `muse_task_status` | 不等待，查看当前状态和结果 |
| `muse_task_list` | 列出最近任务 |
| `muse_task_cancel` | 请求取消任务 |

## 工作方式

```text
Muse（云电脑）
   │  HTTPS / Streamable HTTP MCP + Bearer token
   ▼
muse-agent-bridge（你的云电脑，Node 22+）
   ├─ OpenAI 兼容 API（可自定义 base URL / 任意 API Key）
   ├─ Anthropic API
   ├─ Gemini API
   └─ 本机 CLI agent（Claude Code / Codex CLI / 其他）
```

API provider 的工具循环由桥执行；CLI provider 的工具有 CLI agent 自己执行。两种任务的最终结果都会回到同一个 MCP 任务接口。

## 快速开始

要求 Node.js **22 或更新版本**。下面是单机快速验证步骤。

```bash
# 1. 进入项目目录（上传到云电脑后随意放置，例如 /opt/muse-agent-bridge）
cd /path/to/muse-agent-bridge

# 2. 安装 CLI（也可以直接用 node src/cli.mjs）
chmod +x bin/muse-agents.mjs
mkdir -p "$HOME/bin"
ln -sfn "$PWD/bin/muse-agents.mjs" "$HOME/bin/muse-agents"
export PATH="$HOME/bin:$PATH"
muse-agents version

# 3. 初始化配置、Bearer token 和目录
mkdir -p "$HOME/workspace"
muse-agents init --allowed-root "$HOME/workspace"

# 4. 保存一个 provider 的 API Key（尽量别放进 shell 历史）
muse-agents secrets set openai
# 在隐藏输入的提示里粘贴 Key

# 5. 添加 provider（把 YOUR_MODEL_ID 换成账号里可用的模型 ID）
muse-agents providers add openai --kind openai --model YOUR_MODEL_ID \
  --api-key-secret openai --set-default

# 6. 检查
muse-agents doctor
muse-agents providers list

# 7. 先不启动 HTTP 服务，直接跑一个任务验证 provider
muse-agents run --provider openai \
  "在临时工作区创建 hello.txt，内容为 hello from muse-agent-bridge，然后读取确认并汇报。"
```

`muse-agents run` 会同步等待任务结束，适合验证。它会占用该 bridge home 的管理锁，因此同一个 home 同时只能有一个 `serve` 或 `run` 在运行。要改用 HTTP，先结束 `run`（它本来会自己结束）。

接着启动 HTTP 服务：

```bash
muse-agents serve --http --host 127.0.0.1 --port 8787
```

另一个终端里：

```bash
curl -sS http://127.0.0.1:8787/healthz
muse-agents token show      # 这是 Muse 要填的 bridge token，不是 OpenAI Key
```

MCP 端点是 `http://127.0.0.1:8787/mcp`。本项目不走 OAuth；认证是 `Authorization: Bearer <token>`。

> `--api-key-env ENV` 也可以替代本地 secret。如果使用 systemd 或 Docker，环境变量必须配置在**服务进程**的环境里（如 `/etc/muse-agent-bridge/env` 或 `bridge.env`），而不只是你的 SSH shell 里。
>
> 要使用 OpenAI 兼容网关（DeepSeek、OpenRouter、本地 Ollama 等），加 `--base-url`；不使用 API Key 的本地端点也可以省略 key。完整字段和示例见 [docs/providers.md](docs/providers.md)。

### 换用 CLI agent

```bash
# 示例；先按 claude --help / codex exec --help 确认你安装的版本支持这些参数
muse-agents providers add claude-code --from-json examples/providers/claude-code.json
muse-agents providers list
```

如果 CLI 已经自行登录，可以删掉示例文件里的 `apiKey` 与对应的 `env` 条目，让 CLI 使用自己的凭据。示例文件中的参数可能随 CLI 版本变化；权限模式请按你的信任边界调整。不要把 `--dangerously-skip-permissions` 当作默认选项。

## 部署到云电脑

可以把本项目放在一台常在线的 Linux 云主机上，用 systemd 常驻，再通过 HTTPS 隧道暴露 `/mcp`。项目也提供 Dockerfile / docker-compose。

### systemd（推荐）

```bash
# 以 root 执行，路径可按需调整
sudo useradd --system --create-home --shell /usr/sbin/nologin muse
sudo install -d -o muse -g muse -m 700 /home/muse/workspace
sudo install -d /opt/muse-agent-bridge
sudo cp -a . /opt/muse-agent-bridge/
sudo chown -R muse:muse /opt/muse-agent-bridge

# 安装 CLI
sudo ln -sfn /opt/muse-agent-bridge/bin/muse-agents.mjs /usr/local/bin/muse-agents
sudo chmod +x /opt/muse-agent-bridge/bin/muse-agents.mjs

# 以服务用户初始化（配置在 /home/muse/.muse-agent-bridge）
sudo -u muse -H muse-agents init --allowed-root /home/muse/workspace
sudo -u muse -H muse-agents secrets set openai
sudo -u muse -H muse-agents providers add openai --kind openai \
  --model YOUR_MODEL_ID --api-key-secret openai --set-default

# 检查
sudo -u muse -H muse-agents doctor

# 安装并启动 systemd 服务
sudo install -m 0644 deploy/muse-agent-bridge.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now muse-agent-bridge
sudo systemctl status muse-agent-bridge
sudo journalctl -u muse-agent-bridge -f
```

unit 文件默认使用 `/usr/bin/node`；如果 `node` 在别处，修改 `ExecStart`。服务没有设置 `MUSE_AGENTS_HOME`，因此使用服务用户的 `~/.muse-agent-bridge`，所以 root 执行 `muse-agents` 看到的是 root 的配置——**操作服务用户的配置时加 `sudo -u muse -H`**。

systemd 环境变量（可选）放在 `/etc/muse-agent-bridge/env`，例如：

```dotenv
OPENAI_API_KEY=...
ANTHROPIC_API_KEY=...
MUSE_AGENTS_LOG_LEVEL=info
```

如果 provider 的 `apiKey` 用 `{ "env": "OPENAI_API_KEY" }`，变量必须在服务进程环境中；用 `{ "secret": "openai" }` 则不需要环境文件。

### HTTPS 入口

Muse 需要能访问一个 HTTPS MCP 地址，除非桥和 Muse runtime 在同一台机器且 Muse 能访问 loopback。**不要把 8787 直接以明文暴露到公网**；终止 TLS 后再反向代理到 `127.0.0.1:8787`。

- Cloudflare Tunnel：用命名隧道或临时隧道指向 `http://127.0.0.1:8787`。
- Tailscale：用 `tailscale serve` / `tailscale funnel`（按你的 Tailnet 和入口需求选择）。
- Caddy：参考 [deploy/Caddyfile](deploy/Caddyfile)，改域名后由 Caddy 自动签发证书并反代。

验证：

```bash
curl -sS https://bridge.example.com/healthz
```

健康检查不需要 token；其余路径都需要 Bearer token。

### Docker

```bash
mkdir -p data workspace
cp deploy/bridge.env.example bridge.env   # 然后按需填写环境变量（可选）
sudo chown -R 1000:1000 data workspace    # 镜像默认以 node 用户(UID 1000)运行

docker compose build
docker compose run --rm bridge init --allowed-root /workspace
docker compose run --rm bridge providers add openai --kind openai \
  --model YOUR_MODEL_ID --api-key-env OPENAI_API_KEY --set-default
docker compose up -d
docker compose exec bridge node src/cli.mjs token show
```

Compose 只绑定 `127.0.0.1:8787`，仍建议把 HTTPS 隧道/反向代理放在前面。容器内 `/workspace` 是挂载卷；如果要处理宿主机项目，把项目目录额外挂载为数据卷，并把其容器内路径加入 `workspace.allowedRoots`。容器没有预装 Claude Code / Codex CLI；需要自定义镜像安装它们。上面的 provider 示例用 `api-key-env`，所以要在 `bridge.env` 里设置 `OPENAI_API_KEY`（容器不会继承宿主机 shell 变量）；也可以改用 `secrets set` + `--api-key-secret`。

### 如果目标就是 Muse 自己的云电脑

如果你有那台云电脑的终端/SSH 访问方式，同样可以按上面的步骤安装 Node 22+ 并运行本项目。能让 Muse 访问的 MCP URL 取决于那台机器的网络和 Muse 自定义连接器的可达性：能访问同机端口时可尝试 `http://127.0.0.1:8787/mcp`，否则仍需 HTTPS 入口。无论装在哪里，provider API Key 都只留在桥所在机器上。

## 接入 Muse

推荐方式：在 Muse 对话中让它创建一个 **Custom Connector**，然后保存为可复用技能。Muse 会询问传输方式和认证；选择 Streamable HTTP，认证用 Bearer token，并在它的安全凭据卡片里填入 `muse-agents token show` 的输出。

可以直接把下面这段改好 URL 后发给 Muse（不要把 token 写进去）：

```text
请为我把一个 MCP 服务接入为 Muse 的自定义连接器（Custom Connector），成功后保存成可复用技能。

名称：muse-subagents
传输：Streamable HTTP
MCP URL：https://bridge.example.com/mcp
认证：Bearer token（静态 token）。需要凭据时请弹出安全凭据输入卡片，我会在卡片里填写。
请不要在对话中向我索要 token，也不要把 token 写进聊天、文件或日志。

连接后请先调用 tools/list，再调用 muse_list_providers 验证连通性。
如果连接成功，请保存使用方法：需要子代理时先 muse_list_providers，再 muse_delegate，
然后用 muse_task_wait 循环等待终态；需要修改已有项目时从返回的 allowed_workspace_roots 里选绝对路径传 workspace。
不要把任务文本里放入 API Key 等机密。
```

之后可以这样说话：

```text
请用子代理研究这个问题，把最终结论和来源给我。
```

或者：

```text
让 claude-code 子代理在这个项目里修复失败的测试，完成后汇报修改文件和验证结果。
```

接入细节、Muse Code 配置、故障排查见 [docs/muse.md](docs/muse.md)，可安装的技能正文见 [skills/muse-subagents/SKILL.md](skills/muse-subagents/SKILL.md)。

> Muse 的 Custom Connector 入口和账号开放程度会变化。如果某个账号只提供 OAuth 登录，而对话方式也无法使用静态 Bearer，这套静态 token 认证就不能直接接入该入口；本项目不实现 OAuth。Muse Code 等支持 Bearer 请求头的 MCP 客户端不受此限制。

## 配置 provider 与 API Key

优先使用 `muse-agents secrets set NAME`（管道或隐藏输入）把 key 放在 `secrets.json`，然后用 `--api-key-secret NAME`。`secrets.json` 权限会被写成 `0600`。也可以用：

- `--api-key-env ENV`：从桥进程环境变量读取；适合 systemd / Docker。
- `--api-key-file FILE`：从文件读取；适合 Docker/Kubernetes secrets 或 `/run/secrets/...`。
- 直接编辑 `config.json` 的 `apiKey` 引用。

配置在 provider 中的 API Key 不会作为任务输入，也不会返回给 Muse；桥会对任务记录和错误中出现的已知密钥值脱敏。不要把 key 写进任务文本。`MUSE_AGENTS_TOKEN`（桥的 HTTP token）与 provider API Key 是两套独立的凭据。

示例（这里只是示例，模型 ID 以你控制台里实际可用为准）：

```bash
# OpenAI 兼容远程网关
muse-agents providers add openrouter --kind openai \
  --model YOUR_PROVIDER/YOUR_MODEL \
  --base-url https://openrouter.ai/api/v1 --api-key-secret openrouter

# 本地 no-key 端点（Ollama 等）
muse-agents providers add ollama --kind openai --model YOUR_LOCAL_MODEL \
  --base-url http://127.0.0.1:11434/v1

# Anthropic 原生 adapter
muse-agents providers add anthropic --kind anthropic --model YOUR_MODEL_ID \
  --api-key-env ANTHROPIC_API_KEY

# 任意 provider JSON（包括 CLI）
muse-agents providers add --from-json examples/providers/claude-code.json
```

完整字段、custom headers、CLI agent 的 stdin/JSON/JSONL 解析、`shell` 权限和工作区设置见 [docs/providers.md](docs/providers.md)。

### 允许的工作目录

`workspace.allowedRoots` 决定子代理能碰哪些目录。`muse-agents init --allowed-root DIR` 可以重复多次。默认根目录是 `~/workspace`。子代理要改已有项目时，Muse 会在 `muse_delegate` 的 `workspace` 参数里传一个位于 allowed roots 内、已存在的绝对路径；不传则使用 `workspace.default`（如果配置了）或自动创建的 scratch 目录。

`muse_list_providers` 会返回 `bridge.allowed_workspace_roots` 和 `bridge.default_workspace`，所以 Muse 可以自己发现要传哪个路径。

修改 `config.json` 的 `workspace.allowedRoots`、`workspace.default` 或其他设置后，需要重启 bridge。没有 CLI 子代理在跑时，也可以直接编辑 `~/.muse-agent-bridge/config.json`。

## HTTP / REST 入口

除 `/healthz` 外所有请求都要 `Authorization: Bearer <token>`：

| 路径 | 方法 | 说明 |
| --- | --- | --- |
| `/healthz` | GET | 不需要认证的健康检查 |
| `/mcp` | POST | MCP Streamable HTTP（JSON-RPC 2.0，单条或批量） |
| `/v1/tasks` | GET / POST | 列出或创建任务 |
| `/v1/tasks/:id` | GET | 查询任务，可带 `?wait_seconds=…` 长轮询（最多 25 秒） |
| `/v1/tasks/:id/cancel` | POST | 请求取消 |
| `/v1/providers` | GET | provider 摘要 |
| `/openapi.json` | GET | OpenAPI 3.0 文档（需要 Bearer） |

REST 成功响应包在 `{ "ok": true, ... }`；错误使用 `{ "ok": false, "error": { "message", "code" } }`。MCP 的 `tools/call` 即使任务本身失败，也返回工具结果，任务失败信息在 `task.status` 和 `task.error` 中，而工具参数错误或未知工具才是 MCP 级错误。

curl 快速验证 MCP 工具列表（正式 MCP 客户端会先发送 `initialize`；本示例为简短直接调用 `tools/list`）：

```bash
TOKEN="$(muse-agents token show)"
curl -sS http://127.0.0.1:8787/mcp \
  -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' \
  -H 'Accept: application/json, text/event-stream' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{}}'
```

MCP 客户端会发送 `initialize` 握手；服务端支持协议版本 `2025-06-18`、`2025-03-26` 和 `2024-11-05`，并对 `GET /mcp` 返回 405（不提供 SSE 流），POST 返回 JSON 响应。这符合 Streamable HTTP 的可选行为。服务端不使用会话 id。

## 安全模型与限制

- **子代理是可信边界**：API provider 的 `files` 工具限制在工作区、不跟随符号链接，并默认拒绝 `.ssh`、`.aws`、`.gnupg`、`.kube`、`.docker`、cloud 配置、`.netrc`、`.npmrc`、`.pypirc`、`.git-credentials` 以及 bridge 自身的配置/密钥/任务目录。写入 `.git` 被拒绝。**但 `shell` 工具不是操作系统沙箱**，它可以访问服务账号可访问的任何文件并联网。CLI agent 同样如此。只给你信任的 provider 开 `shell`，最好在一次性低权限账号或容器里运行。
- **API provider 的 `shell` 默认开启**（如果该 provider 配置了 `shell` 工具）。做只读/研究任务时可传 `shell: false`；不用 shell 的 provider 不受影响。
- **工具会拒绝路径穿越和符号链接逃逸**，但没有对 shell/CLI 的命令做沙箱。不要把 `workspace.allowedRoots` 设为 `/` 或整个 home，除非你明确接受这个风险。
- **API Key 存储在桥主机上**（`secrets.json` 0600、环境变量或你指定的文件）；任何能读这些文件/环境的主体都能拿到 key。使用专用 key、最低权限和消费限额。
- **提示注入**：子代理会读文件内容；文件里的恶意指令可能影响子代理。它不应看到 API Key，但仍可能被诱导把工作区内容发送给第三方模型。不要把不可信内容和敏感数据混在一起交给子代理。
- **第三方 agent 的数据流**：任务文本、工具读取到的文件内容和最终结果会发送到你配置的模型/agent 服务。请遵守对应服务的隐私政策、使用条款和数据保留设置。
- **Muse Custom Connector 未被 Meta 审核**。本项目也不与 Meta 关联；连接器行为、账号能力和 API 可能变化。
- **一个 bridge home 只能有一个管理器**（`serve` 或 `run`）。`serve --http` 和 `serve --stdio` 不能同时运行；锁文件在 `<bridge home>/bridge.lock`，异常退出后会通过 pid 检测清理。
- **每个任务是独立会话**：不能继续同一个子代理会话；需要后续工作时提交新任务并附上必要上下文。
- **没有流式进度推送**：通过 `muse_task_wait` 轮询；每次最多 25 秒。
- **不支持 OpenAI Responses API**，也不支持任意自定义 agent HTTP 协议；可用 OpenAI Chat Completions 兼容端点，或把 agent 包成 CLI/自行添加适配器。
- **不实现 Muse OAuth**；静态 Bearer token 是唯一认证方式。
- **scratch 工作区不会自动清理**；任务记录会按 `limits.maxStoredTasks` 修剪。
- **结果可能被截断**：`limits.maxResultChars`、`limits.maxToolOutputChars`、`maxSteps` 等限制会生效，并在相应位置标记。
- **CLI 示例的参数会随 CLI 版本变化**；`claude`、`codex` 的权限与非交互模式需要自己按版本确认。

## 测试

在没有外部依赖的普通 Node 22+ 环境中：

```bash
node --test
```

测试覆盖配置/密钥引用、路径安全、文件工具、工具循环、OpenAI 兼容/Anthropic/Gemini 适配器（用本地 mock HTTP 服务）、CLI 输出解析、任务队列/取消/恢复、MCP 的 HTTP/stdio 传输、REST API、CLI 命令和锁。当前仓库有 39 个测试。

测试中的 CLI/shell 路径用注入的 process runner 验证参数构造、环境过滤和解析逻辑，不实际启动外部进程。部署到普通 Node 主机后，请用 `muse-agents doctor` 做进程能力探测，并用一个真实 CLI/API provider 做一次冒烟测试。

## 项目结构

```text
bin/                        CLI 入口
src/cli.mjs                 子命令：init / providers / secrets / token / serve / run / tasks / doctor
src/config.mjs              配置、路径和 provider 校验
src/secrets.mjs             密钥引用与模板解析
src/providers/              OpenAI/Anthropic/Gemini/CLI 适配器
src/agent/                  任务文件工具、快照、工作区、任务管理和存储
src/mcp/                    MCP 协议、HTTP/stdio、REST 和 OpenAPI
src/runtime/                 子进程、bridge 锁
docs/                       接入 Muse、provider 配置说明
skills/muse-subagents/      Muse 可用的技能正文
deploy/                     systemd、环境变量示例、Caddyfile
examples/providers/         provider JSON 示例
```

## 许可

MIT。见 [LICENSE](LICENSE)。

## 已知问题（Known Issues）

- **锁文件 PID 复用（已修复）**：旧版在进程死后锁未释放、PID 被无关进程复用时可能误判锁被占用；本次更新在 Linux 上校验 `/proc/<pid>/cmdline` 确认是 bridge 本身才算持锁。非 Linux 无 `/proc` 时保持保守判定。
- **不支持 OAuth / Responses API**：静态 Bearer 认证，不支持 OpenAI Responses API 与任意自定义 agent HTTP 协议；可用 Chat Completions 兼容端点或 CLI 包装。
- **shell 不是沙箱**：`shell` 工具与 CLI agent 可访问服务账号可达文件并联网，只给可信 provider 开，最好低权限/容器运行。
- **结果可能截断**：`maxResultChars`/`maxToolOutputChars`/`maxSteps` 等限制会生效并在相应位置标记。
- **外部 provider 额度**：免费额度用完会返回 429/403（如每日 neurons 上限），需等重置或换 provider，不要反复重试。
