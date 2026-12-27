# bili-muse

给 muse 在云电脑上用的 **B 站账号操作工具**：直接调用 B 站 Web 接口完成 **视频投稿、发私信、分享视频给好友、回评论**，全程命令行 + JSON 输出，**不启动、不控制浏览器**。兼容 **国内版账号** 和 **国际版账号**（2026-08 重启的国际版 App，`OVERSEAS` 站点；**不是** bilibili.tv / Bstation）。

> 适合单账号、低频、每次都由用户确认后执行的操作；不是群发/刷量工具。

---

## 0. 给 muse 的调用规则（先看这段）

1. **输出永远是 JSON**：成功 `{"ok": true, ...}`，失败 `{"ok": false, "error": {"type", "code", "message", "hint"}}`。同时看退出码（见 §4）。
2. **写操作默认只预演**：`send-dm` / `share-video` / `reply-comment` / `upload-video` 不加 `--yes` 时不会提交任何东西，只返回 `preview.summary` 等预览。标准流程：
   - 先不带 `--yes` 运行一次；
   - 把 `preview.summary`（发给谁、发什么、哪个视频/哪条评论）在**聊天里**告诉用户；
   - 用户明确同意后，**原命令加 `--yes`** 再运行一次真正执行。
   - 用户没有明确同意，**绝不要加 `--yes`**。
3. **未登录 / 登录失效**（退出码 3，`type: "auth"`）：按 §2 引导用户完成扫码登录，不要自己编 Cookie。
4. **不要并发调用**，一次只跑一条写命令。遇到 `type: "risk"`（退出码 6）立刻停下，把 `message` / `hint` 转告用户，稍后再试，不要连续重试。
5. **Cookie 是账号凭证**：不要把 `~/.bili-muse/credentials.json` 的内容、`SESSDATA` 等值发到聊天里或写到日志里。
6. **扫码登录需要用户参与**：`login qr` 只负责生成二维码；把 `qr_png_path` 图片或 `login_url` 发给用户扫，再 `login poll` 等结果。
   **国际版账号**：扫码后 `login poll` 可能返回 `state: "switch_site"`（不是错误，也不是登录成功）——工具已自动切到国际版并生成了**新的二维码**，把返回里新的 `login_url` / `qr_png_path` 再发给用户扫第二次、在手机上确认，然后再 `login poll`。这就是国际版账号在网页上“扫两次”的流程。若返回 `state: "site_loop"`，说明自动切站后仍被 48007 打回（工具已停止切换防死循环）：**不要再重复 `login qr` 重试**，按返回的 `hint` 改用 `login cookie --site intl` 导入国际版网页登录后的 Cookie，或告知用户该账号暂不支持网页/接口扫码登录。
7. 所有登录/写操作返回里都有 `"site": "cn"`（国内版）或 `"site": "intl"`（国际版）；`whoami` 也带 `site`。
8. 请求的 B 站图片/封面 URL 可能过期，预览里的封面字段仅供确认，不要长期缓存。

推荐给 muse 的人设提示：

> 涉及 B 站私信、分享视频、评论、投稿时，使用云电脑上的 `bili-muse` 命令（工具目录见下）。
> 任何写操作先不带 `--yes` 预演，把 `preview.summary` 原样告诉用户，得到明确同意后加 `--yes` 执行。
> 遇到 auth 错误就引导用户扫码登录；遇到 risk 错误就停下来说明原因。

---

## 1. 安装（在云电脑上）

要求：**Python ≥ 3.10**，云电脑能访问 `pypi.org`（或镜像）以及 `*.bilibili.com`。不需要浏览器。

工具目录（下称 `<DIR>`，云电脑上以实际放置位置为准）：

```text
<DIR>/
├─ bili-muse.cmd      # Windows 启动器
├─ bili-muse          # Linux / macOS / Git Bash 启动器
├─ install.ps1 / install.sh
├─ requirements.txt
├─ bili_muse/         # 源码
└─ tests/
```

安装步骤（进入 `<DIR>` 后）：

**Windows（PowerShell）**

```powershell
Set-Location <DIR>
powershell -ExecutionPolicy Bypass -File .\install.ps1
# 之后统一用：  <DIR>\bili-muse.cmd <子命令> ...
```

**Linux / macOS**

