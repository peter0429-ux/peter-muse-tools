# Muse 网易云连接器（muse-netease）

让 Muse 在云电脑上管理你的网易云音乐账号：扫码登录一次后，搜索歌曲、查看歌单、管理“我喜欢的音乐”、新建/改名/删除歌单、增删歌单歌曲、关注歌手、每日签到等，全部通过网易云音乐接口完成，**运行时不使用浏览器**。

> 这是非官方项目，与网易公司、Meta 均无关联。项目使用社区发现的网页版 / PC 客户端接口；接口和返回结构可能变化，不保证长期可用。不要用它做批量刷量、抓取或违反网易云音乐条款的操作。

## 为什么符合“不用浏览器”

```text
Muse（云电脑或远程客户端）
   │  MCP Streamable HTTP + Bearer token
   ▼
muse-netease（你的云电脑）
   ├─ 网易云音乐登录 Cookie（扫码或导入一次）
   └─ 网易云音乐接口
        ├─ music.163.com / weapi
        └─ interfacepc.music.163.com / eapi
```

- 登录：用网易云音乐 App 扫二维码；不需要打开浏览器。也可以把已有的 `MUSIC_U` Cookie 通过命令行一次性导入。
- 管理：登录状态保存在本机，之后所有操作都走接口。Muse 不会看到你的 Cookie。
- 适合 Linux / macOS 云电脑，也可 Docker 部署。需要 Node.js 22+，**无第三方运行时依赖，也不需要 `npm install`**。

## 能做什么

共 29 个 MCP 工具，覆盖：

- 搜索歌曲 / 专辑 / 歌手 / 歌单 / 用户 / 歌词 / 播客，查歌曲、歌词、专辑、歌手、歌单、排行榜、评论、相似歌曲、精品歌单。
- 查看登录账号、用户主页、歌单、我喜欢的音乐、每日推荐、推荐歌单、听歌排行、最近播放、关注歌手。
- 修改账号：喜欢 / 取消喜欢、新建歌单、修改歌单名称和简介、删除歌单、歌单增删歌曲、关注 / 取消关注歌手、每日签到。
- 扫码登录：`netease_login_qr_start` → 用户用 App 扫码确认 → `netease_login_qr_check`；`netease_login_status`、`netease_logout`。
- 删除歌单必须显式 `confirm=true`；可设置只读模式禁用所有账号写入。

完整工具清单和参数见 [docs/tools.md](docs/tools.md)。

## 快速开始

要求 Node.js **22 或更新版本**。下面是云电脑上的单机用法：

```bash
# 1. 解压后进入目录，例如 /opt/muse-netease
cd /opt/muse-netease
chmod +x bin/muse-netease.mjs

# 2. 可选：把它链接到 PATH
sudo ln -sfn "$PWD/bin/muse-netease.mjs" /usr/local/bin/muse-netease

# 3. 初始化配置和访问令牌
muse-netease init

# 4. 用网易云音乐 App 扫码登录一次
muse-netease login

# 5. 检查
muse-netease doctor
muse-netease status

# 6. 启动 MCP 服务（默认监听 127.0.0.1:8788）
muse-netease serve --http
```

`serve --http` 启动后会打印：

- MCP 地址：`http://127.0.0.1:8788/mcp`
- 健康检查：`http://127.0.0.1:8788/healthz`
- 访问令牌：在本机运行 `muse-netease token show` 获取；不要把它发到聊天里。

如果 Muse 和连接器在同一台云电脑上，并且 Muse 能访问 loopback，可以直接使用 `http://127.0.0.1:8788/mcp`。否则请通过 HTTPS 反向代理 / 隧道暴露 `8788`，详见下面的部署部分。

`serve --stdio` 可用于本地 Muse Code 或其他 stdio MCP 客户端。

