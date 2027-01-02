# bili-muse

给 muse 在云电脑上用的 **B 站账号操作工具**：直接调用 B 站 Web 接口完成 **多账号管理（标签/备注）、读取观看历史、把视频按学习计划推给用户账号（私信分享卡片 / 收藏夹 / 稍后观看）、视频投稿、发私信、回评论**，全程命令行 + JSON 输出，**不启动、不控制浏览器**（登录用的人工验证码辅助页是本地静态 HTML，由用户自己用浏览器打开）。兼容 **国内版账号** 和 **国际版账号**（2026-08 重启的国际版 App，`OVERSEAS` 站点；**不是** bilibili.tv / Bstation）。

当前版本 **0.5.1**：在 0.5.0 基础上修复 `login captcha` 辅助页在聊天附件/跨设备场景下立即触发极验 `old challenge` 的缺陷（移除页面加载即自动 `verify()`，改为点击「开始验证」+ 单次初始化守卫，增加同机同浏览器警告横幅与正确报错文案，并新增 `login captcha --serve` 本地 HTTP 服务支持自动刷新 challenge 与回传参数），同时初始化本地 Git 仓库。

> 适合多账号但低频、每次写操作都由用户确认后执行；**没有**批量群发、账号轮换或代理池，不是刷量工具。

---

## 0. 给 muse 的调用规则（先看这段）

1. **输出永远是 JSON**：成功 `{"ok": true, ...}`，失败 `{"ok": false, "error": {"type", "code", "message", "hint", "detail"?}}`。同时看退出码（见 §4）。
2. **写操作默认只预演**：
   - `send-dm` / `share-video` / `im send-image` / `im revoke` / `reply-comment` / `upload-video`
   - `favorites create` / `favorites add` / `favorites remove`
   - `watch-later add` / `watch-later remove`
   - `push-videos`（`recommend`）
   - `login sms-send`（国内版短信登录第一步：发**真实短信**）
   
   不加 `--yes` 时不会提交任何东西，只返回 `preview.summary` 等预览（`login sms-send` 预演只显示脱敏手机号，不发短信、不访问网络）。标准流程：
   - 先不带 `--yes` 运行一次；
   - 把 `preview.summary`（用哪个账号、发给谁/推到哪个账号、发什么、哪些视频、哪种推送方式）在**聊天里**告诉用户；
   - 用户明确同意后，**原命令加 `--yes`** 再运行一次真正执行；
   - 用户没有明确同意，**绝不要加 `--yes`**。
3. **部分失败不要整批重发**：批量写操作（`push-videos`、`favorites add`、`watch-later add/remove` 等）逐条执行、每条间隔约 1 秒。如果中途失败，`error.message` 会写「已成功 N 项：…；失败在：…。不要重发已成功的项」，`error.detail` 里也有 `succeeded` / `failed` 列表。先核对账号里的实际状态，只补做未成功的项。
4. **未登录 / 登录失效**（退出码 3，`type: "auth"`）：按 §2 引导用户完成扫码登录或导入 Cookie（国际版也可用邮箱/手机号密码登录，见 §2.4；国内版也可用手机短信登录，见 §2.5），不要自己编 Cookie。
5. **不要并发调用**，一次只跑一条写命令。遇到 `type: "risk"`（退出码 6）立刻停下，把 `message` / `hint` 转告用户，稍后再试，不要连续重试。
6. **Cookie 是账号凭证**：不要把 `~/.bili-muse/accounts.json`、`credentials.json` 的内容或 `SESSDATA` / `bili_jct` 等值发到聊天里或写到日志里。所有命令输出（含 `accounts list`、预览、错误）都**不会**包含 Cookie；`account` / `sender` / `owner` 等字段只是账号摘要 `{id, uname, site, tags, note}`。
7. **多账号先看标签**：工具支持给每个账号打标签（如 `muse`=自用号、`user`=给用户用的号）、写备注；所有带 `--account` 的命令（以及 `push-videos --from/--to`）都可以用 **id / 昵称 / 唯一标签** 选择账号。标签/昵称匹配到多个账号时会报 `type: "input"` 并列出候选 id，此时改用 id。
8. **扫码登录需要用户参与**：`login qr` 只负责生成二维码；把 `qr_png_path` 图片或 `login_url` 发给用户扫，再 `login poll` 等结果。
   **国际版账号**：扫码后 `login poll` 可能返回 `state: "switch_site"`（不是错误，也不是登录成功）——工具已自动切到国际版并生成了**新的二维码**（`--tag/--note/--use` 会保留），把返回里新的 `login_url` / `qr_png_path` 再发给用户扫第二次、在手机上确认，然后再 `login poll`。这就是国际版账号在网页上“扫两次”的流程。若返回 `state: "site_loop"`，说明自动切站后仍被 48007 打回（工具已停止切换防死循环）：**不要再重复 `login qr` 重试**，按返回的 `hint` 改用 `login cookie --site intl` 导入国际版网页登录后的 Cookie，或告知用户该账号暂不支持网页/接口扫码登录。
9. 所有登录、查询和写操作返回里都有 `"site": "cn"`（国内版）或 `"site": "intl"`（国际版），表示**本次操作实际使用/目标账号的站点**；`account` 是账号摘要。
10. 请求的 B 站图片/封面 URL 可能过期，预览里的封面字段仅供确认，不要长期缓存。
11. **人工验证码不自动完成、不绕过，且禁止跨设备转发辅助页**：`login password` 与 `login sms-send --yes` 都要求人工验证码，固定流程是：`login captcha --site cn|intl` 预请求 → 在运行 `bili-muse` 的**同一台机器、同一个浏览器**打开返回的 `helper_html_path`（也可加 `--serve` 启动本地 HTTP 服务，支持自动刷新新 challenge 并回传参数）→ 点击「开始验证」并**人工完成**滑块/图形验证码 → 把页面显示的 `captcha_*` 参数 JSON 原样传给 `login password` 或 `login sms-send --yes`。**切勿把 `login-captcha.html` 作为附件转发到手机或其他设备**（跨 IP 或聊天软件预览预加载会提前消耗一次性 challenge，触发 `old challenge`），也不要刷新旧页；跨设备登录请改用 `login qr` 扫码。缺少参数、验证码过期或被服务端拒绝（`-105`）会返回 `type: "captcha_required"`（退出码 7）。
12. **密码 / 验证码 / 手机号不回显、不进日志、不进命令行参数**：`login password` 的用户名（邮箱或手机号）与密码、`login sms-send` / `login sms-verify` 的手机号与短信验证码，都不要在聊天里复述、不要写进标签/备注/日志，也不要作为命令行参数传入（CLI 会直接拒绝 `--password` / `--code` 等明文参数）。密码只能用 `--password-stdin`、环境变量 `BILI_MUSE_PASSWORD` 或交互终端不回显输入；短信验证码只能用 `--code-stdin`、`BILI_MUSE_SMS_CODE` 或交互终端不回显输入。手机号输出一律是脱敏形式（如 `138****8000`）。登录返回 `state: "verification_required"` 时表示 B 站要求二次验证，**当前未登录、未保存 Cookie**：把 `verification_url` 交给用户在浏览器完成，不要报告为已登录。

推荐给 muse 的人设提示：

> 涉及 B 站多账号、观看历史、私信、分享视频、收藏夹、稍后观看、评论、投稿时，使用云电脑上的 `bili-muse` 命令（工具目录见下）。
> 账号可以用标签选择（`muse` 自用号、`user` 用户号）；标签重名时用 `accounts list` 查 id 后用 UID 指定。
> 任何写操作先不带 `--yes` 预演，把 `preview.summary` 原样告诉用户，得到明确同意后加 `--yes` 执行（`login sms-send` 发的是真实短信，同样先预演）。
> 若报错里写明「已成功 N 项、不要重发已成功的项」，先核对状态，只补做失败的项，不要整批重发。
> 遇到 auth 错误就引导用户扫码登录（或国际版密码登录 / 国内版短信登录）；遇到 risk 错误就停下来说明原因；遇到 `captcha_required` 就让用户打开辅助页人工完成验证码，不要尝试绕过。
> 绝不复述或记录密码、邮箱、手机号、短信验证码和 Cookie。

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
<DIR>/bili-muse accounts list # {"ok": true, "count": 0, ...}
```

**本地状态目录**：`~/.bili-muse/`（可用环境变量 `BILI_MUSE_HOME` 改到别处；测试/验证时建议用临时目录，别碰真实账号）

| 文件 | 内容 |
|---|---|
| `accounts.json` | 全部已登录账号（`version: 1`，`active` 当前默认账号 id，`accounts` 以 UID 为键，含 `id/site/tags/note/profile/cookies/created_at/updated_at/saved_at`）。明文 Cookie，权限 0600；Windows 依赖用户目录 ACL —— 不要外传 |
| `credentials.json` | **仅当前 active 账号**的旧格式镜像（`version: 2`，`site/profile/cookies/saved_at`），兼容旧工具；active 为空时删除 |
| `pending_qr.json` | 待完成的扫码登录状态（含二维码 key、站点、会话 Cookie、待写入的 tags/note/activate） |
| `login-qr.png` | 最近一次 `login qr` 生成的二维码图片 |
| `pending_login.json` | 待完成的密码/短信登录临时状态：`kind: "captcha"`（`login captcha` 预请求的验证码 token、类型、站点、预登录辅助 Cookie）或 `kind: "sms"`（`login sms-send --yes` 成功后的 `captcha_key`、区号、站点、预登录辅助 Cookie、待写入的 tags/note/activate）。**不保存**密码、邮箱、手机号、短信验证码；验证码一次性，成功后清除 |
| `login-captcha.html` | `login captcha` 生成的本地静态人工验证码辅助页（只含一次性 token / gt / challenge 与官方极验或图片 URL，不含 Cookie）；每次 `login captcha` 覆盖，验证码被使用、`logout` 或清除待用状态时删除 |
| `frames/<bvid>/` | `watch-video` 按需截帧的默认输出目录（`{bvid}_p{page}_{seconds}s.jpg`；可用 `--out-dir` 改到别处） |

首次加载时如果只有旧的 `credentials.json` 而没有 `accounts.json`，会自动迁移成单账号记录（active=该账号，tags 为空）。

启动器等价于 `PYTHONPATH=<DIR> <DIR>/.venv/Scripts/python.exe -m bili_muse <参数>`（Unix 是 `.venv/bin/python`）。

---

## 2. 多账号与登录

支持两类账号，同一套命令自动处理：

- **国内版账号**（`site: "cn"`）：bilibili.com 普通账号。
- **国际版账号**（`site: "intl"`）：2026-08 重启的国际版 App 账号，走 bilibili.com 的 `OVERSEAS` 站点（Cookie `user_site=OVERSEAS`，登录请求参数 `x-bili-device-req-json` 里 `mobi_app: "web_i"`；国内版是 `web_cn`）。**不是 bilibili.tv / Bstation**，两套账号不通用。

多个账号可以**同时保存在本机**，互不覆盖；每个账号有自己的 `site`、`tags`、`note` 和 Cookie。

登录方式一览（都支持 `--tag/--note/--use`，写入同一套多账号）：

| 方式 | 站点 | 命令 | 说明 |
|---|---|---|---|
| 扫码登录（推荐，最稳） | cn / intl | `login qr` → `login poll` | §2.2 |
| 导入浏览器 Cookie | cn / intl | `login cookie` | §2.3 |
| 邮箱/手机号 + 密码登录 | intl（默认）/ cn | `login captcha --site intl` → `login password` | §2.4；需人工验证码；**没有**邮箱验证码登录 |
| 手机短信验证码登录 | cn | `login captcha --site cn` → `login sms-send` → `login sms-verify` | §2.5；发真实短信；需人工验证码 |

> 说明：B 站官方 Web 登录页只有“密码登录”和“短信验证码登录”两个标签，**不存在邮箱验证码登录接口/页面**，所以本工具不提供该选项（也不伪造）。国际版密码登录的账号输入框文案是 “Please enter email or phone”，即同一个接口接受**邮箱或手机号** + 密码；短信验证码登录仅用于国内版（`--site cn`）。

### 2.1 账号选择规则

命令里凡是不填账号的地方（`--account`、`push-videos` 的 `--from`/`--to`），按以下顺序解析：

1. **显式参数**：`--account <引用>` / `--from <引用>` / `--to <引用>`；
2. **环境变量** `BILI_MUSE_ACCOUNT`（可设成 id、昵称或唯一标签）；
3. **active 账号**（`accounts use` 切换的那个；首次登录的账号自动成为 active）。

`<引用>` 的匹配顺序：**账号 id（= UID）** → **昵称（忽略大小写）** → **唯一标签（忽略大小写）**。昵称或标签命中多个账号时报 `input` 错误并列出候选 id，不会随便挑一个。

- 新账号登录时**不会抢占**已有 active 账号，除非加 `--use`（MCP `use: true`）；当前没有任何 active 时，新登录的账号自动成为 active。
- 同一 UID 重新登录：更新 Cookie 与 `site`；`--tag` **合并**进已有标签（不传则保留原标签）；`--note` 不传则保留原备注，传了覆盖。
- 账号 id 就是 B 站 UID（`mid` / `DedeUserID`）。

### 2.2 扫码登录（推荐）

```text
1) <DIR>/bili-muse login qr [--site cn|intl] [--tag TAG ...] [--note TEXT] [--use]
   → {"ok": true, "action": "login_qr", "site": "cn",
      "login_url": "https://account.bilibili.com/...",
      "qr_png_path": "C:\\...\\.bili-muse\\login-qr.png", "expires_in_seconds": 180,
      "pending_account": {"tags": ["muse"], "note": "自用号", "activate": false}, "next": "..."}
   把 qr_png_path 的图片（或 login_url）发给用户，用 B 站手机客户端扫码并在手机上确认。
   --tag 可逗号分隔或重复传；--tag/--note/--use 是给“即将登录的这个账号”记录的，扫码成功后写入。