```bash
cd <DIR>
bash install.sh
# 之后统一用：  <DIR>/bili-muse <子命令> ...
```

国内 pip 慢时可先设镜像再装：

```powershell
$env:PIP_INDEX_URL = "https://pypi.tuna.tsinghua.edu.cn/simple"; .\install.ps1
```

```bash
PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple bash install.sh
```

**装好验证**（未登录也应返回一段 JSON，退出码 3）：

```bash
<DIR>/bili-muse whoami        # Windows: <DIR>\bili-muse.cmd whoami
```

**本地状态目录**：`~/.bili-muse/`（可用环境变量 `BILI_MUSE_HOME` 改到别处）

| 文件 | 内容 |
|---|---|
| `credentials.json` | 登录 Cookie（明文，权限 0600；Windows 依赖用户目录 ACL）——不要外传 |
| `pending_qr.json` | 待完成的扫码登录状态 |
| `login-qr.png` | 最近一次 `login qr` 生成的二维码图片 |

启动器等价于 `PYTHONPATH=<DIR> <DIR>/.venv/Scripts/python.exe -m bili_muse <参数>`（Unix 是 `.venv/bin/python`）。

---

## 2. 登录（首次使用 / 登录过期后）

支持两类账号，同一套命令自动处理：

- **国内版账号**（`site: "cn"`）：bilibili.com 普通账号。
- **国际版账号**（`site: "intl"`）：2026-08 重启的国际版 App 账号，走 bilibili.com 的 `OVERSEAS` 站点（Cookie `user_site=OVERSEAS`，登录请求参数 `x-bili-device-req-json` 里 `mobi_app: "web_i"`；国内版是 `web_cn`）。**不是 bilibili.tv / Bstation**，两套账号不通用。

### 方式 A：扫码登录（推荐）

```text
1) <DIR>/bili-muse login qr            # 默认国内版二维码；国际版账号可加 --site intl 直接出国际版码
   → {"ok": true, "action": "login_qr", "site": "cn", "login_url": "https://account.bilibili.com/...",
      "qr_png_path": "C:\\...\\.bili-muse\\login-qr.png", "expires_in_seconds": 180, "next": "..."}
   把 qr_png_path 的图片（或 login_url）发给用户，用 B 站手机客户端扫码并在手机上确认。

2) <DIR>/bili-muse login poll --wait 120
   → state 可能为：
      "pending_scan"         还没扫
      "scanned_wait_confirm" 已扫码，等用户在手机上点确认
      "confirmed"            登录成功（带 site、user: {mid, uname, level, vip}）
      "expired"              二维码过期（180 秒），重新 login qr
      "switch_site"          账号属于另一个版本（国内版 ↔ 国际版），工具已自动切站出**新码**，见下
      "site_loop"            已自动切过一次站仍被 48007 打回：停止自动切换（防死循环），见下
   等待超时仍未完成时返回 timed_out: true，再执行一次 login poll --wait 120 即可（同一个二维码有效期内）。
```

**国际版账号的“扫两次”流程（工具自动完成切站）**

用国内版二维码扫到国际版账号时，B 站返回业务码 48007（“当前账号暂不支持在本版本登录”）。工具不当成失败，而是自动生成国际版二维码并返回：

```json
{
  "ok": true,
  "action": "login_poll",
  "state": "switch_site",
  "from_site": "cn",
  "to_site": "intl",
  "message": "该账号属于国际版，国内版页面不支持（48007：当前账号暂不支持在本版本登录）；已自动切到国际版登录二维码，请用户用「国际版」App 再扫一次并确认",
  "login_url": "https://account.bilibili.com/h5/account-h5/auth/scan-web?...（新码）",
  "qr_png_path": "C:\\...\\.bili-muse\\login-qr.png",
  "expires_in_seconds": 180,
  "next": "把新的 login_url / qr_png_path 发给用户再扫一次并确认；然后重新执行 bili-muse login poll --wait 120"
}
```

此时：把**新的** `qr_png_path` → 用户用国际版 App 再扫一次并确认 → 再跑 `login poll --wait 120`，就会返回 `state: "confirmed"`、`site: "intl"`。也可以一开始就 `login qr --site intl` 跳过第一次扫码；反过来国际版码被国内版账号扫到时（`from_site: "intl"`, `to_site: "cn"`）同样会自动切回国内版出码。