> 重要：连接器不会自动读取浏览器里现成的登录状态。你已有的音乐登录态不能直接共享给它。请二选一：
> 1. **扫码登录（推荐）**：`muse-netease login`，或让 Muse 调用 `netease_login_qr_start`。
> 2. **Cookie 导入（扫码被风控时）**：按下面“Cookie 登录”的步骤，把 `MUSIC_U` 导入一次。导入后同样不再需要浏览器。

登录状态保存在 `~/.muse-netease/cookie.json`（权限 0600）。登录期间可以启动或重启服务；在服务运行时用 `muse-netease login` 重新登录，服务也会在下次请求时发现 Cookie 文件已更新，无需重启。

## 在 Muse 中接入

详见 [docs/muse.md](docs/muse.md)。简版：

1. 在云电脑上启动 HTTP 服务，并通过 HTTPS 代理/隧道让 Muse 能访问 `/mcp`。
2. 在 Muse 对话里创建自定义连接器（Custom Connector）：
   - 名称：`muse-netease`
   - 传输：Streamable HTTP
   - MCP URL：`https://你的域名/mcp`
   - 认证：Bearer token（静态 token），在 Muse 的安全凭据输入框里填 `muse-netease token show` 的输出
3. 连接后先让 Muse 调用 `tools/list` 和 `netease_login_status`。
4. 可以从 [`skills/muse-netease/SKILL.md`](skills/muse-netease/SKILL.md) 复制工作流，让 Muse 保存为可复用技能。

如果 Muse 只接受 URL、没有 Bearer 认证入口，可以在**只对可信网络开放**的前提下设置 `MUSE_NETEASE_ALLOW_URL_TOKEN=1`，然后使用 `https://你的域名/mcp/<token>`。这个 URL 本身就等于账号写入权限，不建议、也不要在日志里留下它。

静态 Bearer 认证不支持 OAuth。如果某个 Muse 入口只允许 OAuth，这个连接器无法直接接上；可在支持自定义请求头的 Muse Code / 其他 MCP 客户端中使用。

## 登录与会话

### 扫码登录

命令行：

```bash
muse-netease login
```

终端会显示二维码（同时生成 `~/.muse-netease/login-qr.png`），用网易云音乐 App 扫码并确认即可。`--timeout 120` 可调整等待秒数（10–600）。

Muse 里：调用 `netease_login_qr_start`，把二维码图片展示给用户；用户扫码确认后，再调用 `netease_login_qr_check`，传回 `login_key`。单次可等待最多 50 秒，可以多次调用直到成功。

- 登录成功后，账号信息写入 `~/.muse-netease/cookie.json`。
- 二维码约 5 分钟过期。命令或工具会返回 `expired` / `blocked` 等状态。
- 若返回 `blocked`（网易云接口风控码 8821），改用 Cookie 登录。

### Cookie 登录（风控时的备用方式）

仅需一次。在已登录的浏览器打开 `music.163.com`，开发者工具 → Application/存储 → Cookies → `https://music.163.com` → 复制 `MUSIC_U` 的值。然后在云电脑上运行：

```bash
muse-netease import-cookie
# 隐藏提示里粘贴 MUSIC_U 的值，或完整的 "MUSIC_U=...; __csrf=..." 字符串
```

也可以从文件读入：

```bash
muse-netease import-cookie --file /安全路径/cookie.txt
```

导入时会先请求网易云账号接口校验。无效的 Cookie 不会覆盖现有登录文件。不要把 Cookie 写进命令历史或交给 Muse；也不要提交到 Git。

也可以直接配置环境变量：

```dotenv
MUSE_NETEASE_COOKIE=MUSIC_U=...
# 兼容别名 NETEASE_COOKIE=...
```

优先级：环境变量 > `~/.muse-netease/cookie.json`。环境变量适合 systemd / Docker 的密钥注入；**环境变量会覆盖扫码或导入的 Cookie**，如果以后想换账号，记得先移除 / 更新它。设置 `MUSE_NETEASE_COOKIE` 后，重启服务仍会使用它。

### 会话有效期与多账号