2) <DIR>/bili-muse login poll --wait 120
   → state 可能为：
      "pending_scan"         还没扫
      "scanned_wait_confirm" 已扫码，等用户在手机上点确认
      "confirmed"            登录成功（带 site、user: {mid, uname, level, vip}、account: {id, uname, site, tags, note}）
      "expired"              二维码过期（180 秒），重新 login qr
      "switch_site"          账号属于另一个版本（国内版 ↔ 国际版），工具已自动切站出**新码**（保留 pending_account），见下
      "site_loop"            已自动切过一次站仍被 48007 打回：停止自动切换（防死循环），见下
   等待超时仍未完成时返回 timed_out: true，再执行一次 login poll --wait 120 即可（同一个二维码有效期内）。
```

多账号登录示例：

```text
# 先登自己的号并设为默认（active），标签 muse
bili-muse login qr --site intl --tag muse --note "muse 自用号" --use
bili-muse login poll --wait 120

# 再登给用户用的号，标签 user；不加 --use，所以 active 仍是 muse 号
bili-muse login qr --tag user --note "用户账号"
bili-muse login poll --wait 120

bili-muse accounts list
```

**国际版账号的“扫两次”流程（工具自动完成切站）**

用国内版二维码扫到国际版账号时，B 站返回业务码 48007（“当前账号暂不支持在本版本登录”）。工具不当成失败，而是自动生成国际版二维码并返回（`--tag/--note/--use` 会保留，并在返回的 `pending_account` 里回显）：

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
  "next": "把新的 login_url / qr_png_path 发给用户再扫一次并确认；然后重新执行 bili-muse login poll --wait 120",
  "pending_account": {"tags": ["user"], "note": "用户号", "activate": true}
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

登录成功后 Cookie 写入 `accounts.json`；若该账号是 active，同时更新 `credentials.json` 镜像。国际版会自动保存 `user_site=OVERSEAS`，之后所有接口请求都带上它，并把默认 Referer 切到 `https://www.bilibili.com/?site=OVERSEAS&lang=en`。登录态通常可用数天，失效时任何命令都会返回 `type: "auth"`，重新走上面流程。

### 2.3 导入浏览器 Cookie（无手机在旁 / 扫码不可用时）

在电脑浏览器登录 bilibili.com → 开发者工具（F12）→ Application（应用）→ Storage → Cookies → `https://www.bilibili.com`，取以下字段（**至少前 3 个**）：

- `SESSDATA`
- `bili_jct`
- `DedeUserID`
- `DedeUserID__ckMd5`（建议带上）

写成 JSON 文件（推荐 JSON，避免 `;` 和转义问题）：

```json
{"SESSDATA":"...","bili_jct":"...","DedeUserID":"123456","DedeUserID__ckMd5":"..."}
```

**国际版账号**：先打开 `https://www.bilibili.com/?site=OVERSEAS&lang=en` 登录（或登录国际版后），同样取 `.bilibili.com` 下的这些 Cookie，并在 JSON / Cookie 字符串里带上 `user_site=OVERSEAS`（或命令加 `--site intl`）；不带 `user_site=OVERSEAS` 且不加 `--site intl` 会被当成国内版。命令的 JSON 输出会返回 `site: "intl"`，`accounts.json` / 镜像里会保存 `user_site=OVERSEAS`。

然后从标准输入喂给工具（同样支持 `--tag/--note/--use`）：

```powershell
# PowerShell（Windows）
Get-Content .\cookie.json -Raw -Encoding UTF8 | & "<DIR>\bili-muse.cmd" login cookie --tag user --note "用户号"

# 国际版：Cookie 里没有 user_site=OVERSEAS 时强制按国际版保存
Get-Content .\cookie.json -Raw -Encoding UTF8 | & "<DIR>\bili-muse.cmd" login cookie --site intl --tag muse --use
```

```bash
# bash / Linux / macOS
cat cookie.json | <DIR>/bili-muse login cookie --tag user
cat cookie.json | <DIR>/bili-muse login cookie --site intl --tag muse --use
```

工具会立刻调用 `nav` 校验（国际版请求带 `user_site=OVERSEAS`），返回 `logged_in: true`、`site`、`user`、`account` 才说明保存成功；Cookie 无效会返回退出码 3 的 auth 错误且不保存。输出里的 `credential_file` 指向实际写入的文件（active 账号是 `credentials.json`，非 active 账号是 `accounts.json`）。

### 2.4 国际版：邮箱 / 手机号密码登录（`login password`）

适用：国际版账号（`--site intl`，默认），用户名填**邮箱或手机号**；国内版账号也可以 `--site cn`（同一接口）。**没有邮箱验证码登录**——官方没有这个接口，这里用的是密码登录。

**前置：人工验证码（`login captcha`）**

`login password` 和 `login sms-send --yes` 都需要人工验证码参数。B 站这两个入口都强制极验（geetest）；工具不自动破解、不绕过，只负责预请求和透传：

```text
1) <DIR>/bili-muse login captcha --site intl
   → {"ok": true, "action": "login_captcha", "site": "intl", "captcha_type": "geetest",
      "captcha_token": "...", "captcha_gt": "...", "captcha_challenge": "...",
      "helper_html_path": "C:\\...\\.bili-muse\\login-captcha.html", "next": "..."}
   （--site 默认 cn；国际版密码登录要用 --site intl，国内版短信登录用 --site cn）
```

把 `helper_html_path` 交给用户，让用户**在本机浏览器打开**这个本地静态页面，人工完成滑块/图形验证码（`geetest` 用极验 3 的 `gt.js`，`geetest4` 用 `gt4.js`，其他类型按图形码显示图片、输入 5 位字符）。页面完成后会显示一段 `captcha_*` 参数 JSON（可点“复制参数 JSON”）：

| `captcha_type` | 需要的 `captcha_*` 参数（除 `captcha_token` 外） | 映射到 B 站表单字段 |
|---|---|---|
| `geetest`（极验 3） | `captcha_validate`、`captcha_seccode`、`captcha_challenge` | `token`、`validate`、`seccode`、`challenge` |
| `geetest4`（极验 4） | `captcha_lot_number`、`captcha_output`、`captcha_pass_token`、`captcha_gen_time` | `token`、`lot_number`、`captcha_output`、`pass_token`、`gen_time` |
| `img`（图形码） | `captcha_image_code`（图中 5 位字符） | `token`、`captcha` |

辅助页只连接 `static.geetest.com` 与官方图片接口 `api.bilibili.com/x/recaptcha/img`，不读取、不发送任何 Cookie。验证码**一次性有效**；过期或被服务端拒绝时返回 `type: "captcha_required"`（退出码 7），重新 `login captcha` 再让用户完成一次。

**密码登录**

```text
<DIR>/bili-muse login password --site intl --username "user@example.com" [--password-stdin] \
    --captcha-token TOKEN \
    [--captcha-type geetest --captcha-validate V --captcha-seccode S --captcha-challenge C] \
    [--tag muse --note "自用号" --use]
```

- **用户名**：`--username`，不填读环境变量 `BILI_MUSE_USERNAME`；国际版填邮箱或手机号（官方文案 “Please enter email or phone”）。
- **密码**：只从以下来源读取，**没有** `--password` 参数（传了会被直接拒绝，避免密码进入命令历史和 JSON 错误）：
  1. `--password-stdin`：从标准输入读密码（推荐脚本/管道用；只去掉结尾换行）；
  2. 环境变量 `BILI_MUSE_PASSWORD`；
  3. 交互终端下运行且以上都没提供时，用 `getpass` 不回显输入。
- **验证码参数**：`--captcha-type`（`geetest` / `geetest4` / `img`，不填按字段推断）+ 上表对应参数，全部来自 `login captcha` 辅助页。缺任何一个都会在**不访问网络**的情况下返回 `captcha_required`（退出码 7，`hint` 写明缺哪些参数并指向 `login captcha`）。
- **站点对应**：`login captcha --site intl` 的 token 不能用于 `--site cn`（反之亦然），拿错会直接 `input` 错误且不消费验证码。
- **`--tag/--note/--use`**：与扫码登录相同，成功后写入该账号（新账号默认不抢 active，`--use` 才切换；同 UID 合并更新标签/备注/Cookie）。国际版账号成功后强制写入 `user_site=OVERSEAS`。

示例（先设环境变量或交互输入，避免密码出现在命令里）：

```powershell
# PowerShell：交互终端下运行，未设 BILI_MUSE_PASSWORD 时会提示不回显输入密码
$env:BILI_MUSE_USERNAME = "user@example.com"
& "<DIR>\bili-muse.cmd" login password --site intl --captcha-token TOKEN `
    --captcha-type geetest --captcha-validate V --captcha-seccode S --captcha-challenge C `
    --tag muse --note "muse 自用号" --use
```

```bash
# bash 方式 A：从环境变量读密码（不要加 --password-stdin）
BILI_MUSE_USERNAME="user@example.com" BILI_MUSE_PASSWORD="..." \
  <DIR>/bili-muse login password --site intl \
  --captcha-token TOKEN --captcha-type geetest --captcha-validate V --captcha-seccode S --captcha-challenge C

# bash 方式 B：把密码从标准输入喂入（--password-stdin 优先于环境变量）
printf '%s' "$BILI_MUSE_PASSWORD" | BILI_MUSE_USERNAME="user@example.com" \
  <DIR>/bili-muse login password --site intl --password-stdin \
  --captcha-token TOKEN --captcha-type geetest --captcha-validate V --captcha-seccode S --captcha-challenge C
```

**真实流程（与官方前端一致，2026-12 核对）**

1. `GET https://passport.bilibili.com/x/passport-login/web/key?_=<毫秒时间戳>` 取 `{hash, key}`（`hash` 为 16 位 hex，`key` 为 RSA 公钥 PEM）；
2. 用 RSA PKCS#1 v1.5 加密 `hash + 明文密码`（UTF-8）再 base64（依赖 `pycryptodomex`，已列入 `requirements.txt` / `pyproject.toml`）；
3. `POST https://passport.bilibili.com/x/passport-login/web/login`，表单 `{source: "main_web", username, password: <密文>, go_url: "", ...验证码字段}`；请求复用同站点 `login captcha` 预请求保存的会话（buvid3/buvid4/b_nut 等）；
4. 成功判定：`code == 0` 且 `data.status == 0`。此时从 `data.url` 的 query 与本次会话的 Set-Cookie 汇总登录 Cookie（`SESSDATA`、`bili_jct`、`DedeUserID`、`DedeUserID__ckMd5` 等），再调 `nav` 校验、补齐 Cookie，写入多账号。

**返回与异常**

- 成功：`{"ok": true, "action": "login_password", "logged_in": true, "site": "intl", "user": {mid, uname, level, vip}, "account": {...}, "credential_file": "..."}`。
- `data.status != 0`（二次验证）：返回 `{"ok": true, "action": "login_password", "site": ..., "logged_in": false, "state": "verification_required", "verification_url": "...", "status": ..., "message": "..."}`，**不保存任何 Cookie/账号**；把 `verification_url` 交给用户在浏览器完成，之后可用 `login cookie` 导入浏览器里的 Cookie。B 站没返回 `url` 时 `verification_url` 为 `null`，`message` 会说明。
- `code == -105`（验证码错误/过期/被拒）：`type: "captcha_required"`，退出码 7，需重新 `login captcha`。
- `code == 0` 但 `data` 为空/缺失：`api` 错误（退出码 4），不保存。
- 其他业务码：`api` 错误（退出码 4），`message` 里服务端回显的邮箱/手机号/密码会被替换成 `***`。
- key 接口失败/公钥不完整/非法：`api` 错误（此时尚未提交登录，待用验证码保留）。
- HTTP 412 → `risk`（退出码 6）；HTTP ≥ 400 或网络异常 → `network`（退出码 5）。
- 验证码一旦提交给登录接口（无论结果）就清除 `pending_login.json` 与 `login-captcha.html`。
- 密码、邮箱/手机号只在本次命令内存中使用，**不写入任何文件、输出或错误消息**。

### 2.5 国内版：手机短信验证码登录（`login sms-send` → `login sms-verify`）

适用：国内版账号（`--site cn`）。国际版账号请用 §2.4 密码登录（`sms-send` 传 `--site intl` 会直接报 `input` 错误）。