**国际版码怎样才能被 B 站认成国际版（0.2.1 修复的关键）**

无头浏览器抓真实登录页（2026-12）证实：B 站登录页判定“哪个版本”不只看 `user_site` Cookie，还要看 `generate`/`poll` 请求里的：
- `x-bili-device-req-json`：国际版 `{"platform":"web","device":"pc","spmid":"333.1228","mobi_app":"web_i"}`，国内版 `mobi_app` 为 `"web_cn"`（**关键**）；
- `x-bili-locale-json`：国际版 `{"c_locale":{"language":"en"},"always_translate":true}`，国内版 `zh/Hans`；
- `source=main_web`、`web_location=333.1228`、`x-bili-redirect=1`；
- 登录前先取 `buvid3/buvid4/b_nut` 等设备 Cookie 建立会话，切站时保留同一会话。

0.2.0 只带了 `user_site` Cookie，没带这组参数，导致“国际版码”仍被当成国内版：国内码扫了报 48007 说账号是国际版，切到国际版码再扫还是 48007 被打回，来回循环。0.2.1 起 `generate`/`poll` 与真实登录页一致地携带上述参数与会话。

**防死循环（`site_loop`）**：每张码记录 `came_from`（从哪个站切来的），同一次登录只自动切一次站。切过一次后仍收到 48007，工具不再继续切，清除待登录状态并返回：

```json
{
  "ok": true,
  "action": "login_poll",
  "state": "site_loop",
  "site": "intl",
  "message": "已从国内版切到国际版并重新出码，但 B 站仍返回 48007（当前账号暂不支持在本版本登录）；自动切站已停止，避免来回跳。当前未登录。",
  "hint": "① 确认用户扫码用的 App 版本与账号匹配…② 如果该国际版账号无法通过扫码登录网页版，请在浏览器打开 https://www.bilibili.com/?site=OVERSEAS&lang=en 手动登录后导出 Cookie…用 bili-muse login cookie --site intl 导入；③ Cookie 导入仍不行就说明该账号暂不支持网页/接口登录。"
}
```

看到 `site_loop` 不要再重复 `login qr` 重试，按 `hint` 改用 `login cookie --site intl` 导入国际版网页登录后的 Cookie。

登录成功后 Cookie 存在 `credentials.json`；国际版会自动保存 `user_site=OVERSEAS`，之后所有接口请求都带上它，并把默认 Referer 切到 `https://www.bilibili.com/?site=OVERSEAS&lang=en`。登录态通常可用数天，失效时任何命令都会返回 `type: "auth"`，重新走上面流程。

### 方式 B：导入浏览器 Cookie（无手机在旁 / 扫码不可用时）

在电脑浏览器登录 bilibili.com → 开发者工具（F12）→ Application（应用）→ Storage → Cookies → `https://www.bilibili.com`，取以下字段（**至少前 3 个**）：

- `SESSDATA`
- `bili_jct`
- `DedeUserID`
- `DedeUserID__ckMd5`（建议带上）

写成 JSON 文件（推荐 JSON，避免 `;` 和转义问题）：

```json
{"SESSDATA":"...","bili_jct":"...","DedeUserID":"123456","DedeUserID__ckMd5":"..."}
```

**国际版账号**：先打开 `https://www.bilibili.com/?site=OVERSEAS&lang=en` 登录（或登录国际版后），同样取 `.bilibili.com` 下的这些 Cookie，并在 JSON / Cookie 字符串里带上 `user_site=OVERSEAS`（或命令加 `--site intl`）；不带 `user_site=OVERSEAS` 且不加 `--site intl` 会被当成国内版。命令的 JSON 输出会返回 `site: "intl"`，`credentials.json` 会保存 `user_site=OVERSEAS`。

```json
{"SESSDATA":"...","bili_jct":"...","DedeUserID":"123456","DedeUserID__ckMd5":"...","user_site":"OVERSEAS"}
```

然后从标准输入喂给工具：

```powershell
# PowerShell（Windows）
Get-Content .\cookie.json -Raw -Encoding UTF8 | & "<DIR>\bili-muse.cmd" login cookie

# 国际版：Cookie 里没有 user_site=OVERSEAS 时强制按国际版保存
Get-Content .\cookie.json -Raw -Encoding UTF8 | & "<DIR>\bili-muse.cmd" login cookie --site intl
```

