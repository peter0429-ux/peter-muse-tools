# 把 muse-netease 接入 Muse

本页说明如何让 Muse 通过自定义连接器（Custom Connector）使用云电脑上的网易云连接器。接口入口和账号权限可能随 Muse 版本变化；如果菜单名称不同，以你账号里实际出现的入口为准。

连接器同时支持 MCP **2026-07-28** 无状态协议（含 `server/discover`）和 2025 年的 `initialize` 握手版本。Muse 若使用官方 SDK 2.x 的自动协商，会先探测 `server/discover`；本服务已按该流程实现。尚未在真实 Muse 账号中做端到端连接验证，实际入口和认证方式以你账号里显示的为准。浏览器发起的带 `Origin` 请求会被拒绝；请让 Muse 从它的虚拟机或服务端客户端连接。

## Muse 需要什么

Muse 需要：

1. 一个能访问的 MCP 地址：`https://<你的域名>/mcp`（推荐 HTTPS）。
2. 一个 bearer token，填在 Muse 的安全凭据输入框里，不要粘贴到聊天中。
3. 连接器所在云电脑上已经保存好网易云登录状态。没有登录时，也可以让 Muse 调用扫码登录工具，由你拿手机扫码。

如果连接器和 Muse 在同一台云电脑上，且 Muse 能访问 loopback，可以尝试 `http://127.0.0.1:8788/mcp`。否则用 Caddy / Nginx / Cloudflare Tunnel / Tailscale 提供 HTTPS 入口（见 README 的部署章节）。

## 在 Muse 中创建连接器

在 Muse 对话里发送类似下面的请求。**不要**把 token 或 Cookie 写进这段文字：

```text
请为我把一个 MCP 服务接入为 Muse 的自定义连接器（Custom Connector），成功后保存成可复用技能。

名称：muse-netease
传输：Streamable HTTP
MCP URL：https://music.example.com/mcp
认证：Bearer token（静态 token）。需要凭据时请弹出安全凭据输入卡片，我会在卡片里填写。
请不要在对话中向我索要 token，也不要把 token 写进聊天、文件或日志。

这个连接器用于管理我在网易云音乐的账号。连接后请先调用 tools/list，再调用 netease_login_status 验证连通性。
如果返回未登录，请调用 netease_login_qr_start，把二维码图片展示给我；我会用网易云音乐 App 扫码并确认。然后调用 netease_login_qr_check 等待成功。
任何会修改账号的操作（喜欢歌曲、建/改/删歌单、增删歌曲、关注歌手、签到）都必须先向我确认。删除歌单必须传 confirm=true。
请保存以下工作流：
- 管理账号前先 netease_login_status；
- 搜索歌曲/歌手/歌单用 netease_search；
- 往歌单加歌用 netease_update_playlist_tracks；
- 新建歌单用 netease_create_playlist，之后用返回的 playlist.id 加歌；
- 不要输出或询问 Cookie、token、MUSIC_U 等凭据。
```

Muse 可能追问：

- **Transport**：选择 Streamable HTTP（不是 stdio）。
- **MCP URL**：填 `https://<域名>/mcp`。
- **Auth**：选择 Bearer token / Static token。需要凭据时，在 Muse 的安全输入卡片中填写 `muse-netease token show` 的输出。
- 如果它问你要 OAuth：当前连接器不支持 OAuth。改用聊天式自定义连接器流程的静态 Bearer，或在支持自定义请求头的 MCP 客户端中使用。

创建成功后，可先让 Muse 做只读检查：

```text
请调用 muse-netease 连接器的 tools/list 和 netease_login_status，告诉我当前登录账号和工具数量。
```

## 登录方式

### 方式 A：在 Muse 里扫码

1. Muse 调用 `netease_login_qr_start`。
2. Muse 把返回的二维码图片展示给你；如果它只显示文本，可以要求它把 `qr_text` 放进代码块，或在云电脑上运行 `muse-netease login`。
3. 你用网易云音乐 App → 扫一扫，确认登录。
4. Muse 调用 `netease_login_qr_check`，传回 `login_key`。可多调用几次，直到成功。
5. 成功后可以让 Muse 调用 `netease_login_status` 确认昵称和 UID。

**如果 Muse 无法显示二维码图片**，直接在云电脑上运行：

```bash
muse-netease login
```

扫码后登录文件会更新。正在运行的 HTTP 服务会在下一次网易云请求时自动读取新的 cookie 文件。

### 方式 B：在云电脑上先用 Cookie 登录

如果扫码被网易云风控（返回 `blocked`），按 README 的“Cookie 登录”章节，用 `muse-netease import-cookie` 导入 `MUSIC_U`。导入后 Muse 不需要再扫码。

## 连接器 URL 与认证

| 项目 | 值 |
| --- | --- |
| 默认服务监听 | `127.0.0.1:8788` |
| MCP URL | `https://<域名>/mcp` |
| 认证方式 | `Authorization: Bearer <token>` |
| token 获取 | `muse-netease token show`（systemd 用 `muse` 用户时：`sudo -u muse -H muse-netease token show`） |
| 健康检查 | `https://<域名>/healthz` |

需要 URL-only 认证时：

```bash
MUSE_NETEASE_ALLOW_URL_TOKEN=1 muse-netease serve --http
```

然后 URL 为 `https://<域名>/mcp/<token>`。**这个 URL 本身就是账号访问凭据**，会出现在反向代理日志和浏览器历史中，默认不开启。