```text
1) <DIR>/bili-muse login captcha --site cn
   → 同 §2.4，得到 helper_html_path；用户打开页面人工完成验证码（国内版接口 2027-01-02 实测返回 geetest；接口若返回 geetest4 或图形码，辅助页会按返回的 captcha_type 自动切换），把页面给出的 captcha_* 参数交回。

2) <DIR>/bili-muse login sms-send --tel 13800138000 [--cid 86] [--tag user --note "用户号" --use]
   （不带 --yes：只预演，不发短信、不访问网络、不需要验证码参数）
   → {"ok": true, "action": "login_sms_send", "site": "cn", "dry_run": true, "executed": false,
      "preview": {"summary": "向手机号 138****8000（区号 +86）发送 B 站短信登录验证码（真实短信，会消耗发送次数）",
                  "phone_masked": "138****8000", "cid": "86", "captcha_required": true},
      "pending_account": {"tags": ["user"], "note": "用户号", "activate": false}, "next": "..."}
   把 preview.summary 告诉用户；用户明确同意后：

   <DIR>/bili-muse login sms-send --tel 13800138000 --yes \
       --captcha-token TOKEN --captcha-type geetest4 --captcha-lot-number L \
       --captcha-output O --captcha-pass-token P --captcha-gen-time G
   → {"ok": true, "action": "login_sms_send", "site": "cn", "sent": true, "dry_run": false, "executed": true,
      "phone_masked": "138****8000", "cid": "86", "expires_in_seconds": 300, "resend_after_seconds": 60,
      "pending_account": {...}, "next": "..."}
   短信约 5 分钟内有效、60 秒后可重发。待用状态（pending_login.json，kind="sms"）只保存 captcha_key、区号、预登录会话和账号选项，不保存手机号。

3) 用户把收到的 6 位验证码交回后（验证码从 BILI_MUSE_SMS_CODE / --code-stdin / 交互终端不回显输入读取，没有 --code 参数）：
   <DIR>/bili-muse login sms-verify --tel 13800138000
   → 成功: {"ok": true, "action": "login_sms_verify", "logged_in": true, "site": "cn", "user": {...}, "account": {...}, "credential_file": "..."}
   → 二次验证: {"ok": true, "logged_in": false, "state": "verification_required", "verification_url": "...", ...}（不保存 Cookie）
```

说明：

- **手机号与区号**：`--tel` 只填数字（不含 `+`、空格、横线），最长 15 位；不填读 `BILI_MUSE_TEL`。`--cid` 默认 `86`（中国大陆，此时必须是 `1[3-9]` 开头的 11 位手机号）；非大陆号码填对应区号（1–4 位数字，如 `852`、`1`），只要求纯数字且 ≤ 15 位，并原样作为 `cid` 提交。所有输出/预览/错误里手机号只显示脱敏形式（如 `138****8000`、`912*4567`）。
- **预演与确认**：`login sms-send` 是写操作（发真实短信）。不带 `--yes` 只预演：不访问网络、不需要验证码参数、不发短信，返回 `preview.summary`（含脱敏手机号）。只有用户明确同意后加 `--yes` 且带齐人工验证码参数才真正发码；缺参数/失效同样返回 `captcha_required`（退出码 7）。
- **发码与登录表单**（与官方前端一致）：发码 `POST /x/passport-login/web/sms/send`，表单 `{source: "main_web", tel, cid, ...验证码字段}`（**不含** `go_url`），成功返回 `data.captcha_key`；登录 `POST /x/passport-login/web/login/sms`，表单 `{source, captcha_key, cid, tel, code, go_url: ""}`。请求复用 `login captcha` 预请求的会话，并把发码响应新下发的辅助 Cookie 写回待用状态。
- **标签/备注**：不能包含完整手机号（会写入 `accounts.json`），误传会直接 `input` 错误并提示改用脱敏写法；`--tag/--note/--use` 在 `sms-send` 时记录到待用状态，`sms-verify` 成功后生效（新账号默认不抢 active，`--use` 才切换；同 UID 合并更新）。
- **`sms-verify` 的手机号**：待用状态不保存手机号，所以必须再传 `--tel`（或 `BILI_MUSE_TEL`）；工具用发码时记录的 `cid` 校验该手机号，并提交给登录接口。
- **验证码规则**：必须是 6 位数字；没有待完成的短信登录、待用状态是 `captcha` 或不是国内版时直接 `input` 错误（不联网、不消费待用状态）。
- **失败与待用状态**：
  - 验证码错误/过期等业务错误（`code != 0` 且不是 `-105`）：`api` 错误（退出码 4），**保留待用状态**，核对用户收到的 6 位验证码后可重试（5 分钟内有效）；服务端消息里回显的手机号/验证码会被替换为 `***`。
  - `-105`：验证码/风控参数失效，清除待用状态并返回 `captcha_required`（退出码 7），需重新 `login captcha --site cn` + `login sms-send --yes`。
  - `code == 0` 后（成功、二次验证 `data.status != 0`、或 `data` 为空报错）服务端已消费本次验证码，一律清除 `pending_login.json` 与 `login-captcha.html`。
  - 网络异常/HTTP 412 等发生在提交前或结果未知时：网络错误不改变待用状态，可重试；412 为 `risk`（退出码 6）。
- 成功后按 §2.1 写入多账号，`site` 固定 `cn`（不写 `user_site`）；手机号、短信验证码不会写入任何文件、输出或错误消息。

### 2.6 多账号管理命令 `accounts`

只改本地状态，不访问 B 站，**不需要 `--yes`**。输出同样不含 Cookie。

```text
bili-muse accounts list                              # 列出全部账号（id/uname/site/tags/note/active/mid/updated_at）
bili-muse accounts use <账号>                        # 设为 active，并更新 credentials.json 镜像
bili-muse accounts tag <账号> --add 学习,self        # 加标签（可重复传，逗号分隔）
bili-muse accounts tag <账号> --remove self          # 删标签
bili-muse accounts tag <账号> --set "muse,学习"      # 替换标签；--set "" 清空
bili-muse accounts remove <账号>                     # 移除某个账号（若是 active 则 active 变空，不自动提拔其他账号）
```

`accounts tag` 的 `--set` 不能与 `--add` / `--remove` 同时用；`--add` 与 `--remove` 可以同时用（先加后删）。`accounts list` 输出示例：

```json
{
  "ok": true, "action": "accounts_list", "active": "10001", "count": 2,
  "accounts": [
    {"id": "10001", "uname": "Alice", "site": "intl", "tags": ["muse"], "note": "自用号", "active": true, "mid": "10001", "updated_at": 1798743643},
    {"id": "10002", "uname": "Bob", "site": "cn", "tags": ["user"], "note": "用户号", "active": false, "mid": "10002", "updated_at": 1798743643}
  ],
  "site": "intl",
  "account": {"id": "10001", "uname": "Alice", "site": "intl", "tags": ["muse"], "note": "自用号"}
}
```

### 2.7 退出 / 切换账号

```text
bili-muse whoami [--account <账号>]                  # 查看当前/指定账号登录信息 {mid, uname, level, vip} + account 摘要
bili-muse logout                                     # 只移除当前 active 账号（其他账号保留，active 变空，不自动提拔）
bili-muse logout --account <账号>                    # 只移除指定账号
bili-muse logout --all                               # 清空本机保存的全部账号（同时清 pending_qr、pending_login 与 login-captcha.html）
bili-muse accounts use <账号>                        # 把某个账号切回 active
```

`logout` 无参清掉 active 后，剩下的账号仍可通过 `--account <账号>` / `BILI_MUSE_ACCOUNT` 使用，或先 `accounts use` 提拔为 active。`--all` 与 `--account` 不能同时用。任何形式的 `logout` 都会清除待完成的扫码/验证码/短信登录状态（`pending_qr.json`、`pending_login.json`、`login-captcha.html`）。

---

## 3. 命令速查

| 命令 | 作用 | 是否写操作 |
|---|---|---|
| `login qr [--site cn\|intl] [--tag ...] [--note ...] [--use]` / `login poll` / `login cookie [--site cn\|intl] [--tag ...] [--note ...] [--use]` | 登录账号（多账号、标签、备注；`login poll` 遇 48007 自动切站出新码并保留账号选项） | 否 |
| `login captcha [--site cn\|intl]` | 预请求一次登录人工验证码（极验/图形码）并生成本地静态辅助页 `login-captcha.html`（默认 `cn`；不自动破解） | 否 |
| `login password [--site intl\|cn] --username U [--password-stdin] [--captcha-* ...] [--tag ...] [--note ...] [--use]` | 密码登录：默认国际版（用户名填邮箱或手机号）；密码只从 stdin / `BILI_MUSE_PASSWORD` / 交互终端读取 | 否（需人工验证码） |
| `login sms-send --tel T [--cid 86] [--captcha-* ...] [--tag ...] [--note ...] [--use] [--yes]` | 国内版短信登录第一步：发送短信验证码（**真实短信**；不加 `--yes` 只预演，不发短信、不需要验证码） | **是** |
| `login sms-verify --tel T [--code-stdin]` | 国内版短信登录第二步：用 6 位短信验证码完成登录（验证码只从 stdin / `BILI_MUSE_SMS_CODE` / 交互终端读取） | 否 |
| `accounts list\|use\|tag\|remove` | 本地多账号管理（标签/备注/默认账号/移除） | 否（只改本地状态） |
| `whoami [--account A]` / `logout [--account A] [--all]` | 查看登录信息 / 退出 | 否 |
| `history [--account A] [--limit 30] [--type archive\|all\|live\|article]` | 读取账号自己的观看历史 | 否 |
| `favorites list [--account A]` | 列出账号自己的收藏夹 | 否 |
| `favorites create --title T [--intro I] [--private] [--account A] [--yes]` | 创建收藏夹 | 是 |
| `favorites add --bvid BV... (--folder T \| --folder-id ID) [--account A] [--yes]` | 把 1–20 个视频加入收藏夹 | 是 |
| `favorites remove --bvid BV... (--folder T \| --folder-id ID) [--account A] [--yes]` | 从收藏夹移除 1–20 个视频 | 是 |
| `watch-later list [--account A]` | 列出账号自己的稍后观看 | 否 |
| `watch-later add --bvid BV... [--account A] [--yes]` | 把 1–20 个视频加入稍后观看 | 是 |
| `watch-later remove --bvid BV... [--account A] [--yes]` | 从稍后观看移除 1–20 个视频 | 是 |
| `push-videos --to TARGET --bvid BV... [--via dm\|favorite\|watch-later] [选项] [--yes]`（别名 `recommend`） | 统一推送：私信分享卡片 / 目标账号收藏夹 / 目标账号稍后观看 | 是 |
| `send-dm --to UID --text TEXT [--account A] [--yes]` | 给指定 UID 发文字私信 | 是 |
| `share-video --bvid BV --to UID [--text 附言] [--account A] [--yes]` | 把视频以分享卡片私信发给指定 UID | 是 |
| `reply-comment --bvid BV --text TEXT [--parent RPID] [--root RPID] [--account A] [--yes]` | 在视频下发评论 / 回复评论 / 楼中楼 | 是 |
| `upload-video --file F --title T --cover C --tid ID --tags "a,b" [--desc ...] [--account A] [--yes]` | 上传视频并投稿 | 是 |
| `mcp` | 以 MCP stdio server 运行（25 个工具） | — |

说明：
- 登录新命令的完整流程、验证码参数与返回示例见 §2.4（国际版密码登录）与 §2.5（国内版短信登录）；`login captcha` 返回的 `helper_html_path` 是本地静态辅助页，由用户自己在浏览器打开人工完成验证码，工具不启动/不控制浏览器。
- `--bvid` 既可以传 `BV1xx411c7mD`，也可以直接传视频链接（自动提取 BV 号）；新命令的 `--bvid` 可以**重复传**或**逗号分隔**（自动去重，单次最多 20 个；`share-video` 仍只收一个）。
- 老命令 `send-dm` / `share-video` / `reply-comment` / `upload-video` 的 `--to` / `--parent` / `--root` 仍只收纯数字 UID；`push-videos --to` 额外支持本地账号 id / 昵称 / 唯一标签。
- `--account` 不填时按 §2.1 的规则（环境变量 `BILI_MUSE_ACCOUNT` → active）选账号。

### 3.1 history —— 读取账号自己的观看历史（只读）

```text
history [--account A] [--limit 30] [--type archive|all|live|article]
```

- 调用 `GET https://api.bilibili.com/x/web-interface/history/cursor`，用当前/指定账号自己的 Cookie；**只能读该账号自己的历史**。
- `--limit` 默认 30，范围 1–100；`--type` 默认 `archive`（稿件），可选 `all` / `live` / `article`。`archive` 模式会过滤掉 `business` 不是 `archive` 的条目（如直播），并在需要时自动多取几页凑够 `limit`（每页最多 30 条）。
- 返回 `items`（每条含 `bvid/aid/business/title/author/author_mid/cover/duration/progress/finished/view_at/uri/tag_name`）和 `cursor`（`max/view_at/business`）。`finished` 判定：`progress < 0` 或 `progress >= duration` 为 `true`。
- `has_more: true` 表示在达到 `limit` 时接口游标还有下一页；`cursor` 是最后一页返回的游标，仅作参考（0.3.0 **不支持**从自定义游标继续翻页，需要更多历史时调大 `--limit`，上限 100）。

输出示例（节选）：

```json
{
  "ok": true, "action": "history", "site": "cn",
  "account": {"id": "10002", "uname": "Bob", "site": "cn", "tags": ["user"], "note": "用户号"},
  "count": 2, "limit": 30, "type": "archive", "has_more": false,
  "items": [
    {"bvid": "BV1xx411c7mD", "aid": 170001, "business": "archive", "title": "视频一", "author": "UP主A",
     "author_mid": 7, "cover": "http://...", "duration": 120, "progress": -1, "finished": true,
     "view_at": 3000, "uri": "u1", "tag_name": null}
  ],
  "cursor": {"max": 170001, "view_at": 3000, "business": "archive"}
}
```