```bash
# bash / Linux / macOS
cat cookie.json | <DIR>/bili-muse login cookie

# 国际版
cat cookie.json | <DIR>/bili-muse login cookie --site intl
```

工具会立刻调用 `nav` 校验（国际版请求带 `user_site=OVERSEAS`），返回 `logged_in: true`、`site` 和 `user` 才说明保存成功；Cookie 无效会返回退出码 3 的 auth 错误且不保存。

### 退出 / 换号

```text
<DIR>/bili-muse logout     # 删除本地 credentials.json 和待完成二维码状态
<DIR>/bili-muse whoami     # 查看当前登录账号 {mid, uname, level, vip}
```

---

## 3. 命令速查

| 命令 | 作用 | 是否写操作 |
|---|---|---|
| `login qr [--site cn\|intl]` / `login poll` / `login cookie [--site cn\|intl]` / `logout` / `whoami` | 登录态管理（含国际版；`login poll` 遇 48007 自动切站出新码） | 否 |
| `send-dm --to UID --text TEXT [--yes]` | 给指定 UID 发文字私信 | 是 |
| `share-video --bvid BV --to UID [--text 附言] [--yes]` | 把视频以分享卡片私信发给指定 UID（给别人转发视频用这个） | 是 |
| `reply-comment --bvid BV --text TEXT [--parent RPID] [--root RPID] [--yes]` | 在视频下发评论 / 回复评论 / 楼中楼 | 是 |
| `upload-video --file F --title T --cover C --tid ID --tags "a,b" [--desc ...] [--yes]` | 上传视频并投稿 | 是 |
| `mcp` | 以 MCP stdio server 运行 | — |

`--bvid` 既可以传 `BV1xx411c7mD`，也可以直接传视频链接（自动提取 BV 号）；`--to` / `--parent` / `--root` 都只收纯数字。

所有登录、`whoami` 和四个写操作的 JSON 输出都带 `"site": "cn"`（国内版）或 `"site": "intl"`（国际版账号），下面示例里只标了一次。

### 3.1 send-dm —— 发文字私信

```text
send-dm --to 42 --text "你好，视频已收到"            # 预演
send-dm --to 42 --text "你好，视频已收到" --yes      # 真正发送
```

预演输出：

```json
{
  "ok": true,
  "action": "send_dm",
  "site": "cn",
  "dry_run": true,
  "executed": false,
  "preview": {
    "summary": "给 五条悟（UID 42）发送私信：「你好，视频已收到」",
    "target": {"uid": 42, "name": "五条悟", "face": "https://..."},
    "message": {"msg_type": 1, "text": "你好，视频已收到"}
  },
  "next": "把 preview.summary（以及 preview 里的收件人/视频/评论内容）在聊天里告诉用户；用户明确同意后，用同样的命令加 --yes 重新执行。"
}
```

执行成功：

```json
{
  "ok": true, "action": "send_dm", "dry_run": false, "executed": true,
  "summary": "给 五条悟（UID 42）发送私信：「你好，视频已收到」",
  "result": {"msg_key": 123456789, "receiver_uid": 42, "receiver_name": "五条悟"}
}
```

`target.name` 查不到时是 `null`（不影响发送，UID 仍有效）。

### 3.2 share-video —— 把视频以分享卡片发给别人

B 站没有单独的“转发给好友”接口：给别人转发视频，实际是发一条 **`msg_type=7` 的视频分享卡片私信**（`source=5`、`id=aid`、带 `bvid`）。

```text
share-video --bvid BV1GJ411x7h7 --to 42                         # 预演
share-video --bvid https://www.bilibili.com/video/BV1GJ411x7h7 --to 42 --text "看看这个"
share-video --bvid BV1GJ411x7h7 --to 42 --text "看看这个" --yes  # 真正发送
```

预演输出（节选）：