## 保存为 Muse 技能

[`skills/muse-netease/SKILL.md`](../skills/muse-netease/SKILL.md) 是一份可直接交给 Muse 的工作流说明。你可以在连接成功后，让 Muse：

> 把这份内容保存为技能：……

或者手动复制到 Muse 的技能 / 指令配置中。技能正文包含登录流程、工具速查、写操作确认要求和不泄露 Cookie 的规则。

## Muse Code / 其他 MCP 客户端

如果客户端支持显式请求头（例如 Muse Code），可以用：

```json
{
  "mcpServers": {
    "muse-netease": {
      "transport": "streamable_http",
      "url": "https://music.example.com/mcp",
      "headers": {
        "Authorization": "Bearer REPLACE_WITH_TOKEN"
      }
    }
  }
}
```

字段名可能随客户端版本变化；以你使用版本的文档为准。本地客户端也可以直接运行 stdio 模式：

```bash
MUSE_NETEASE_HOME="$HOME/.muse-netease" muse-netease serve --stdio
```

stdio 模式不需要 HTTP token。stdout 只输出 MCP JSON-RPC，日志写到 stderr。

## 推荐的工作流

### 查看账号

```text
netease_login_status
→ 查看当前登录昵称、UID、VIP 和 Cookie 来源
```

### 找歌并加歌单

```text
netease_search { keywords: "晴天 周杰伦", type: "song" }
→ 拿到歌曲 ID
netease_get_user_playlists
→ 找到自己的歌单 ID，并确认 owned=true
netease_update_playlist_tracks {
  playlist_id: <歌单ID>,
  song_ids: [<歌曲ID>],
  op: "add"
}
```

### 查看“我喜欢”并管理

```text
netease_get_liked_songs { limit: 50 }
→ 查看最近喜欢的歌曲和 liked_at
netease_like_song { id: <歌曲ID>, like: false }
→ 先向用户确认后取消喜欢
```

### 新建歌单

```text
netease_create_playlist { name: "雨天", private: false }
→ 返回 playlist.id
netease_update_playlist_tracks {
  playlist_id: <新歌单ID>,
  song_ids: [<歌曲ID>, ...],
  op: "add"
}
```

## 权限与确认

连接器把“写账号”和“只读查询”区分开：

- 查询工具可以自由调用。
- 写工具都必须先得到你的明确同意。Muse 应先用自然语言说明将修改什么、修改哪些歌单或歌曲。
- `netease_delete_playlist` 还必须传 `confirm=true`；缺少或为 `false` 时服务端会拒绝。
- 如果只需要让 Muse 做分析或推荐，建议以 `--read-only` 或 `MUSE_NETEASE_READ_ONLY=1` 启动。
- token 要像密码一样保管。任何拿到 token 的人都能读取账号数据，默认也能修改账号。

## 排查

| 现象 | 处理 |
| --- | --- |
| Muse 返回 401 / Unauthorized | 检查 token 是否完整；`muse-netease token show` 是否为当前值；`MUSE_NETEASE_TOKEN` 会覆盖 token 文件。 |
| Muse 无法连接 URL | 在外部机器访问 `https://<域名>/healthz`；检查 Caddy/隧道是否指向 `127.0.0.1:8788`。 |
| `tools/list` 为空或没有工具 | 确认连接的是 `/mcp` 而不是根路径；HTTP 模式需要认证。 |
| 登录状态一直未登录 | 在云电脑运行 `muse-netease status`；若显示 expired，运行 `muse-netease login`。 |
| 扫码返回 `blocked` | 网易云风控；按 README 用 `import-cookie` 导入 `MUSIC_U`。 |
| 二维码显示成方块 / 无法扫描 | 让 Muse 展示图片，或在云电脑上运行 `muse-netease login`；也可打开 `~/.muse-netease/login-qr.png`。 |
| 写工具报 301 / 需要登录 | 登录已失效；重新扫码。 |
| 写工具报 502 / 512 | 网易云接口拒绝或需要重试；核对歌单 ID 和归属，确认歌曲 ID 正确。 |
| 搜索 / 查询报境外加密 | 云电脑所在网络被网易云识别为境外；换到能正常使用网易云音乐的网络。 |
| 浏览器端直接连接返回 403 Origin | 本服务为避免 DNS rebinding 拒绝带 Origin 的浏览器请求。请使用 Muse 虚拟机里的服务端客户端 / Muse Code / CLI；不要在浏览器前端直接调用。 |
| Muse 只接受 OAuth | 当前连接器不支持 OAuth；使用支持静态 Bearer 的 Muse Code / 聊天入口，或换一个 MCP 客户端。 |
| 修改后 Muse 显示成功但账号没变 | 以工具返回的 `isError` / `ok` 为准；重新查询确认，并把错误原文反馈。 |

## 安全提醒

- Muse（或其背后的模型）只应拿到连接器的 token，不应看到网易云 Cookie。
- 不要把 token 写进 Muse 的普通聊天正文、文件或仓库；在 Muse 的安全凭据卡片里填写。
- 不要把 HTTP 端口直接暴露在公网明文上；必须在前面终止 TLS。
- 连接器没有多用户隔离。它是给一个账号、一个所有者使用的本地工具。
- 涉及删除歌单等不可逆操作时，先在 Muse 里确认，而不是依赖工具替你确认。