典型用法：先 `history --account user --limit 30` 看用户最近在看什么，再决定推荐哪些视频，最后用 `push-videos` 推送（预演 → 用户确认 → `--yes`）。

### 3.2 favorites —— 收藏夹（只能操作登录账号自己的收藏夹）

B 站接口只允许操作**当前登录账号自己**的收藏夹。因此 `favorites *` 的 `--account` 必须是本机已登录的账号（不填就是默认账号），**不能**对别的 UID 的收藏夹写入。

```text
favorites list [--account A]
favorites create --title "学习计划" [--intro "每周学习"] [--private] [--account A] [--yes]
favorites add    --bvid BV1 --bvid BV2  --folder "学习计划" [--account A] [--yes]
favorites add    --bvid BV1,BV2         --folder-id 880       [--account A] [--yes]
favorites remove --bvid BV1             --folder "学习计划"   [--account A] [--yes]
```

- `list`（只读）返回 `uid`、`count`、`folders: [{id, title, intro, media_count, private}]`。默认收藏夹等账号自带收藏夹也会列出。
- `create`：标题 ≤ 40 字，简介 ≤ 200 字；默认公开，`--private` 私有；默认预演，预览 `preview.folder` / `preview.owner`，加 `--yes` 才创建。注意：`create` 不会查重，重复执行可能创建同名收藏夹；想“不存在就建、存在就复用”用 `push-videos --via favorite --folder ...`。
- `add` / `remove`：每次 1–20 个视频。`--folder` 按标题匹配（先精确、再不区分大小写；有多个同名收藏夹时报 `input` 错误并给出 id，改用 `--folder-id`）；`--folder-id` 必须存在且为正整数；两个参数在 CLI 里互斥。默认预演，`--yes` 才提交。
  - 加入用 `fav/resource/deal`（`rid=aid, type=2, add_media_ids=<收藏夹ID>, csrf`），逐条进行，每条间隔约 1 秒；中途失败会按 §0.3 报「已成功 N 项、不要重发」。
  - 移除用 `fav/resource/batch-del`（`media_id=<收藏夹ID>, resources=aid:2,...`），一次提交整批。
  - `favorites add` 的 `result` 含 `folder`、`videos`、`added_count`、`items`；`favorites remove` 含 `removed_count`、`items`（`status: "removed"`）。
- 请求里会带 `csrf`（来自 Cookie 的 `bili_jct`），但输出与错误信息绝不包含它。

### 3.3 watch-later —— 稍后观看（只能操作登录账号自己的）

```text
watch-later list   [--account A]
watch-later add    --bvid BV1,BV2 [--account A] [--yes]
watch-later remove --bvid BV1,BV2 [--account A] [--yes]
```

- `list`（只读）返回 `items: [{bvid, aid, title, author, author_mid, cover, duration, progress, finished, add_at, cid}]`。
- `add` / `remove`：每次 1–20 个视频，默认预演，`--yes` 才提交；逐个调用 `x/v2/history/toview/add` 或 `/del`（表单 `aid` + `csrf` + `viewed: "false"`），每条间隔约 1 秒。
- 中途失败同样会标明已成功项、提示不要重发；`result` 含 `added_count` / `removed_count` 与 `items`（`status: "added"` / `"removed"`）。

### 3.4 push-videos（别名 recommend）—— 统一推送

把一组视频按学习计划推给用户账号。**三种方式共用这一个入口**：

```text
push-videos --to TARGET --bvid BV1 --bvid BV2 [--via dm|favorite|watch-later] [选项] [--yes]
recommend   --to TARGET --bvid BV1,BV2 --via favorite --folder "学习计划" --intro "每周学习" --private
```

公共参数：

| 参数 | 说明 |
|---|---|
| `--to TARGET` | 目标：本地账号 id / 昵称 / 唯一标签，或纯数字 UID。`favorite` / `watch-later` 的目标必须是本机已登录账号（纯数字 UID 若不在本机账号里只适用于 `dm`） |
| `--bvid BV` | 视频 BV 号或链接，可重复传或逗号分隔；自动去重；**单次最多 20 个** |
| `--via` | `dm`（默认，私信分享卡片）/ `favorite`（目标账号收藏夹）/ `watch-later`（目标账号稍后观看） |
| `--yes` | 确认执行；不加只预演 |
| `--from A` | 仅 `dm`：发送账号。不填时：`BILI_MUSE_ACCOUNT` → 唯一带 `muse` 标签的账号 → active 账号 |
| `--text TEXT` | 仅 `dm`：先发一条文字私信（可选） |
| `--card-note TEXT` | 仅 `dm`：分享卡片附言（`headline`，可选） |
| `--folder TITLE` | 仅 `favorite`：收藏夹名称；**不存在会自动创建**，同名（精确或忽略大小写唯一匹配）则复用 |
| `--folder-id ID` | 仅 `favorite`：指定已有收藏夹 ID（必须存在；同时给 `--folder` 时标题必须一致） |
| `--intro TEXT` | 仅 `favorite`：自动创建收藏夹时的简介（≤ 200 字） |
| `--private` | 仅 `favorite`：自动创建收藏夹时设为私有 |

参数组合校验（不合法直接 `input` 错误，不会发任何请求）：`--folder/--folder-id/--intro/--private` 只能用于 `favorite`；`--text/--card-note` 只能用于 `dm`；`--from` 只能用于 `dm`；`favorite` 必须给 `--folder` 或 `--folder-id`；`watch-later` 不接受 `--folder*`/`--intro`/`--private`。

**方式 1：`--via dm`（默认）——私信分享卡片**

- 目标 `--to` 可以是本地账号引用，也可以是任意纯数字 UID（不在本机保存也能发）。
- 发送账号解析：`--from` 显式指定优先；否则若设置了环境变量 `BILI_MUSE_ACCOUNT` 用它；否则若恰好有**一个**带 `muse` 标签的账号用它；否则用当前 active 账号。
- 预演（不带 `--yes`）真实查询目标名片和视频信息，返回 `preview.via="dm"`、`sender`、`target: {uid, name, face}`、`videos`（bvid/aid/title/author）、`text`、`card_note`、`cards`（完整的 `msg_type=7` 卡片结构）、`message_count`，以及 `preview.summary`。
- `--yes` 执行：先发可选文字私信（`msg_type=1`, `{"content": text}`），再按顺序逐个发视频分享卡片（`msg_type=7`，`source=5`、`id=aid`、`bvid`、`title`、`author`、`thumb`、`url`、`headline=card_note`）；**每条消息之间间隔约 1 秒**（文字→第一张卡片也间隔）。中途失败按 §0.3 保留原错误类型并列出已成功项（如文字私信、前几个视频），不重试、不重发。
- 执行成功 `result`：`via`、`sender`、`target`、`total_videos`、`succeeded_videos`、`text_sent`、`text_msg_key`、`msg_keys`、`videos: [{bvid, aid, title, msg_key}]`。

**方式 2：`--via favorite` —— 目标账号的收藏夹**

- 目标必须是本机已登录账号（`--to` 用 id / 昵称 / 唯一标签，或其数字 UID；极简：直接 `--to user`）。工具用**目标账号自己的凭据**操作其收藏夹，不能操作别人的。
- 预演会列出目标账号已有收藏夹并判断：`preview.via="favorite"`、`owner`（目标账号摘要）、`target`、`folder`（新建时 `id: null`，复用时为现有收藏夹）、`folder_exists`、`will_create_folder`、`videos`；`preview.summary` 会明确写“创建收藏夹《…》（私有/公开）并加入 N 个视频”或“把 N 个视频加入账号 …的收藏夹《…》（ID …）”。
- `--yes` 执行：需要新建时先 `fav/folder/add` 创建（`title/intro/privacy/cover/csrf`），然后逐个 `fav/resource/deal` 加入视频，视频之间间隔约 1 秒。中途失败时，已创建的收藏夹**不会回滚也不会重复创建**，错误里会把“创建收藏夹《…》（ID …）”列为已成功项。
- 执行成功 `result`：`via`、`owner`、`target`、`folder`、`folder_created`、`total_videos`、`succeeded_videos`、`videos: [{bvid, aid, title, status: "added"}]`。

**方式 3：`--via watch-later` —— 目标账号的稍后观看**

- 目标同样必须是本机已登录账号，用目标账号自己的凭据操作。
- 预演返回 `preview.via="watch-later"`、`owner`、`target`、`videos`。
- `--yes` 执行：逐个调用 `x/v2/history/toview/add`，视频之间间隔约 1 秒；中途失败语义同上。
- 执行成功 `result`：`via`、`owner`、`target`、`total_videos`、`succeeded_videos`、`videos`（`status: "added"`）。

**部分失败示例**（`--via dm`，文字私信 + 第 1 个视频成功，第 2 个视频失败）：

```json
{
  "ok": false,
  "error": {
    "type": "api",
    "code": 12025,
    "message": "B 站接口返回错误（12025：发送过于频繁）（推送视频私信已成功 2 项：文字私信、《测试视频一》（BV1xx411c7mD）；失败在：《测试视频二》（BV1GJ411x7h7）。不要重发已成功的项）",
    "hint": "先核对账号里的实际状态，只补做未成功的项；…",
    "detail": "{'succeeded': ['文字私信', '《测试视频一》（BV1xx411c7mD）'], 'failed': '《测试视频二》（BV1GJ411x7h7）', 'original_detail': None}"
  }
}
```

第一条就失败时不会包装成部分失败，直接返回原始错误。`error.detail` 在 JSON 里是字符串（CLI 统一把 detail 序列化并截断到 500 字），请以 `message` 里的“已成功/失败在”和 `detail` 中的 `succeeded` 为准。

**幂等性提醒**：`dm` 重发可能给对方发重复私信；`favorite` 复用收藏夹时重复加入同一视频可能被 B 站忽略或产生重复项；`watch-later` 加入是幂等的。任何失败后先看结果/列表再决定补发哪些，**不要原样重跑整批**。

### 3.5 send-dm —— 发文字私信

```text
send-dm --to 42 --text "你好，视频已收到" [--account A]           # 预演
send-dm --to 42 --text "你好，视频已收到" [--account A] --yes     # 真正发送
```

预演输出：

```json
{
  "ok": true,
  "action": "send_dm",
  "site": "cn",
  "account": {"id": "10001", "uname": "Alice", "site": "cn", "tags": ["muse"], "note": ""},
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

执行成功：`result` 含 `msg_key`、`receiver_uid`、`receiver_name`。`target.name` 查不到时是 `null`（不影响发送，UID 仍有效）。

### 3.6 share-video —— 把视频以分享卡片发给别人

B 站没有单独的“转发给好友”接口：给别人转发视频，实际是发一条 **`msg_type=7` 的视频分享卡片私信**（`source=5`、`id=aid`、带 `bvid`）。给一个视频用 `share-video`；一次推多个/按计划推用 `push-videos --via dm`。

```text
share-video --bvid BV1GJ411x7h7 --to 42 [--text "看看这个"] [--account A]        # 预演
share-video --bvid https://www.bilibili.com/video/BV1GJ411x7h7 --to 42 --text "看看这个" --yes
```

`--text` 可选，作为卡片上的附言（接口字段 `headline`）。卡片里的标题/UP 主/封面来自视频信息接口，发送时由 B 站客户端渲染。执行成功 `result` 含 `msg_key`、`receiver_uid`、`receiver_name`、`bvid`、`video_title`。

### 3.7 reply-comment —— 发评论 / 回复评论 / 楼中楼

三种模式由参数决定：

| 目的 | 参数 |
|---|---|
| 在视频下发一条新评论 | 不填 `--parent`、`--root` |
| 回复某条评论（主楼） | `--parent <该评论 rpid>`（`root` 自动等于 `parent`） |
| 回复楼中楼里的某条回复 | `--root <根评论 rpid> --parent <被回复的那条 rpid>` |

```text
reply-comment --bvid BV1GJ411x7h7 --text "前排支持" [--account A]                  # 预演：视频下评论
reply-comment --bvid BV1GJ411x7h7 --text "说得对" --parent 123456789 [--account A] # 预演：回复评论
reply-comment --bvid BV1GJ411x7h7 --text "补充一句" --root 123 --parent 456 --account A
reply-comment ... --yes                                                          # 真正发送
```

预演 `preview`：`summary`、`video: {bvid, aid, title, author}`、`comment: {text, root, parent}`。执行成功：`result` 含 `rpid`（新评论 ID）、`root`、`parent` 等。`--parent` 或 `--root` 只填数字；`--root` 单独填会报参数错误。评论内容原样发送，不要加多余引号。

### 3.8 upload-video —— 上传视频并投稿

需要视频文件、封面图片都在云电脑本地。`<DIR>/bili-muse` 不限制当前目录，文件路径可以是相对路径或绝对路径。

```text
upload-video --file D:\videos\clip.mp4 --cover D:\videos\cover.jpg ^
  --title "我的新视频" --tid 160 --tags "日常,生活" ^
  --desc "简介文字" [--account A]                    # 预演（Windows cmd 换行符为 ^；bash 用 \）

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
| `--account` | 否 | 用哪个账号投稿（id / 昵称 / 唯一标签） |