```json
{
  "ok": true, "action": "share_video", "dry_run": true, "executed": false,
  "preview": {
    "summary": "把视频《【官方 MV】Never Gonna Give You Up - Rick Astley》（UP：索尼音乐中国，BV1GJ411x7h7）以分享卡片私信发给 五条悟（UID 42），附言：「看看这个」",
    "target": {"uid": 42, "name": "五条悟", "face": "..."},
    "video": {"bvid": "BV1GJ411x7h7", "aid": 80433022, "title": "...", "author": "...", "cover": "..."},
    "message": {
      "msg_type": 7,
      "card": {
        "id": 80433022, "source": 5, "bvid": "BV1GJ411x7h7",
        "title": "...", "author": "索尼音乐中国", "thumb": "...",
        "url": "https://www.bilibili.com/video/BV1GJ411x7h7", "headline": "看看这个"
      }
    }
  },
  "next": "..."
}
```

说明：
- `--text` 可选，作为卡片上的附言（接口字段 `headline`）。
- 卡片里的标题/UP 主/封面来自视频信息接口，发送时由 B 站客户端渲染；`thumb` 的 http 链接是接口原样返回。
- 执行成功 `result` 含 `msg_key`、`receiver_uid`、`receiver_name`、`bvid`、`video_title`。

### 3.3 reply-comment —— 发评论 / 回复评论 / 楼中楼

三种模式由参数决定：

| 目的 | 参数 |
|---|---|
| 在视频下发一条新评论 | 不填 `--parent`、`--root` |
| 回复某条评论（主楼） | `--parent <该评论 rpid>`（`root` 自动等于 `parent`） |
| 回复楼中楼里的某条回复 | `--root <根评论 rpid> --parent <被回复的那条 rpid>` |

```text
reply-comment --bvid BV1GJ411x7h7 --text "前排支持"                     # 预演：视频下评论
reply-comment --bvid BV1GJ411x7h7 --text "说得对" --parent 123456789    # 预演：回复评论
reply-comment --bvid BV1GJ411x7h7 --text "补充一句" --root 123 --parent 456
reply-comment ... --yes                                                 # 真正发送
```

预演 `preview`：

```json
{
  "summary": "在视频《...》（BV1GJ411x7h7）下回复评论 123456789：「说得对」",
  "video": {"bvid": "BV1GJ411x7h7", "aid": 80433022, "title": "...", "author": "..."},
  "comment": {"text": "说得对", "root": 123456789, "parent": 123456789}
}
```

执行成功：`result` 含 `rpid`（新评论 ID）、`root`、`parent` 等。
注意：`--parent` 或 `--root` 只填数字；`--root` 单独填会报参数错误。评论内容原样发送，不要加多余引号。

### 3.4 upload-video —— 上传视频并投稿

需要视频文件、封面图片都在云电脑本地。`<DIR>/bili-muse` 不限制当前目录，文件路径可以是相对路径或绝对路径。

```text
upload-video --file D:\videos\clip.mp4 --cover D:\videos\cover.jpg ^
  --title "我的新视频" --tid 160 --tags "日常,生活" ^
  --desc "简介文字"                                  # 预演（Windows cmd 换行符为 ^；bash 用 \）

upload-video --file ... --yes                        # 真正上传 + 提交审核
```

| 参数 | 必填 | 说明 |
|---|---|---|
| `--file` | 是 | 本地视频文件（单文件单 P；v1 不支持多 P） |
| `--title` | 是 | 标题，≤ 80 字 |
| `--cover` | 是 | 封面图片（工具上传时统一转成 PNG，3MB 以内为宜） |
| `--tid` | 是 | 分区 ID（正整数），例如生活区 `160` |
| `--tags` | 是 | 标签，英文/中文逗号分隔，1–10 个，单个 ≤ 20 字 |
| `--desc` | 否 | 简介，≤ 2000 字，默认空 |
| `--page-title` | 否 | 分 P 标题，默认同 `--title` |
| `--reprint-source` | 否 | 填了就是转载（`copyright=2`，来源必填）；不填是原创 |
| `--no-reprint` | 否 | 禁止未经作者授权转载 |

预演 `preview.video` 会回显 `file`（绝对路径）、`size_bytes`、`size_human`、`title`、`page_title`、`desc`、`tid`、`tags`、`cover`、`cover_image`（封面格式与宽高，预演阶段就会校验图片可读）、`original`、`source`、`no_reprint`——确认无误后再加 `--yes`。

执行成功：

```json
{
  "ok": true, "action": "upload_video", "dry_run": false, "executed": true,
  "summary": "上传投稿视频《我的新视频》到分区 160：...",
  "result": {"file": "D:\\videos\\clip.mp4", "size_bytes": 10485760, "bvid": "BV1...", "aid": 123456}
}
```