- `MUSIC_U` 一般几周到几个月有效。过期后工具会提示“需要登录”或“登录已失效”，重新 `login` 即可。
- 一个连接器实例只对应一个网易云账号。要同时管理多个账号，请复制项目，使用不同的 `MUSE_NETEASE_HOME`、端口和 token 运行多个服务。
- `muse-netease logout` / `netease_logout` 只删除本连接器保存的登录状态，不会把账号从手机或其他设备上踢下线。
- `import-cookie` 目前只接受单行 Cookie 文本，不读取浏览器配置目录，也不会自动查找其他应用会话。

## 与 muse-agent-bridge 的关系

两个项目是独立服务，不合并、不互相依赖：

- [muse-agent-bridge](../muse-agent-bridge/) 负责把任务委派给第三方子代理或模型。
- 本项目的连接器负责直接管理网易云账号，不调用任何模型 provider，也不保存 API Key。

它们可以装在同一台云电脑、使用同一个系统用户，各自作为 Muse 的独立自定义连接器接入即可。默认端口分别为 8787 和 8788，token 和配置目录也各自独立。只装这一个连接器也能工作，不需要先装 bridge。

## 部署到云电脑

### systemd（推荐）

假设使用独立系统用户 `muse`，程序和配置放在 `/opt/muse-netease`：

```bash
# 1. 准备用户和目录
sudo useradd --system --create-home --shell /usr/sbin/nologin muse   # 已存在可跳过
sudo install -d -o muse -g muse -m 700 /home/muse

# 2. 放程序并安装命令
sudo install -d /opt/muse-netease
sudo cp -a . /opt/muse-netease/
sudo chown -R muse:muse /opt/muse-netease
sudo ln -sfn /opt/muse-netease/bin/muse-netease.mjs /usr/local/bin/muse-netease
sudo chmod +x /opt/muse-netease/bin/muse-netease.mjs

# 3. 以服务用户初始化
sudo -u muse -H muse-netease init

# 4. 以服务用户登录（需要能看到二维码）
sudo -u muse -H muse-netease login

# 5. 安装服务
sudo install -m 0644 deploy/muse-netease.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now muse-netease
systemctl status muse-netease
journalctl -u muse-netease -f
```

服务文件默认使用 `/usr/bin/node`；如果 Node 在其他位置，请修改 `ExecStart`。服务监听 `127.0.0.1:8788`。

如果已经按 `muse-agent-bridge` 的说明创建过 `muse` 用户，可以直接复用；两个服务端口不同（bridge 默认 `8787`，本工具默认 `8788`），互不冲突。Token 和 Cookie 文件也分开存放。用户配置目录是 `/home/muse/.muse-netease`，HTTP token 文件为 `/home/muse/.muse-netease/token`。

可选环境文件 `/etc/muse-netease/env`，示例见 [`deploy/muse-netease.env.example`](deploy/muse-netease.env.example)：

```dotenv
# 可选：不设置时使用 init 生成的 token 文件
# MUSE_NETEASE_TOKEN=
# 只读模式
# MUSE_NETEASE_READ_ONLY=1
# 可选：给只接受 URL 的 MCP 客户端用，默认关闭
# MUSE_NETEASE_ALLOW_URL_TOKEN=0
```

启动后，把 `muse-netease token show` 的输出填进 Muse 的安全凭据输入框。服务以 `muse` 用户运行时，必须用 `sudo -u muse -H muse-netease token show` 检查服务用户的 token；以 root 运行命令看到的是 root 的配置目录。token 在服务重启后才会换成新值（如果执行了 `token rotate`）。

### HTTPS 入口

Muse 需要能访问 HTTPS 入口，除非它和连接器在同一台电脑且能访问 loopback。**不要把 8788 明文暴露到公网**；先用 Caddy / Nginx / Cloudflare Tunnel / Tailscale 终止 TLS，再反代到 `http://127.0.0.1:8788`。

Caddy 示例见 [`deploy/Caddyfile`](deploy/Caddyfile)：