预演 `preview.video` 会回显 `file`（绝对路径）、`size_bytes`、`size_human`、`title`、`page_title`、`desc`、`tid`、`tags`、`cover`、`cover_image`（封面格式与宽高，预演阶段就会校验图片可读）、`original`、`source`、`no_reprint`——确认无误后再加 `--yes`。

注意：
- 真正上传走的是「分片上传 + 封面/元数据提交」完整流程，**可能耗时数分钟**（取决于视频大小和云电脑上行带宽）。调用方/agent 给这个命令的超时建议 ≥ 10 分钟。
- 提交成功只代表进入 B 站审核，审核通过后视频才对外可见；审核不通过/需要补充信息等要在 B 站创作中心处理。
- 上传前可能要求账号已完成实名认证等前置条件，不满足时接口会报错，按 `error.message` 转告用户。
- 需要明确的边界：`bvid` 只有在 B 站明确返回后才有值；拿不到时 `result` 里可能只有 `file`/`size_bytes`，把整个 JSON 原样转告用户。

### 3.8.1 watch-video —— 解析视频链接、提取 AI 字幕与按需截帧

收到用户的视频链接或 B 站分享文本（支持 BV 号、av 号、`bilibili.com` 正链、`b23.tv` / `bili2233.cn` 短链及 `?p=N` 分 P）时使用。**只读远端接口**（截帧时往本地写 JPG），不需要 `--yes`。

```text
watch-video "【标题-哔哩哔哩】 https://b23.tv/xxxx" [--account A]          # 拉元数据 + AI 字幕（默认不截帧）
watch-video BV1GJ411x7h7 --lang ai-zh --page 2 [--account A]             # 指定字幕语言与分 P
watch-video BV1GJ411x7h7 --at 00:05,01:30 [--out-dir D:\tmp\frames]      # 按时间点截帧（最多 8 帧）
watch-video BV1GJ411x7h7 --frames 4 [--account A]                        # 均匀截取 4 帧（1–8，与 --at 互斥）
```

- **AI 字幕需要登录 Cookie**：未登录时仍正常返回视频元数据，但 `subtitle` 为 `{"available": false, "reason": "login_required", "need_login": true, ...}`；登录后默认按 `ai-zh` > 其他中文 AI > 手动中文 > 其他 AI > 第一条选择。
- **截帧策略（零新增必装依赖）**：优先按 `BILI_MUSE_FFMPEG` 环境变量 → `PATH` 中的 `ffmpeg` → 可选 `imageio_ffmpeg` 探测本机 ffmpeg 抽取 480p DASH 帧（`low_res: false`）；未安装或任意一帧失败时自动整批回退到免登录 `videoshot` 雪碧图裁剪（160×90，`low_res: true`，附 `actual_seconds`）。
- 暂不支持番剧/课程链接（`/bangumi/play/ep...` / `ss...`），传入会明确返回 `InputError`。

### 3.8.2 im —— 私信增强（会话列表 / 读消息 / 发图片 / 撤回）

```text
im sessions [--limit 20] [--account A]                                   # 只读：最近私信会话列表（1–50）
im messages --uid 123456 [--limit 20] [--begin-seqno 0] [--account A]    # 只读：拉取并解码会话消息（1–100）
im send-image --to 123456 --image D:\pic.png [--account A]               # 预演：校验本地图片（不上传、不发送）
im send-image --to 123456 --image D:\pic.png --yes [--account A]         # 真正上传（upload_bfs）并发送（msg_type=2）
im revoke --to 123456 --msg-key 7000123456 [--account A]                 # 预演：撤回私信（限 2 分钟内）
im revoke --to 123456 --msg-key 7000123456 --yes [--account A]           # 真正撤回（msg_type=5）
```

- `im messages` 按消息序号/时间**升序**输出，自动解码文本、图片、视频卡片、撤回（`msg_status=1` 或 `msg_type=5`）、系统通知及未知类型，`msg_key` 统一转字符串防大整数精度丢失。
- `im send-image` 支持 JPEG / PNG / WEBP / GIF，上限 20MB；预演阶段不上传图片、不发消息。
- `im revoke` 仅可撤回自己 2 分钟内发出的私信。

### 3.9 mcp —— MCP stdio server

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

Linux/macOS 把 `command` 换成 `<DIR>/.venv/bin/python`、`PYTHONPATH` 换成 `<DIR>` 即可。可选环境变量 `BILI_MUSE_HOME` 指定状态目录、`BILI_MUSE_ACCOUNT` 指定默认账号。

**MCP 工具（30 个）**：

| 类别 | 工具 |
|---|---|
| 登录/账号 | `login_qr_start`（可选 `site`、`tags`、`tag`、`note`、`use`）、`login_qr_poll`、`login_captcha`（`site` 默认 `cn`）、`login_password`、`login_sms_send`（写操作，带 `confirmed`）、`login_sms_verify`、`accounts_list`、`accounts_use`、`accounts_tag`、`accounts_remove`、`logout`、`whoami` |
| 只读查询 | `watch_video`（`video`、`lang`、`page`、`at`、`frames`、`out_dir`、`account`）、`im_sessions`、`im_messages`、`history`（`limit`、`type`、`account`）、`favorites_list`、`watch_later_list` |
| 写操作（带 `confirmed`，默认 `false`=只预演） | `push_videos`、`favorites_create`、`favorites_add`、`favorites_remove`、`watch_later_add`、`watch_later_remove`、`send_dm`、`share_video`、`im_send_image`、`im_revoke`、`reply_comment`、`upload_video`、`login_sms_send` |

- 所有旧工具（`whoami`、`send_dm`、`share_video`、`reply_comment`、`upload_video`）都新增可选 `account` 参数（id / 昵称 / 唯一标签）。
- `login_qr_start` 不传 `tags/tag/note/use` 时行为与旧版完全一致；传了则在扫码成功后写入该账号的标签/备注，`use: true` 设为 active；`switch_site` 时这些选项会保留。
- `login_captcha`：参数 `site`（`cn` 默认 / `intl`）；返回 `helper_html_path`、`captcha_token`、`captcha_type` 等。让用户在本机浏览器打开 `helper_html_path` 人工完成验证码，再把页面显示的 `captcha_*` 参数原样交给下一步。
- `login_password`：必填 `username`、`password`（`site` 默认 `intl`，`cn` 也走同一接口）；可选 `captcha_type`、`captcha_token`、`captcha_validate`、`captcha_seccode`、`captcha_challenge`、`captcha_lot_number`、`captcha_output`、`captcha_pass_token`、`captcha_gen_time`、`captcha_image_code`，以及 `tags` / `tag` / `note` / `use`。`password` 只用于本次登录请求，工具返回、错误和日志都不回显，也不落盘；缺 `captcha_*` 或验证码失效返回 `captcha_required`。
- `login_sms_send`：必填 `tel`；可选 `cid`（默认 `86`）、`captcha_*`、`tags` / `tag` / `note` / `use`、`confirmed`（默认 `false`）。`confirmed` 不为 `true` 时只返回预演（脱敏手机号，不发短信、不访问网络、不需要验证码）；用户明确同意后传 `confirmed: true` 并带齐 `captcha_*` 才真正发送短信。
- `login_sms_verify`：必填 `tel`、`code`（6 位数字）；无其它参数。`code` 绝不回显；成功后写入多账号并返回 `account` 摘要。
- 新登录工具同样遵守统一错误信封：`captcha_required` 时 `isError: true`、`error.type = "captcha_required"`（CLI 对应退出码 7）；`state: "verification_required"` 时不是错误，但 `logged_in: false`、未保存 Cookie。
- `push_videos` 参数：`to`（必填）、`bvids`（数组）或 `bvid`（单个/逗号分隔字符串）、`via`（`dm` 默认 / `favorite` / `watch-later`）、`from_account`（别名 `from`，仅 dm）、`text`、`card_note`（仅 dm）、`folder`、`folder_id`、`intro`、`private`（仅 favorite）、`confirmed`。
- `favorites_add/remove`、`watch_later_add/remove` 同样接受 `bvids`（数组）或 `bvid`（字符串），以及 `folder` / `folder_id`（收藏夹）和 `account`。
- 用户明确同意后，写工具传 `confirmed: true`。工具返回的 `content[0].text` 就是和 CLI 相同的 JSON（含 `site`、`account` 字段）；出错时 `isError: true`，文本仍是统一的 `{"ok": false, "error": ...}` JSON。
- `login_qr_poll` 返回 `state: "switch_site"` 时，把返回里的新 `login_url` / `qr_png_path` 发给用户再扫一次（国际版账号流程，`pending_account` 会保留）。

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
| 7 | 需要人工完成验证码（`CaptchaRequiredError`，`type: "captcha_required"`）：缺少 `captcha_*` 参数、验证码过期或被服务端拒绝（`-105`）；不自动破解、不绕过 |
| 130 | 被 Ctrl+C 中断 |

错误信封：

```json
{"ok": false, "error": {"type": "auth", "code": -101, "message": "登录态无效或已过期", "hint": "重新执行 bili-muse login qr 扫码..."}}
```

`captcha_required` 错误信封示例（缺验证码参数时不访问网络）：

```json
{"ok": false, "error": {"type": "captcha_required", "code": null, "message": "需要先完成人工验证码（国际版）", "hint": "缺少 captcha_validate、captcha_seccode、captcha_challenge。本工具不自动破解、不绕过验证码。请先执行 bili-muse login captcha --site intl（MCP 工具 login_captcha），让用户在浏览器打开返回的 helper_html_path，人工完成极验/图形验证码，再把页面给出的 captcha_* 参数传给本命令（login password 或 login sms-send --yes）。验证码一次性有效，过期或报 captcha_required 时重新执行 login captcha。本工具不自动破解、不绕过验证码。"}}
```

部分失败（批量写操作中途失败）保留原错误类型（`api` / `risk` / `auth` / `network`），`message` 追加已成功项与失败位置，`detail` 为包含 `succeeded` / `failed` / `original_detail` 的字符串，`hint` 提示先核对状态、只补做未成功项。

**登录二次验证（不是错误）**：`login password` / `login sms-verify` 返回 `{"ok": true, "logged_in": false, "state": "verification_required", "verification_url": "...", "status": <非 0>}` 时，表示 B 站要求进一步安全验证；工具**没有保存任何 Cookie/账号**，把 `verification_url` 交给用户在浏览器完成，之后用 `login cookie` 导入，或改用扫码登录。不要把它当成登录成功。

常见错误与处置：

| 现象 | 建议 |
|---|---|
| `type=auth`，无 code | 尚未登录 / 账号不存在（`BILI_MUSE_ACCOUNT` 或 `--account` 指向不存在的账号会是 `input`）：按 §2 登录，或 `accounts list` 查账号 |
| `type=auth`，-101 | 登录过期：重新扫码或导入 Cookie（国际版可用 `login password`，国内版可用短信登录） |
| `type=auth`，-111 | `bili_jct` 与 `SESSDATA` 不匹配/失效：重新登录 |
| `type=captcha_required`（退出码 7，`code: -105` 或 `null`） | 缺少人工验证码参数，或验证码过期/被服务端拒绝：按 `hint` 执行 `login captcha --site ...`，让用户打开 `helper_html_path` 人工完成验证码后，把 `captcha_*` 原样传入；验证码一次性，不要自动破解或绕过 |
| 登录返回 `state: "verification_required"` | B 站要求二次验证，**未登录、未保存 Cookie**：把 `verification_url` 交给用户在浏览器完成，再用 `login cookie` 导入，或改用扫码登录 |
| `type=input`，标签/昵称对应多个账号 | 用 `accounts list` 查 id，改用 UID / 昵称 / 更唯一的标签 |
| `type=input`，找不到收藏夹/有同名收藏夹 | 先 `favorites list` 看 id；同名时用 `--folder-id` |
| `type=risk`，HTTP 412 / -352 / -509 | 停下，告诉用户稍后再试；不要并发、不要连发 |
| 评论区相关 12002 / 12006 / 12051 / 12025 | 原样转告 `message` / `hint`（评论区关闭、评论不存在、重复、过于频繁） |
| 视频不可见 62002 / 62004 | 视频被删/审核中/仅粉丝可见，无法分享/加入 |
| `type=network` | 检查云电脑网络/代理后重试一次；上传中断需重新执行（会从头上传） |
| `type=input` | 参数不对，按 `hint` 修正命令，不要靠猜重试 |

---

## 5. 限制、风险与须知