注意：
- 真正上传走的是「分片上传 + 封面/元数据提交」完整流程，**可能耗时数分钟**（取决于视频大小和云电脑上行带宽）。调用方/agent 给这个命令的超时建议 ≥ 10 分钟。
- 提交成功只代表进入 B 站审核，审核通过后视频才对外可见；审核不通过/需要补充信息等要在 B 站创作中心处理。
- 上传前可能要求账号已完成实名认证等前置条件，不满足时接口会报错，按 `error.message` 转告用户。
- 需要明确的边界：`bvid` 只有在 B 站明确返回后才有值；拿不到时 `result` 里可能只有 `file`/`size_bytes`，把整个 JSON 原样转告用户。

### 3.5 mcp —— MCP stdio server（可选）

```bash
<DIR>/bili-muse mcp
```

按 MCP stdio 传输（每行一条 JSON-RPC）实现 `initialize`、`tools/list`、`tools/call`、`ping`。给支持 MCP 的 muse 挂载配置示例（Windows，直接用 venv 里的 python，比 `.cmd` 更稳）：

```json
{
  "mcpServers": {
    "bili-muse": {
      "command": "C:\\path\\to\\bili-muse\\.venv\\Scripts\\python.exe",
      "args": ["-m", "bili_muse", "mcp"],
      "env": {
        "PYTHONPATH": "C:\\path\\to\\bili-muse"
      }
    }
  }
}
```

Linux/macOS 把 `command` 换成 `<DIR>/.venv/bin/python`、`PYTHONPATH` 换成 `<DIR>` 即可。可选环境变量 `BILI_MUSE_HOME` 指定状态目录。

MCP 工具（7 个）：`whoami`、`login_qr_start`（可选参数 `site`: `"cn"` 默认 / `"intl"`）、`login_qr_poll`、`send_dm`、`share_video`、`reply_comment`、`upload_video`。
其中 4 个写工具带布尔参数 **`confirmed`（默认 `false` = 只预演）**；用户明确同意后传 `confirmed: true`。工具返回的 `content[0].text` 就是和 CLI 相同的 JSON（含 `site` 字段）。`login_qr_poll` 返回 `state: "switch_site"` 时，把返回里的新 `login_url` / `qr_png_path` 发给用户再扫一次（国际版账号流程）。

---

## 4. 输出、退出码与错误处理

命令行无论成功失败，**stdout 只输出一个 JSON 对象**（`--help`、`--version` 除外）；诊断信息不写 stdout。

| 退出码 | 含义 |
|---|---|
| 0 | 成功（包括写操作的 dry-run 预演） |
| 1 | 未预期的内部错误 |
| 2 | 参数/输入不合法（`InputError`） |
| 3 | 未登录或登录态失效（`AuthError`） |
| 4 | B 站接口业务错误（`ApiError`） |
| 5 | 网络错误（`NetworkError`） |
| 6 | 触发风控 / 被限流（`RiskControlError`） |
| 130 | 被 Ctrl+C 中断 |

错误信封：

```json
{"ok": false, "error": {"type": "auth", "code": -101, "message": "登录态无效或已过期", "hint": "重新执行 bili-muse login qr 扫码..."}}
```

常见错误与处置：

| 现象 | 建议 |
|---|---|
| `type=auth`，-101 | 登录过期：重新扫码或导入 Cookie |
| `type=auth`，-111 | `bili_jct` 与 `SESSDATA` 不匹配/失效：重新登录 |
| `type=risk`，HTTP 412 / -352 / -509 | 停下，告诉用户稍后再试；不要并发、不要连发 |
| 评论区相关 12002 / 12006 / 12051 / 12025 | 原样转告 `message` / `hint`（评论区关闭、评论不存在、重复、过于频繁） |
| 视频不可见 62002 / 62004 | 视频被删/审核中/仅粉丝可见，无法分享 |
| `type=network` | 检查云电脑网络/代理后重试一次；上传中断需重新执行（会从头上传） |
| `type=input` | 参数不对，按 `hint` 修正命令，不要靠猜重试 |

---

## 5. 限制、风险与须知