```bash
# 修改域名后
caddy run --config deploy/Caddyfile
```

如果用 Cloudflare Tunnel：

```bash
cloudflared tunnel --url http://127.0.0.1:8788
# 会得到一个临时 HTTPS 域名；生产环境建议使用命名隧道
```

验证：

```bash
curl -sS https://你的域名/healthz
```

### Docker

镜像以非 root 用户 `node`（UID 1000）运行，数据卷是 `/data`：

```bash
mkdir -p data
sudo chown -R 1000:1000 data

docker compose build
docker compose run --rm connector init
docker compose run --rm connector login     # 如无 TTY，改用 Muse 的扫码工具
docker compose up -d
docker compose exec connector node bin/muse-netease.mjs token show
```

Docker Compose 默认把端口映射到 `127.0.0.1:8788`。要保持登录状态，必须保留 `./data` 卷；容器重建后 Cookie 不会丢。`docker compose exec` 里运行命令时要加 `node bin/muse-netease.mjs`，因为镜像入口不是 shell。

## MCP 协议兼容性

- **2026-07-28（current）**：支持无状态模式、`server/discover`、每个请求的 `_meta`、`MCP-Protocol-Version` / `Mcp-Method` / `Mcp-Name` 请求头校验、`resultType`、工具列表缓存提示；未知方法按规范返回 HTTP 404。
- **2025-11-25 / 2025-06-18 / 2025-03-26 / 2024-11-05**：支持传统 `initialize` 握手。
- 响应使用 `application/json`，不提供 SSE 流；规范客户端都能接受 JSON 响应。
- 不支持 OAuth、resources/prompts、sampling/elicitation、tasks 和旧 HTTP+SSE 传输。
- 出于 DNS rebinding 防护，带 `Origin` 请求头的浏览器请求会返回 403。Muse 这类由服务端/CLI 发起的 MCP 客户端通常不带 Origin；如果要用浏览器调试工具直接连接，需要自行在前面加代理转发并移除 Origin，或加上 CORS 支持（本项目未提供）。

官方 MCP SDK 2.x 的自动协商会先调用 `server/discover`；本项目按该流程实现了现代协议，旧版客户端则继续走 `initialize`。不过本项目并未在你的 Muse 账号里做过真实端到端连接验证。

## 安全模型

- **网易云 Cookie 等价于账号权限**：Cookie 文件权限为 0600，位于本机用户目录。能读取它的人可以操作账号。不要把 Cookie 放进聊天、任务文本、日志或仓库。
- **Muse 只拿到连接器 token**：Muse 使用 `Authorization: Bearer <token>` 访问连接器；Cookie 始终留在云电脑上。token 文件权限 0600。
- **HTTPS 必须由反向代理 / 隧道提供**。MCP 服务默认只监听 `127.0.0.1`，自身不提供 TLS。绑定到非 loopback 地址时，启动日志会提醒。
- **只读模式**：`--read-only` 或 `MUSE_NETEASE_READ_ONLY=1` 会禁用所有写账号的工具（喜欢、建歌单、改名、删除、增删歌曲、关注歌手、签到）。登录/查询仍可用。该开关不会撤销已经持有 token 的读取权限。
- **删除确认**：`netease_delete_playlist` 要求 `confirm=true`，工具说明也会要求 Muse 先向用户确认。不要给不可信模型写入权限。
- **URL token 默认关闭**：只有显式设置 `MUSE_NETEASE_ALLOW_URL_TOKEN=1` 才接受 `/mcp/<token>`。token 放在 URL 里容易进入反向代理访问日志，默认建议使用请求头。
- **审计**：工具不记录 Cookie 或 token，也不把请求参数写入日志。需要自己审计时可在外层反向代理 / MCP 客户端打点。
- **不要把 `MUSE_NETEASE_HOME` 放到共享目录**，也不要把整个配置目录暴露给其他用户。