- **非官方接口**：用的是 B 站 Web 端接口（Cookie 登录、WBI 签名等），B 站随时可能调整、加验证码、加风控。工具不会自动过验证码、不会绕风控，遇到就让命令失败并把原因交给用户。接口若有变化，请求层集中在 `bili_muse/http.py` 和 `bili_muse/ops_*.py`，登录相关在 `bili_muse/auth.py`，改一处即可。
- **登录验证码（极验）不自动完成、不绕过**：`login password` 与 `login sms-send --yes` 受 B 站极验保护。工具只调用官方预请求接口 `GET /x/passport-login/captcha`，生成本地静态辅助页 `login-captcha.html`，由用户在自己的浏览器里**人工完成**滑块/图形验证码，再把页面给出的 `captcha_*` 参数显式传给命令。工具**不**内嵌或控制浏览器、**不**自动破解、**不**绕过验证码；缺少参数或返回 `-105` 时一律报 `captcha_required`（退出码 7）。辅助页只连接 `static.geetest.com`（`gt.js` / `gt4.js`）和官方图片接口，不含任何 Cookie、密码或登录凭证；验证码一次性有效，过期请重新 `login captcha`。
- **没有“邮箱验证码登录”**：官方 Web 登录页只有“密码登录”与“短信验证码登录”两个标签，不存在邮箱验证码登录接口/页面。国际版密码登录的账号输入框接受**邮箱或手机号** + 密码（同一 `/x/passport-login/web/login` 接口）；工具没有实现也不伪造邮箱验证码登录。短信验证码登录只支持国内版（`--site cn`），国际版不提供 `sms-send`。
- **密码 / 验证码 / 手机号安全**：密码、邮箱/手机号、短信验证码只在本次命令内存中使用，不写入 `pending_login.json`、`accounts.json`、日志或输出；服务端错误消息里若回显这些值会被替换为 `***`。密码只能用 `--password-stdin`、`BILI_MUSE_PASSWORD` 或交互终端不回显输入；短信验证码只能用 `--code-stdin`、`BILI_MUSE_SMS_CODE` 或交互终端不回显输入；CLI 在解析参数前直接拒绝 `--password` / `--code` / `--sms-code` 等明文参数（错误里也不回显其值）。手机号在所有输出中都是脱敏形式；标签/备注误含完整手机号会被拒绝。`pending_login.json` 与 `login-captcha.html` 只含一次性验证码 token / `captcha_key`、预登录辅助 Cookie（buvid3 等，不含登录凭证）与账号选项，仍属临时敏感文件，不要外传；`logout` 或验证码被使用后会删除。
- **短信登录是真实发短信**：`login sms-send` 是写操作，必须 `--yes`（MCP `confirmed: true`）且带有效人工验证码才真正发送，会消耗 B 站的发送次数；短信约 5 分钟内有效、60 秒后可重发，频繁发送可能触发风控/限制。验证码错误/过期会保留待用状态供核对后重试；`-105` 或 `code=0` 后待用状态被清除，需重新发码。
- **登录二次验证不自动处理**：密码/短信登录返回 `data.status != 0` 时，B 站要求额外安全验证，工具不落 Cookie、不保存账号，只返回 `state: "verification_required"` 与 `verification_url`；需用户在浏览器完成验证后用 `login cookie` 导入，或改用扫码登录。若 B 站没返回 `url`，按 `message` 稍后在官方登录页重试。
- **密码/短信登录的真实可用性**：接口路径、表单字段、RSA 加密与验证码字段映射按 2026-12 官方登录前端核对并通过离线测试，但**没有在真实账号上完成过**（需要用户的真实邮箱/手机号、密码、人工极验和真实短信验证码）。B 站若调整极验版本、字段或增加设备校验，按返回的 `code/message` 与辅助页参数定点修 `auth.py`；国际版账号的密码登录是否对该账号全部放行也取决于 B 站。
- **多账号但同时低频、人工确认**：支持本机保存多个账号并按标签选择，但**仍然一次只跑一条写命令**；没有批量群发、自动账号轮换、代理池；不要拿它刷私信/刷评论/刷转发，会被限流甚至封号。
- **收藏夹 / 稍后观看只能操作登录账号自己的**：这是 B 站接口的限制。要推到用户账号，必须先在云电脑上登录该用户账号（`login qr/cookie --tag user`），再 `push-videos --to user --via favorite|watch-later`；如果不想登录用户账号，用 `--via dm` 发到任意 UID。
- **私信/分享卡片**：对方隐私设置（只收关注者私信/关闭私信）、非互关限制、每日条数限制等都可能导致失败，错误信息原样返回；`push-videos --via dm` 每条间隔约 1 秒、单次最多 20 个视频，仍然不要连续多次调用。
- **收藏夹**：同名收藏夹（多个）必须用 `--folder-id`；`favorites create` 不查重；`push-videos --via favorite --folder` 自动创建后若中途失败不会回滚收藏夹；同名复用是“精确优先、否则忽略大小写唯一匹配”，不唯一时报错。
- **观看历史**：只能读当前/指定账号自己的历史；`--limit` 上限 100，不支持按自定义游标继续翻页；`archive` 类型会过滤掉非稿件记录。B 站对历史/稍后观看接口在 Cookie 无效时可能返回 `-400`（`type: "api"`，退出码 4）而不是 `-101`，同样按登录失效处理（重新登录后再试）。
- **评论**：评论区关闭、UP 主开启精选/粉丝可评/等级门槛等由 B 站拒绝；同一内容重复发会被判重复。
- **投稿**：v1 只支持单 P、标题/简介/分区/标签/封面/原创或转载/禁止转载；不支持定时发布、多 P、字幕、合集、活动话题等。投稿成功≠发布成功，要过审核。
- **国际版账号**：与国内版是两套账号（Cookie 不通用，也不能跨站操作）；登录态靠 `user_site=OVERSEAS` Cookie 走同一批 `bilibili.com` 接口，**私信、历史、收藏夹、稍后观看、评论、投稿等写操作是否对国际版账号全部开放取决于 B 站**，被拒绝时错误会原样返回（`type: "api"`/`"auth"` + 原始 code/message）。本工具没有用真实国际版账号验证过这些账号级操作，第一次用请先按 §6 的测试顺序小量试。
- **Cookie 安全**：`~/.bili-muse/accounts.json` 与 `credentials.json` 是明文账号凭证；云电脑上任何能读这些文件的进程/人都能操作对应 B 站账号。不要把文件内容贴进聊天、提交到 git 或发给第三方；不用时 `logout --account X` / `logout --all`。扫码登录的 `login-qr.png` 也等于临时登录入口，扫完可删。所有命令输出都不含 Cookie，但 `account` 摘要会显示昵称、标签、备注——备注里不要写密码等敏感信息。
- **本地状态**：`accounts.json` 损坏/被删可能丢失多账号记录（只剩可迁移的 active 镜像或为空）；如遇异常先用 `accounts list` 核对，不要手改 Cookie 文件。
- **风险自担**：因高频调用、违规内容、账号被风控/封禁等产生的后果由使用者承担；本工具不做任何绕过平台规则的事。

---

## 6. 已验证范围与未做事项

**已在本机验证（2027-01-03，版本 0.5.1）**

- 2027-01-02 云电脑 + iPhone 真实联调反馈：
  - **扫码登录实测成功**：多账号互不覆盖，第二个国内版账号（标签 `user`）与第一个国际版账号（标签 `muse`）`whoami` 均实测已登录；
  - **静态 `login-captcha.html` 转发到 iPhone 复现 `old challenge`**（两次生成到打开均 < 1 分钟），已定位为「页面加载自动 `verify()` 被预览预加载提前消耗 + 跨设备/跨 IP/跨会话 + 误导性的刷新重试提示」，已在 0.5.1 修复。
- 0.5.1 修复与离线/回环测试（**143 项全部通过**，原 140 项 + 新增 `tests/test_captcha_fix.py` 3 项）：
  - 静态辅助页不再自动 `verify()`，必须点击「开始验证」且带 `started` 单次初始化守卫，顶部显示同机同浏览器警告横幅，`onError` 提示重新执行 `login captcha` 而非刷新旧页；`login_captcha()` 返回 `same_host_required: true` 与 `warning`；
  - `CaptchaHelperServer`（`login captcha --serve`）本地 HTTP 服务回环实测：`/health`、`GET /` 不静态嵌入 challenge/Cookie、连续两次 `POST /api/captcha/refresh` 返回不同 challenge 且更新 `pending_login.json`、`POST /api/captcha/submit` 参数校验与回传、404 与 CLI `--serve` 分发；
  - `dist/bili-muse-0.5.1.zip` 解压复测 143 项全绿（见 §7 发布记录）。
- 注意：真实极验组件在同机浏览器里的滑块交互仍需后续在云电脑本机浏览器中实测确认；跨设备场景推荐优先使用 `login qr` 扫码登录。

**0.5.0 已验证基线（均已保留）**

- 离线单元测试 **140 项全部通过**：`python -m unittest discover -s tests -v`（原有 117 项保持通过，仅同步 `test_multi_account.py` 的 MCP 工具集 30 个与版本号 `0.5.0`；新增 `tests/test_watch.py` 与 `tests/test_im_ops.py` 共 23 项全离线 mock 用例）：
  - `parse_video_ref`：BV / av（含词边界与 `extract_bvid` 旧语义回归）/ 带 `p=` 与 `&amp;` 的链接 / B 站分享文本 / `b23.tv` 与 `bili2233.cn` 短链 mock / `b23.tv/BV...` 免网络直出 / 拒绝番剧 `ep`/`ss` 与非法输入；
  - `watch_video`：无 Cookie 返回 `subtitle.reason=login_required`、有 Cookie 字幕语言优先级（`ai-zh` 优先）与显式 `--lang` 匹配/报错、分 P 切换与越界、时间格式（秒/`mm:ss`/`hh:mm:ss`）与 `--at`/`--frames` 互斥/上限 8 帧、Pillow 多 sheet 雪碧图裁剪、ffmpeg 失败自动清理并整批回退 videoshot、`BILI_MUSE_FFMPEG` 无效路径报错；
  - `ops_im` 与 `http.py`：`BiliClient.request(..., files=...)` 与 `get_bytes()`（412/5xx/超时归一化）、`list_sessions` 降序与防御性解析、`fetch_messages` 升序/字符串 `msg_key`/`direction` 判定与全消息类型解码（文本/图片/视频卡片/撤回 `msg_status==1` 与 `msg_type==5`/通知/未知）、`send_image` 预演不上传与 `--yes` 走 `upload_bfs` + `msg_type=2`、`revoke` 预演与 `--yes` 走 `msg_type=5` 原始 `msg_key` 字符串（`canal_token` 不回显）；CLI 与 MCP 全量分发测试。
- 无凭据真机冒烟（2027-01-02，临时 `BILI_MUSE_HOME`，不触碰真实 `~/.bili-muse`）：
  - `python -m bili_muse --version` → `bili-muse 0.5.0`；
  - `watch-video https://www.bilibili.com/video/BV1GJ411x7h7` → 真实返回视频元数据与 `subtitle.available=false, reason="login_required"`、`frames=null`；
  - `watch-video https://b23.tv/BV1GJ411x7h7 --frames 2`（无 ffmpeg）→ 走 `videoshot` 成功落盘 2 张 160×90 JPG；
  - 设置临时 `BILI_MUSE_FFMPEG` 后 `watch-video BV1GJ411x7h7 --at 00:05,01:30` → 走 `ffmpeg` 抽 DASH 成功落盘 2 张 852×480 JPG（`low_res: false`）；
  - `python -m bili_muse mcp` 管道：`initialize` 返回 `version: "0.5.0"`，`tools/list` 返回 **30** 个工具。
- `dist/bili-muse-0.5.0.zip` 解压到临时目录后 **140 项测试全部通过**，且测试导入的是解压目录里的源码（见 §7 发布记录）。

**0.4.0 已验证基线（均已保留）**

- 离线单元测试 **117 项全部通过**：`python -m unittest discover -s tests -v`（需要先有 `.venv`；测试文件自己插入项目根目录到 `sys.path`）。其中 0.1.0–0.2.1 的旧 32 项与 0.3.0 的 48 项原样保留并通过，新增 37 项（`tests/test_login_methods.py`，全部离线 mock：不真实发码、不连网、不碰真实 `~/.bili-muse`）覆盖：
  - 基础函数：RSA 加密（用测试密钥解密验证密文是 `hash + 密码`，含非 ASCII 密码；错误密钥解不开）、`_redact`（原串与 URL 编码形式）与 `mask_phone`、区号/手机号校验、`_captcha_form_fields` 三种类型/字段推断/缺参 `CaptchaRequiredError`/非法类型 `InputError`、`_html_json` 转义、`CaptchaRequiredError` 退出码 7 与 CLI 单 JSON 错误信封、`_passport_json` 的 412/5xx/非 JSON 映射、标签/备注含完整手机号拒绝；
  - `login_captcha`：geetest / geetest4 / 图形码（含旧扁平字段 `recaptcha_type/recaptcha_token/gee_*`）、请求参数（`source=main-fe` 与站点 `x-bili-device-req-json`）、预请求响应 Set-Cookie 写回会话、辅助页内容（`gt.js` / `gt4.js` / 图片 URL / 5 位校验 / 不含会话 Cookie）、返回缺 token/gt 等 API 错误、辅助页写入失败时降级（`helper_html_path: null` 且保留 pending）、`logout` 清 pending 与辅助页；
  - `login_password`：key 请求（`_` 时间戳）+ RSA 加密表单（geetest 字段；三种验证码映射由 `_captcha_form_fields` 测试覆盖）、成功汇总 Cookie（`data.url` query + jar）并写入多账号（国际版强制 `user_site=OVERSEAS`、`BiliClient` 用 `site=intl`、同 UID 合并标签/备注、新账号不抢 active、`--use` 才切、首账号自动 active、`--site cn`）、验证码提交后清 pending 与辅助页、缺用户名/密码/验证码参数与跨站 token 均不联网、`-105` → `captcha_required`（pending 清除、消息脱敏）、其他业务码/网络异常/HTTP 412/`data` 为空/公钥缺失或非法、`data.status != 0` → `verification_required` 不落 Cookie（含无 `url` 文案）、成功但 Cookie 不完整报错、输出/错误/落盘文件不含密码和邮箱；
  - `sms_send`：预演（不联网、手机号脱敏、无完整号码、`pending_account`、仅国内版）、区号/手机号校验、`--site intl` 拒绝、标签/备注含完整手机号拒绝（脱敏写法允许）、`--yes` 成功（表单无 `go_url`、pending 仅 `captcha_key/cid/session/tags/note/activate` 不含手机号、清 captcha pending 与辅助页、回写会话 Cookie、输出脱敏）、`-105`/其他业务码/`code=0` 缺 `captcha_key`/网络异常/跨站 token；
  - `sms_verify`：无 pending/非短信 pending/非 cn pending 报错、6 位验证码与手机号校验（保留 pending）、错误码保留 pending 可重试且消息脱敏、`-105` 清 pending 抛 `captcha_required`、`code=0` 后二次验证/`data` 为空/成功都清 pending、非 86 区号（`852`）原样提交、`--tag/--note/--use` 生效、网络异常保留 pending、输出/落盘不含手机号与验证码；
  - CLI：4 个新子命令的默认站点（`captcha`/`sms-send` 默认 `cn`，`password` 默认 `intl`）与参数转发、环境变量与 stdin 优先级、`--password`/`--code`/`--sms-code` 等明文参数被拒且不回显、`captcha_required` 单 JSON 退出码 7、stdout 不含密码/邮箱/手机号/验证码；
  - MCP：25 个工具（4 个新工具 schema：必填项、站点枚举、`login_sms_send` 的 `confirmed` 默认 `false`、`login_sms_verify` 仅 `tel/code`）、`call_tool` 分发（默认值与 `tags/tag/note/use` 转换）、`handle_message` 的预演、`captcha_required` 与 `input` 错误载荷且不泄露密码/手机号/验证码。