- **非官方接口**：用的是 B 站 Web 端接口（Cookie 登录、WBI 签名等），B 站随时可能调整、加验证码、加风控。工具不会自动过验证码、不会绕风控，遇到就让命令失败并把原因交给用户。接口若有变化，请求层集中在 `bili_muse/http.py` 和 `bili_muse/ops_*.py`，改一处即可。
- **单账号、低频、人工确认**：没有批量群发、多账号轮换、代理池；不要拿它刷私信/刷评论/刷转发，会被限流甚至封号。
- **私信/分享卡片**：对方隐私设置（只收关注者私信/关闭私信）、非互关限制、每日条数限制等都可能导致失败，错误信息原样返回。
- **评论**：评论区关闭、UP 主开启精选/粉丝可评/等级门槛等由 B 站拒绝；同一内容重复发会被判重复。
- **投稿**：v1 只支持单 P、标题/简介/分区/标签/封面/原创或转载/禁止转载；不支持定时发布、多 P、字幕、合集、活动话题等。投稿成功≠发布成功，要过审核。
- **国际版账号**：与国内版是两套账号（Cookie 不通用，也不能跨站操作）；登录态靠 `user_site=OVERSEAS` Cookie 走同一批 `bilibili.com` 接口，**私信、评论、投稿等写操作是否对国际版账号全部开放取决于 B 站**，被拒绝时错误会原样返回（`type: "api"`/`"auth"` + 原始 code/message）。本工具没有用真实国际版账号验证过这些写操作，第一次用请先按 §6 的测试顺序小量试。切换账号（国内版 ↔ 国际版）前先 `logout`。
- **Cookie 安全**：`~/.bili-muse/credentials.json` 是明文账号凭证；云电脑上任何能读该文件的进程/人都能操作这个 B 站账号。不要把文件内容贴进聊天、提交到 git 或发给第三方；不用时 `logout`。扫码登录的 `login-qr.png` 也等于临时登录入口，扫完可删。
- **风险自担**：因高频调用、违规内容、账号被风控/封禁等产生的后果由使用者承担；本工具不做任何绕过平台规则的事。

---

## 6. 已验证范围与未做事项

**已在本机验证（2026-12-26）**

- 离线单元测试 32 项全部通过：`python -m unittest discover -s tests -v`（需要先有 `.venv`；测试文件自己插入项目根目录到 `sys.path`）。其中包含国际版相关：48007 两种返回形态（顶层 code / data.code）自动切站、切站后按对方站点重新出码、**只自动切一次 + `site_loop` 防死循环**、**`generate`/`poll` 的 `x-bili-device-req-json` 按站点切换 `web_i`/`web_cn` 且 `poll` 带同一会话**、**`qr_generate` 先取 `buvid3` 会话并记录 `came_from`**、国际版登录成功持久化 `user_site=OVERSEAS`、Cookie 导入站点识别（`user_site` / `--site intl` / `--site cn` 互斥）、国际版请求带 `user_site=OVERSEAS` Cookie 与 OVERSEAS Referer、写操作信封带 `site: "intl"`、`login qr --site intl` 命令行与 MCP 工具入参。
- 真机验证（无需账号的部分）：
  - 用无头 Chrome 打开真实登录页 `passport.bilibili.com/pc/passport/login`，抓到真实 `generate`/`poll` 请求参数（国际版 `mobi_app: "web_i"` + locale en + `user_site=OVERSEAS`；国内版 `web_cn` + locale zh-Hans + `user_site=CN`；登录前已有 `buvid3` 等 Cookie）——0.2.1 即按此对齐；
  - `login qr`（国内版）与 `login qr --site intl`（国际版）真实调用 B 站接口生成二维码 PNG（可扫）；`pending_qr.json` 已记录 `site`、`came_from` 与含 `buvid3/buvid4/b_nut` 的会话；两种 `login poll` 在未扫码时都返回 `pending_scan`；
  - `login cookie` 用无效 Cookie 时被真实 `nav` 接口判定为未登录（退出码 3）；带 `--site intl` 时同样被拒（退出码 3）；
  - `whoami` 未登录时返回 auth 错误（退出码 3）；
  - `share-video` / `reply-comment` 预演时真实拉取视频信息与用户名片（`BV1GJ411x7h7`、UID 42），预演输出正确；用国际版假凭据预演 `share-video` 输出 `site: "intl"`；
  - `upload-video` 预演（参数校验、大小统计、相对路径解析）；
  - 通过 `.cmd` 启动器在 Windows 上运行、通过管道运行 `mcp`（initialize / tools/list / tools/call 预演）。