MCP 接口没有 OAuth、多用户和多租户隔离；这是一个单用户、自托管的个人连接器。不要把同一个实例公开给不受信任的用户。

## 稳定性与已知边界

- 使用的是网易云音乐网页版 / PC 客户端同款接口，不是官方开放平台 API。网易可能随时调整风控、加密或接口路径。
- 部分海外 IP 会被网易云返回加密数据，连接器会尝试切换 weapi / eapi；若仍失败，需要让云电脑处于网易云能正常访问的网络环境。
- 写接口（收藏、建歌单、改名、删除、增删歌曲、关注、签到）没有被网易云官方文档保证。项目已通过模拟网易云服务端的自动化测试验证参数、错误处理和重试；开发时也用真实接口验证过搜索、二维码生成、排行榜、歌词、评论、专辑/歌手/歌单等只读流程。**写操作需要用你自己的账号首次实测**，建议先建一个测试歌单试一次。
- 没有播放控制、音频下载、评论发送、账号资料修改、云盘上传/删除、歌单收藏/取消收藏等工具。当前重点是账号和歌单管理。
- 单实例只支持一个登录账号；不实现 OAuth。这里只提供工具能力，不实现 resources/prompts、sampling、elicitation、tasks 等 MCP 功能。
- `netease_update_playlist_tracks` 基于社区已知的 `/api/playlist/manipulate/tracks` 行为，遇到网易云返回的 512 会沿用社区做法重试一次；不要一次提交过大的列表。
- API 返回的歌曲可能因版权下架标记 `unavailable: true`，这不等于操作失败。

## 验证与开发

```bash
node --test
```

测试使用本地假网易云服务，覆盖：

- weapi / eapi 加密与请求签名
- Cookie 解析、持久化和文件热重载
- 登录二维码 key 获取、801/802/803/8821 状态、Cookie 落盘
- 29 个工具的列表、参数校验、主要读写路径和错误处理
- MCP over HTTP 的初始化、2026-07-28 `server/discover` 与无状态调用、请求头校验、工具列表/调用、批量请求、Origin 防护、401/404/405 和 URL token 开关

当前测试不包含真实网络；真实网易云接口需要你的账号才能做端到端验证。

项目结构：

```text
bin/                  CLI 入口
src/cli.mjs           init / login / import-cookie / status / serve / doctor
src/netease/          网易云加密、客户端、Cookie、二维码、格式化
src/mcp/              MCP JSON-RPC、stdio、HTTP 和工具定义
vendor/               内置的 MIT 二维码生成器
deploy/               systemd、Caddy、Docker 和环境变量示例
docs/                 Muse 接入、工具参考
skills/               Muse 可用技能
test/                 无外部依赖的自动化测试
```

## 许可与致谢

代码以 MIT 许可发布，见 [LICENSE](LICENSE)。请求加密、部分工具实现和接口知识参考 / 改编自 MIT 许可的 [netease-music-mcp](https://github.com/a2tem1sia/netease-music-mcp) 和 [NeteaseCloudMusicApi](https://github.com/Binaryify/NeteaseCloudMusicApi)；二维码编码器来自 [qrcode-generator](https://github.com/kazuhikoarase/qrcode-generator)。完整版权和许可证文本见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) 以及项目内的许可证文件。

网易云音乐及相关标识归其权利人所有。本项目与网易、Meta 无关。

## 已知问题（Known Issues）

- **登录会过期**：二维码约 5 分钟过期；`MUSIC_U` 一般几周到几个月有效，过期后重新扫码 `login`。
- **海外 IP 可能被限**：部分海外 IP 会拿到加密数据，工具会尝试切换 weapi/eapi；仍失败时需换到网易云可正常访问的网络环境。
- **版权下架不是操作失败**：歌曲可能因版权标记 `unavailable: true`，加歌单前先核对可用性。
- **不支持 OAuth**：静态 Bearer 认证；只允许 OAuth 的入口无法直接接入，可在支持自定义请求头的 MCP 客户端中使用。