- 无凭据真实接口探测（2027-01-02，不登录、不发短信、不碰真实 `~/.bili-muse`）：
  - `GET https://passport.bilibili.com/x/passport-login/captcha`（带站点参数与 `source=main-fe`）国内版、国际版均返回 `type: "geetest"`（含 `token` 与 `geetest.gt/challenge`）；
  - `GET https://passport.bilibili.com/x/passport-login/web/key` 返回 16 位 hex `hash` 与 1024-bit RSA 公钥 PEM，可被 `Cryptodome` 导入；
  - 不带有效验证码直接 `POST /x/passport-login/web/sms/send` 与 `POST /x/passport-login/web/login` 均返回 `code: -105`（证实强制极验；工具会把它转成 `captcha_required`）；
  - `GET /x/passport-login/web/country` 默认返回 `id=1, country_code="86"`；`static.geetest.com` 的 `gt.js` / `gt4.js` 均 HTTP 200（辅助页使用这些 URL）；
  - 官方登录前端（`passport.bilibili.com/pc/passport/login`，chunk `34.js` / `922.js`）已核对：只有 `pwd` / `sms` 两个标签，无邮箱验证码登录；国际版 `pwd` 的用户名文案为 “Please enter email or phone”；密码表单、发码表单、短信登录表单字段与验证码字段映射均与代码一致。
- 真机冒烟（2027-01-02，临时 `BILI_MUSE_HOME`，不碰真实 `~/.bili-muse`，未登录真实账号、未发短信；经 `python -m bili_muse` 子进程实跑）：
  - `login captcha --site cn` 与 `--site intl` 真实调用官方预请求接口成功，均返回 `captcha_type: geetest`，生成 `login-captcha.html`（只含 `gt.js` 配置，无 Cookie）与 `pending_login.json`（会话含 `b_nut/buvid3/buvid4`，无 `user_site`）；
  - `login sms-send --tel ...` 预演返回 `dry_run: true`、脱敏手机号 `138****8000`，不访问网络、不覆盖已有 pending；`login sms-send --tel ... --yes` 缺验证码参数返回单 JSON `captcha_required`（退出码 7）且 stdout/stderr 无完整手机号；
  - `login password --username ... --password-stdin` 缺验证码参数返回 `captcha_required`（退出码 7）且不泄露邮箱/密码；`--password` 明文参数被拒绝（退出码 2）且不回显密码/用户名；`login sms-verify` 无短信 pending 返回 `input`（退出码 2）且不泄露手机号/验证码；
  - `python -m bili_muse mcp` 管道：`initialize` 返回 `serverInfo.version = "0.4.0"`，`tools/list` 返回 25 个工具（含 4 个新工具），`login_sms_send`（未确认）返回脱敏预演；
  - `accounts list` 空状态 `count: 0`；`logout --all` 清除 `pending_login.json` 与 `login-captcha.html`。
- 0.3.0 已验证并保留（2027-01-01，临时 `BILI_MUSE_HOME`、无真实账号）：80 项离线测试通过；真实调用 `login qr --site intl` 生成二维码、`login poll` 未扫码返回 `pending_scan`；空状态目录 `accounts list` 返回 `count: 0`、`whoami`/`history` 返回 `auth`（退出码 3）；假凭据账号的 `whoami`/`history`/`favorites list` 真实请求返回符合预期；`push-videos` 预演（dm）真实拉取视频与名片且未发送；`.cmd` 启动器与 `python -m bili_muse mcp` 管道运行正常（`tools/list` 当时 21 个工具，`serverInfo.version = "0.3.0"`）。
- `dist/bili-muse-0.4.0.zip` 解压到临时目录后 117 项测试全部通过，且测试导入的是解压目录里的 `bili_muse` 源码（见 §7 发布记录）。

**必须用真实账号才能验证（未做，第一次使用时请先拿测试内容小试）**

- **0.5.0 新增能力（需在云电脑用真实账号验证）**：
  - `watch-video` 的 **真实 AI 字幕链路**：本机无真实 Cookie，无凭据实测只验证到 `need_login_subtitle=true` / `subtitles=[]`；需在云电脑登录后实测 `subtitles[]` 与字幕 JSON 字段是否与通行结构一致，如有字段差异定点微调 `ops_watch.py`。
  - `im sessions` / `im messages` / `im send-image --yes` / `im revoke --yes` 的 **真实账号联调**：无凭据探测已确认 `get_sessions`、`fetch_session_msgs`（含 WBI）、`upload_bfs` 均返回 `-101` 路径有效，但真实返回结构、图片上传限制与 2 分钟撤回行为需用小号实测。
- **0.4.0 新增登录方式（均未在真实账号上完成过）**：
  - `login password`（国际版邮箱/手机号 + 密码，`--site cn` 同理）：需要用户真实的邮箱/手机号、密码和人工极验；未验证真实登录成功后的 Cookie 汇总、`nav` 校验、`status != 0` 二次验证的真实形态。离线测试只验证了请求格式、RSA 加密、错误码映射与本地状态流转；无凭据探测只到 `/web/key`、`/captcha` 与 `-105` 层。
  - `login sms-send` / `login sms-verify`（国内版手机短信）：需要用户真实手机号、人工极验和真实短信验证码；未验证真实发码、`captcha_key` 有效期/重发限制、验证码错误码与成功登录。**第一次先用小号或自己的号试，不要连续发码。**
  - 真实极验在辅助页里的完整交互（`gt.js` / `gt4.js` 加载、滑块、`getValidate()` 返回字段）未在真实浏览器里由用户实际操作过；辅助页脚本按官方组件 API 编写，若极验组件更新导致字段变化，以官方前端为准修 `_CAPTCHA_HTML_TEMPLATE` 与 `_captcha_form_fields`。
  - 如果真实接口返回的字段/流程与预期不同，把 `code/message`（不要带密码/验证码/Cookie）反馈后定点修 `auth.py`；也可以先用扫码登录或 `login cookie` 作为稳妥替代。
- 真实登录后的 `whoami`、`history` 实际返回（含游标翻页、`finished` 判定）、`watch-later list` 实际列表；Cookie 真正过期时这些接口返回 `-101` 还是 `-400`。
- `favorites list/create/add/remove`、`watch-later add/remove`、`push-videos --via favorite|watch-later` 的 `--yes` 实际写入（接口参数按社区文档实现，离线测试只验证了请求表单与流程；真实接口若有字段调整，按返回的 `code/message` 定点修 `ops_fav.py` / `ops_toview.py`）。
- `push-videos --via dm` / `send-dm` / `share-video` / `reply-comment` / `upload-video` 的 `--yes` 真实发送/投稿；国际版真实账号扫码 `switch_site → confirmed` 以及国际版账号的私信、历史、收藏夹、稍后观看、评论、投稿是否全部放行。
- 建议顺序：先 `whoami` 确认登录 → `history` / `favorites list` / `watch-later list` 只读确认 → 用自己小号测 `push-videos --via dm`（先预演再 `--yes`）→ `favorites create/add` → `watch-later add` → 老命令 `send-dm` / `share-video` / `reply-comment` / `upload-video`；国际版账号同样小量试。新登录方式先按 §2.4 / §2.5 用测试号小试，或直接用扫码 / `login cookie`。

**0.4.0 没做（需要可再加）**

- 邮箱验证码登录：官方 Web 登录页没有这个接口/标签，不做也不伪造。
- 自动完成极验/图形验证码、自动过二次验证、内嵌/控制浏览器：不做，工具只透传人工完成后的参数。
- 国际版手机短信验证码登录（`sms-send` 只支持 `--site cn`）；国际版密码登录的真实账号验证。
- 登录态自动续期/自动刷新 Cookie；验证码参数缓存复用（验证码一次性，每次重新 `login captcha`）。
- 历史/稍后观看的自定义游标翻页、按关键词筛选历史、自动生成学习计划（目前由 muse 读历史后自行挑选视频再 `push-videos`）。
- 收藏夹删除/重命名/批量移动、播放历史一键清理；稍后观看批量清理。
- 多 P 上传、定时发布、番剧/课程（`ep`/`ss`）字幕、动态转发（转发到动态而非私信卡片）、查看评论列表、批量队列。
- 不代表 bilibili.tv（Bstation）账号；不支持 bilibili.tv 的接口。
- 不建议加批量群发、自动账号轮换、代理池类能力。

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
| `bili_muse/cli.py` | 命令行解析、统一 JSON 输出与退出码；密码/验证码只从 stdin/环境变量/交互终端读取，`_reject_secret_flags` 拦截明文 `--password` / `--code` 等参数 |
| `bili_muse/config.py` | `~/.bili-muse/` 读写：多账号 `accounts.json`、旧 `credentials.json` 迁移与 active 镜像、标签、账号解析、pending QR；`pending_login.json` / `login-captcha.html` 的存取与清理（不含密码、邮箱、手机号、验证码） |
| `bili_muse/common.py` | `require_creds(account)`、预演/执行信封、POST 表单、`is_finished`、部分失败包装 `raise_partial_failure` |
| `bili_muse/auth.py` | 扫码登录（含 48007 自动切国内版/国际版并重新出码、保留 tags/note/use）、Cookie 导入与站点识别、whoami、logout；0.4.0 新增人工验证码预请求与本地辅助页 `login captcha`、RSA 密码登录 `login password`、国内版短信登录 `sms_send` / `sms_verify`、`_redact` / `mask_phone` 脱敏、`_captcha_form_fields` 验证码字段映射、`_finish_login` 共用落库 |
| `bili_muse/errors.py` | 统一错误类型与 JSON 信封；0.4.0 新增 `CaptchaRequiredError`（`captcha_required`，退出码 7） |
| `bili_muse/http.py` | 唯一 HTTP 层：httpx、Cookie、WBI 签名、multipart `files=` 上传、`get_bytes()` 二进制下载、412/网络错误归一化；按站点（cn/intl）切换 Cookie 与 Referer |
| `bili_muse/bridge.py` | 对 bilibili-api-python 的异常转换（投稿、评论用库）；BV 号提取、`normalize_bvids` 与 `parse_video_ref`（支持 BV/av/正链/短链/分享文本） |
| `bili_muse/ops_watch.py` | `watch-video`：视频元数据、AI 字幕选择与下载、按需截帧（`ffmpeg` 抽 DASH 优先 + `videoshot` 雪碧图自动回退） |
| `bili_muse/ops_accounts.py` | `accounts list/use/tag/remove`（只改本地状态） |
| `bili_muse/ops_history.py` | 观看历史（`history/cursor`，游标分页/过滤） |
| `bili_muse/ops_fav.py` | 收藏夹列表/创建/加入/移除（`fav/folder/*`、`fav/resource/*`） |
| `bili_muse/ops_toview.py` | 稍后观看列表/加入/移除（`x/v2/history/toview*`） |
| `bili_muse/ops_push.py` | `push-videos`/`recommend` 统一推送（dm / favorite / watch-later） |
| `bili_muse/ops_im.py` | 私信与分享卡片（`send-dm`、`share-video`、`im sessions`、`im messages`、`im send-image`、`im revoke`）、用户名片、视频信息 |
| `bili_muse/ops_comment.py` | 评论（`comment.send_comment`，oid=aid） |
| `bili_muse/ops_video.py` | 投稿（`video_uploader.VideoUploader`） |
| `bili_muse/mcp_server.py` | MCP stdio 包装（手写 JSON-RPC，不依赖 mcp SDK；30 个工具，含 0.5.0 的 `watch_video`、`im_sessions`、`im_messages`、`im_send_image`、`im_revoke`） |
| `tests/test_core.py` | 0.1.0–0.2.1 的 32 项旧测试（保持通过） |
| `tests/test_multi_account.py` | 0.3.0 多账号/历史/收藏夹/稍后观看/统一推送/CLI/MCP 的 48 项测试（0.5.0 只把工具集/版本断言更新为 30 个工具与 `0.5.0`） |
| `tests/test_login_methods.py` | 0.4.0 人工验证码预请求/辅助页、国际版密码登录、国内版短信登录、脱敏与 CLI/MCP 的 37 项离线测试 |
| `tests/test_watch.py` | 0.5.0 视频链接解析、AI 字幕提取、按需截帧与 CLI/MCP 分发离线测试 |
| `tests/test_im_ops.py` | 0.5.0 私信会话/消息/图片上传/撤回与 HTTP 扩展离线测试 |