**必须用真实账号才能验证（未做，第一次使用时请先拿测试内容试）**

- 实际发送私信 / 分享卡片 / 发送评论 / 真实视频上传投稿（`--yes` 路径）。
- **国际版真实账号**：对齐真实登录页参数后，国内码 → 48007 → 自动切国际版码 → 第二次扫码能否 `confirmed`；若仍是 `site_loop`，说明该账号无法用扫码/接口登录网页版，改用 `login cookie --site intl` 导入国际版网页 Cookie；国际版登录后 `whoami`、以及私信/评论/投稿接口是否全部放行。若实际报错，把命令输出的 JSON 原样保留即可定点修。
- 建议顺序：先用自己小号测 `send-dm` → `share-video` → 找一条自己视频测 `reply-comment` → 最后用短视频测 `upload-video`；国际版账号同样按这个顺序小量试。

**v1 没做（需要可再加）**

- 多 P 上传、定时发布、字幕/合集、动态转发（转发到动态而非私信卡片）、私信图片/撤回、查看评论列表、批量队列。
- 不代表 bilibili.tv（Bstation）账号；不支持 bilibili.tv 的接口。
- 不建议加批量群发类能力。

---

## 7. 开发备注

```bash
# 运行测试（Windows）
.venv\Scripts\python.exe -m unittest discover -s tests -v
# Linux / macOS
.venv/bin/python -m unittest discover -s tests -v
```

代码结构：

| 文件 | 职责 |
|---|---|
| `bili_muse/cli.py` | 命令行解析、统一 JSON 输出与退出码 |
| `bili_muse/auth.py` | 扫码登录（含 48007 自动切国内版/国际版并重新出码）、Cookie 导入与站点识别、whoami、logout、Cookie 补齐 |
| `bili_muse/http.py` | 唯一 HTTP 层：httpx、Cookie、WBI 签名、412/网络错误归一化；按站点（cn/intl）切换 Cookie 与 Referer |
| `bili_muse/bridge.py` | 对 bilibili-api-python 的异常转换（投稿、评论用库） |
| `bili_muse/ops_im.py` | 私信 / 分享卡片（`web_im/send_msg`，`msg_type` 1 和 7） |
| `bili_muse/ops_comment.py` | 评论（`comment.send_comment`，oid=aid） |
| `bili_muse/ops_video.py` | 投稿（`video_uploader.VideoUploader`） |
| `bili_muse/config.py` | `~/.bili-muse/` 的读写 |
| `bili_muse/mcp_server.py` | MCP stdio 包装（手写 JSON-RPC，不依赖 mcp SDK） |

接口参考：`SocialSisterYi/bilibili-API-collect`（私信 send_msg、私信消息类型 msg_type=7、评论 reply/add、投稿 add/v3），以及 `bilibili-api-python==17.2.0` 的 `video_uploader` / `comment` 实现。

国际版机制来源：`passport.bilibili.com/pc/passport/login` 新版登录前端 + 无头 Chrome 抓到的真实请求（2026-12-27）：站点 `CN` / `OVERSEAS`，Cookie `user_site`（domain `.bilibili.com`，365 天），错误码 48007 触发写入 `user_site` 并跳转到 `site=OVERSEAS&lang=en` 的登录页；扫码接口仍为 `/x/passport-login/web/qrcode/generate` 与 `/poll`。真实登录页请求固定带 `source=main_web&web_location=333.1228&x-bili-redirect=1&x-bili-locale-json=...&x-bili-device-req-json=...`，其中 **`x-bili-device-req-json.mobi_app` = `web_i`（国际版）/ `web_cn`（国内版）是站点判定的关键**；登录前页面已有 `buvid3/buvid4/b_nut` 及 `user_site` Cookie。2026-08 重启的国际版 App（`com.bilibili.app.in` 6.2.6+，粉图标带地球标）用的就是这套 OVERSEAS 站点，而不是 bilibili.tv。
（0.2.0 只带 `user_site` Cookie 不带 device-req 参数 → 国际版码仍按国内版处理 → 48007 来回循环；0.2.1 已对齐真实请求并加 `site_loop` 防死循环。）
