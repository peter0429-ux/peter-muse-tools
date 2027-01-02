# Peter's Muse Tools

Peter 的小工具合集，给 Muse / AI Agent 用的本地工具。每个工具一个文件夹，看各自 README 安装使用。

| 工具 | 版本 | 用途 |
|---|---|---|
| [muse-netease](muse-netease/) | 0.1.0 | 网易云音乐：查歌单、加歌、签到 |
| [bili-muse](bili-muse/) | 0.5.1 | Bilibili：登录、投稿、私信、评论、看视频字幕 |
| [muse-workbuddy](muse-workbuddy/) | 0.1.0 | WorkBuddy：签到、子代理任务 |
| [muse-icloud](muse-icloud/) | - | iCloud Drive：文件上传下载 |
| [bambu-muse](bambu-muse/) | 0.7.0 | 拓竹 Bambu Lab：切片、云派发打印、看状态、MakerWorld |
| [muse-agent-bridge](muse-agent-bridge/) | 0.1.0 | Agent 桥接：多模型子代理 MCP 服务 |

安装包在 [releases/](releases/) 文件夹（zip）。注意：releases 里的 zip 可能滞后于源码版本，以各工具文件夹源码为准。

## 安全说明

- 本仓库不含任何账号、密码、Cookie、Token；各工具首次使用时用自己的账号扫码/登录。
- 登录凭据只保存在本机（如 `~/.config/` 下），不要提交到 Git。
- 写操作（发帖、投稿、打印等）默认需要确认，见各工具 README。

## 已知问题（Known Issues）

### muse-netease

- 登录二维码约 5 分钟过期，`MUSIC_U` 几周到几个月过期后需重新扫码。
- 部分海外 IP 会被网易云返回加密数据，切换 weapi/eapi 仍失败时需换网络环境。
- 版权下架歌曲标记 `unavailable: true`，不等于操作失败。
- 不支持 OAuth，静态 Bearer 认证。

### bili-muse

- 0.5.1 修复 captcha 辅助页自动 `verify()` 消耗 challenge（改为「开始验证」按钮+单次守卫+跨设备警告，新增 `login captcha --serve`）；但跨设备转发辅助页仍可能 `old challenge`，优先同机同浏览器或扫码登录。
- 云电脑跑测试需设 `NO_PROXY=127.0.0.1,localhost`，否则回环请求走代理失败。
- 真投稿等写操作默认只预演，人工确认后才加 `--yes`。
- 遇到风控/验证码错误不要连续重试。

### muse-workbuddy

- 签到可能通用失败但账号仍已登录，不要据此判断登录失效或反复重试，先跑 `doctor`。
- 风控信号（如 `11140`）出现时停止自动重试；多账号自动化有条款/风控风险。
- 登录链接约 5 分钟过期；`11128` 为网关渠道拒绝，换模型或稍后再试。
- CLI 模式绕过文件沙箱，只在可信环境使用；超长任务可能因 token 退役失败。

### muse-icloud

- 两步验证码过期/已用会反复 `NEED_2FA`，重新触发后立刻输入或改用 App 专用密码（部分账号该路线可能失败）。
- 区域自动判定不对时显式 `--region cn|global`。
- 上传/下载等上游失败看返回信息稍后重试；远程路径以 `/` 开头、不支持 `..`。

### bambu-muse

- MakerWorld 国内站搜索可用，下载需配置 `makerworld.cn_token_file`（自己的 token 文件，勿提交 Git）；国际站登录状态未完整验证。
- 云 MQTT 隧道在云电脑/服务重启后需重新启动。
- 切片/起打前必须同步打印机与耗材槽位；单色打印合并为一份耗材，避免映射到没料喷嘴；左右喷嘴分工以同步识别为准。
- 云模式退料可能被拒绝，需打印机屏幕或 Bambu Handy 操作；中国区与部分机型云起打需实测，Studio 升级后引擎可能失效。

### muse-agent-bridge

- 锁文件 PID 复用误判已修复（Linux 校验 cmdline）；非 Linux 保持保守判定。
- 不支持 OAuth 与 OpenAI Responses API，静态 Bearer + Chat Completions 兼容端点/CLI。
- `shell` 工具不是操作系统沙箱，只给可信 provider 开。
- 结果可能被长度/步数限制截断；外部 provider 免费额度用完会 429/403，等重置或换 provider。