接口参考：`SocialSisterYi/bilibili-API-collect`（私信 send_msg、私信消息类型 msg_type=7、评论 reply/add、投稿 add/v3、历史记录 `x/web-interface/history/cursor`、收藏夹 `x/v3/fav/folder/*` 与 `x/v3/fav/resource/*`、稍后观看 `x/v2/history/toview*`），以及 `bilibili-api-python==17.2.0` 的 `video_uploader` / `comment` 实现。登录接口（0.4.0）：`passport.bilibili.com` 的 `GET /x/passport-login/captcha`、`GET /x/passport-login/web/key`、`POST /x/passport-login/web/login`、`POST /x/passport-login/web/sms/send`、`POST /x/passport-login/web/login/sms`、`GET /x/passport-login/web/country`、`GET /x/passport-login/web/qrcode/generate` 与 `/poll`，以及图形码图片 `https://api.bilibili.com/x/recaptcha/img?_=<ms>&token=<token>`。

0.4.0 登录机制来源（2026-12 核对官方登录前端 `passport.bilibili.com/pc/passport/login` 的 `34.js` / `922.js` 与无凭据真实接口探测）：

- 官方登录页只有 `pwd`（密码登录）与 `sms`（短信验证码登录）两个标签，**没有邮箱验证码登录**；国际版 `pwd` 的 `username` 字段文案是 “Please enter email or phone”，国内版/国际版共用同一个 `POST /x/passport-login/web/login`。
- 密码登录：`GET /x/passport-login/web/key?_=<ms>` 返回 `{hash, key}`（16 位 hex `hash` + RSA 公钥 PEM）；密码加密为 RSA PKCS#1 v1.5(`hash + 明文密码`) 再 base64（`Cryptodome.PublicKey.RSA` + `PKCS1_v1_5`）；表单 `{source: "main_web", username, password: <密文>, go_url: ""}` + 验证码字段（`34.js` 前端另带 `sns_platform/sns_openid/csrf_state`，未定义时省略）。
- 短信发码：`POST /x/passport-login/web/sms/send`，表单 `{source, tel, cid}` + 验证码字段（**无** `go_url`），`code=0` 返回 `data.captcha_key`（约 5 分钟有效、60 秒后可重发）；短信登录：`POST /x/passport-login/web/login/sms`，表单 `{source, captcha_key, cid, tel, code, go_url}`。前端校验：`code` 为 6 位数字；`cid=="86"` 时 `tel` 匹配 `/^1[3-9]\d{9}$/`，非 86 仅要求纯数字且 ≤ 15 位；`cid` 是区号字符串（默认 `"86"`）。
- 验证码预请求：`GET /x/passport-login/captcha`，参数为站点参数 `_passport_params(site)` + `source: "main-fe"`；返回 `type=geetest`（`token` + `geetest:{gt, challenge}`）或 `geetest4` 或图形码；兼容旧扁平字段 `recaptcha_type/recaptcha_token/gee_challenge/gee_gt`。字段映射：geetest → `{validate, token, seccode, challenge}`；geetest4 → `{token, lot_number, captcha_output, pass_token, gen_time}`；img → `{captcha: img_code, token}`（与 `922.js` 验证码组件和 `34.js` 父组件一致）。极验组件：`https://static.geetest.com/static/tools/gt.js`（`initGeetest`）与 `https://static.geetest.com/v4/gt4.js`（`initGeetest4`），均实测 HTTP 200。
- 成功判定：`code=0` 且 `data.status == 0` 才成功并落 Cookie；`data.status != 0` 是二次验证（前端跳 `data.url`，不落 Cookie）；`code=0` 但 `data` 为空/缺失视为异常；无有效验证码返回 `code=-105`。
- 真实无凭据探测（2027-01-02）：国内版 gt `ac597a4506fee079629df5d8b66dd4fe`，国际版 gt `7ce10f9b15bbf37b23fe38702cf82d7a`；`key` 返回 16 位 hex `hash` + 1024-bit RSA 公钥 PEM；无验证码时 `sms/send` 与 `login` 均返回 `-105`；`source` 不影响强制极验；`country` 默认 `id=1, country_code="86"`。

国际版机制来源：`passport.bilibili.com/pc/passport/login` 新版登录前端 + 无头 Chrome 抓到的真实请求（2026-12-27）：站点 `CN` / `OVERSEAS`，Cookie `user_site`（domain `.bilibili.com`，365 天），错误码 48007 触发写入 `user_site` 并跳转到 `site=OVERSEAS&lang=en` 的登录页；扫码接口仍为 `/x/passport-login/web/qrcode/generate` 与 `/poll`。真实登录页请求固定带 `source=main_web&web_location=333.1228&x-bili-redirect=1&x-bili-locale-json=...&x-bili-device-req-json=...`，其中 **`x-bili-device-req-json.mobi_app` = `web_i`（国际版）/ `web_cn`（国内版）是站点判定的关键**；登录前页面已有 `buvid3/buvid4/b_nut` 及 `user_site` Cookie。2026-08 重启的国际版 App（`com.bilibili.app.in` 6.2.6+，粉图标带地球标）用的就是这套 OVERSEAS 站点，而不是 bilibili.tv。
（0.2.0 只带 `user_site` Cookie 不带 device-req 参数 → 国际版码仍按国内版处理 → 48007 来回循环；0.2.1 已对齐真实请求并加 `site_loop` 防死循环。）

**版本记录**

- 0.5.1：修复 `login captcha` 辅助页 `old challenge`（取消加载即自动 `verify()`、增加「开始验证」按钮与单次初始化守卫、跨设备警告横幅与正确报错文案），新增 `login captcha --serve` 本地 HTTP 服务（自动刷新新 challenge 并回传参数）；新增 `tests/test_captcha_fix.py` 3 项，总测试 143 项；初始化本地 Git 仓库；分发包 `dist/bili-muse-0.5.1.zip`（旧 0.5.0 zip 已删）。
- 0.5.0：新增视频链接/分享文本解析（`parse_video_ref`，支持 BV/av/正链/`b23.tv`/`bili2233.cn`/分 P）、`watch-video`（AI 字幕提取 + 按需截帧：本机 `ffmpeg` 480p 优先、`videoshot` 雪碧图自动回退）、完善私信（`im sessions` / `im messages` / `im send-image` / `im revoke`）、`http.py` 新增 `files=` 与 `get_bytes()`、5 个新 MCP 工具（共 30 个）；新增 `tests/test_watch.py` 与 `tests/test_im_ops.py`，总测试 140 项；分发包 `dist/bili-muse-0.5.0.zip`（旧 0.4.0 zip 已删）。
- 0.4.0：国际版邮箱/手机号密码登录（`login password`，RSA 加密 `hash + 密码`）、国内版手机短信验证码登录（`login sms-send` / `login sms-verify`）、人工验证码预请求与本地静态辅助页（`login captcha`）、`CaptchaRequiredError`（`captcha_required`，退出码 7）、密码/手机号/验证码脱敏、4 个新 MCP 工具（共 25 个）；新增 `tests/test_login_methods.py` 37 项，总测试 117 项；分发包 `dist/bili-muse-0.4.0.zip`（旧 0.3.0 zip 已删）。
- 0.3.0：多账号（`accounts.json` + 标签/备注 + `BILI_MUSE_ACCOUNT`）、`history`、`favorites`、`watch-later`、`push-videos`/`recommend`（dm/favorite/watch-later）、相关 MCP 工具（共 21 个）、CLI 新命令；旧 32 项测试保持通过，总测试 80 项；分发包 `dist/bili-muse-0.3.0.zip`（旧 0.2.1 zip 已删）。
- 0.2.1：国际版登录页参数对齐 + `site_loop` 防死循环。
- 0.2.0：兼容国际版（OVERSEAS）账号。
- 0.1.0：单账号 CLI + MCP（whoami/login/send-dm/share-video/reply-comment/upload-video）。

**发布记录**

- 2027-01-03 · 0.5.1：`dist/bili-muse-0.5.1.zip`（顶层目录 `bili-muse/`，33 个文件：`bili_muse/` 全部 19 个源码文件、`tests/test_core.py` / `tests/test_multi_account.py` / `tests/test_login_methods.py` / `tests/test_watch.py` / `tests/test_im_ops.py` / `tests/test_captcha_fix.py`、`README.md`、`bili-muse`、`bili-muse.cmd`、`install.ps1`、`install.sh`、`requirements.txt`、`pyproject.toml`、`.gitignore`；不含 `.git`、`.venv`、`dist`、`__pycache__`、`*.pyc`、`HANDOVER.md`）。解压到临时目录复测 **143 项测试全部通过**（`__version__ = "0.5.1"`，MCP 工具 30 个）。旧 `dist/bili-muse-0.5.0.zip` 已删除。
- 2027-01-02 · 0.5.0：`dist/bili-muse-0.5.0.zip`（顶层目录 `bili-muse/`，32 个文件：`bili_muse/` 全部 19 个源码文件、`tests/test_core.py` / `tests/test_multi_account.py` / `tests/test_login_methods.py` / `tests/test_watch.py` / `tests/test_im_ops.py`、`README.md`、`bili-muse`、`bili-muse.cmd`、`install.ps1`、`install.sh`、`requirements.txt`、`pyproject.toml`、`.gitignore`；不含 `.venv`、`dist`、`__pycache__`、`*.pyc`、`HANDOVER.md`）。解压到临时目录后用 `.venv\Scripts\python.exe -m unittest discover -s tests` 运行，**140 项测试全部通过**，测试导入的是解压目录里的源码（`bili_muse.__file__` 指向解压目录，`__version__ = "0.5.0"`，MCP 工具 30 个）。旧 `dist/bili-muse-0.4.0.zip` 已删除。
- 2027-01-02 · 0.4.0：`dist/bili-muse-0.4.0.zip`（顶层目录 `bili-muse/`，29 个文件：`bili_muse/` 全部 18 个源码文件、`tests/test_core.py` / `tests/test_multi_account.py` / `tests/test_login_methods.py`、`README.md`、`bili-muse`、`bili-muse.cmd`、`install.ps1`、`install.sh`、`requirements.txt`、`pyproject.toml`、`.gitignore`；不含 `.venv`、`dist`、`__pycache__`、`*.pyc`）。解压到临时目录后用 `.venv\Scripts\python.exe -m unittest discover -s tests` 运行，**117 项测试全部通过**，测试导入的是解压目录里的源码（`bili_muse.__file__` 指向解压目录，`__version__ = "0.4.0"`，MCP 工具 25 个，`CaptchaRequiredError.exit_code == 7`）。旧 `dist/bili-muse-0.3.0.zip` 已删除。
- 2027-01-01 · 0.3.0：`dist/bili-muse-0.3.0.zip`（顶层目录 `bili-muse/`，28 个文件：`bili_muse/` 全部 18 个源码文件、`tests/test_core.py` 与 `tests/test_multi_account.py`、`README.md`、`bili-muse`、`bili-muse.cmd`、`install.ps1`、`install.sh`、`requirements.txt`、`pyproject.toml`、`.gitignore`；不含 `.venv`、`dist`、`__pycache__`、`*.pyc`）。解压到临时目录后用 `.venv\Scripts\python.exe -m unittest discover -s tests` 运行，**80 项测试全部通过**，测试导入的是解压目录里的源码（`bili_muse.__file__` 指向解压目录，`__version__ = "0.3.0"`）。旧 `dist/bili-muse-0.2.1.zip` 已删除。

## 已知问题（Known Issues）

- **跨设备验证码辅助页仍可能 `old challenge`**：0.5.1 已移除自动 `verify()`、加「开始验证」按钮/单次守卫/跨设备警告，并新增 `login captcha --serve` 本地 HTTP 自动刷新 challenge；但把辅助页转发到手机/其他设备仍可能因跨 IP 或预览预加载消耗一次性 challenge。优先同机同浏览器打开，或直接扫码登录。
- **云电脑跑测试需设 `NO_PROXY`**：回环请求可能走代理导致测试失败，运行测试时设 `NO_PROXY=127.0.0.1,localhost`（及小写 `no_proxy`）。
- **真投稿/写操作需人工确认**：默认只预演，确认预览无误后才加 `--yes` 执行；不要跳过确认直接投稿。
- **风控信号不要重试**：遇到 risk/验证码类错误先停下，稍后再试或换登录方式（扫码优先）。
