---
name: icloud-drive
description: 直接操作 Apple iCloud Drive 文件（列目录、上传、下载、新建文件夹、移动/重命名、删除、搜索、存储配额），完全不走浏览器。当用户提到 iCloud、iCloud Drive、iCloud 云盘，或要求把文件传到/取回 iCloud、查看 iCloud 里的文件、在 iCloud 里建文件夹/改名/移动/删除/找文件时使用。Use for any iCloud Drive file operation instead of driving icloud.com in a browser.
---

# iCloud Drive（muse-icloud）

`muse-icloud` 已经安装在这台云电脑上，直接访问 iCloud Drive 的接口，**不要用浏览器打开 icloud.com**。

- 可执行文件：`~/.local/bin/muse-icloud`（如果提示 command not found，就用这个完整路径）
- 每条命令输出**一行 JSON**：成功 `{"ok":true,"data":{...}}`，失败 `{"ok":false,"error":{"code":"...","message":"...","detail":...}}`；退出码非 0 表示失败。
- 解析时先看 `ok`，失败时读 `error.code` 和 `error.message`。

## 凭据

需要环境变量（由用户在安全凭据中配置，**不要在聊天里索取或复述密码**）：

- `ICLOUD_EMAIL`：Apple ID
- `ICLOUD_PASSWORD`：推荐 App 专用密码（在 appleid.apple.com → 登录与安全 → App 专用密码 生成）

区域自动探测（默认 `--region auto`），探测成功后自动记住，后续命令无需再传。

如果返回 `NO_ACCOUNT` / `NO_PASSWORD`：告诉用户需要把 Apple ID / 密码配置为环境变量，不要让他把密码贴在聊天里。

## 命令

| 目的 | 命令 |
|---|---|
| 登录 / 验证 | `muse-icloud auth login --email <AppleID>` |
| 输入 2FA 验证码 | `muse-icloud auth login --email <AppleID> --code <6位码>` |
| 登录状态 | `muse-icloud status` |
| 存储配额 | `muse-icloud quota` |
| 列目录 | `muse-icloud ls /`　`muse-icloud ls /Documents` |
| 文件信息 | `muse-icloud stat /Documents/a.pdf` |
| 搜索 | `muse-icloud search 关键词 --path / --limit 50` |
| 新建文件夹 | `muse-icloud mkdir /Documents/项目`（加 `-p` 自动建上级） |
| 上传文件 | `muse-icloud upload <本地文件> <远程目录或路径> [--overwrite]` |
| 上传文件夹 | `muse-icloud upload <本地目录> <远程目录> -r [--overwrite]` |
| 下载文件 | `muse-icloud download <远程路径> <本地路径> [--force]` |
| 下载文件夹 | `muse-icloud download <远程目录> <本地目录> -r [--force]` |
| 移动 / 重命名 | `muse-icloud mv <源> <目标>` |
| 删除（进“最近删除”） | `muse-icloud rm <路径> --yes` |
| 永久删除 | `muse-icloud rm <路径> --yes --permanent` |
| 退出登录（清本地会话） | `muse-icloud auth logout` |

## 工作流程

### 首次使用 / 出现 `NEED_2FA`

1. 运行 `muse-icloud auth login --email "$ICLOUD_EMAIL"`。
2. 如果返回 `error.code == "NEED_2FA"`：验证码已发到用户的可信设备。**向用户要 6 位验证码**，拿到后运行：
   `muse-icloud auth login --email "$ICLOUD_EMAIL" --code <验证码>`
3. 成功后返回 `{"ok":true,"data":{"drive":true,...}}`，再继续原任务。

使用 App 专用密码时通常不需要 2FA；需要时按上面处理。验证码 5 分钟内有效，有效期过后重新发起。

### 上传

1. 不确定远程目录是否存在：先 `muse-icloud ls <目录>`，不存在就 `muse-icloud mkdir <目录> -p`。
2. `muse-icloud upload <本地文件> <远程目录>` → 文件放进该目录、保持原名。
3. 想把文件改名：`muse-icloud upload <本地文件> <远程目录> --name <新文件名>`。
4. 目标已存在会报 `EXISTS`：先问用户是否覆盖，得到同意后才加 `--overwrite`。

### 下载

- `muse-icloud download /Documents/a.pdf /tmp/a.pdf`
- 本地已存在会报 `EXISTS_LOCAL`：先问用户是否覆盖，同意后才加 `--force`。
- 下载完成后，返回的 `data.local` 是本地路径，可继续处理该文件。

### 删除（必须二次确认）

- 没带 `--yes` 会返回 `CONFIRM_REQUIRED`。**必须先向用户确认要删的东西**，得到明确同意后才带 `--yes`。
- 默认移入“最近删除”（可恢复）；只有用户明确要求“永久删除”才加 `--permanent`。
- 返回 `CONFIRM_REQUIRED` 不代表失败，代表你需要先去问用户。

## 规则

1. 路径一律以 `/` 开头，代表 iCloud Drive 根目录；不能包含 `..`。
2. `upload` 的目标规则：远程路径是已存在文件夹 → 放进该文件夹；否则把它当作目标文件路径（父目录必须存在）。
3. 覆盖、删除、永久删除：都必须先得到用户确认。
4. 文件名以 `ls` / `search` 返回的 `name` 为准（iCloud 的扩展名有时由元数据提供，和本地显示可能略有差异）。
5. 大文件上传/下载可能超过 120 秒超时限制：尽量一次命令做完，不要在超时后盲目重跑同一条上传（可能产生重复文件）；先 `ls` 看是否已经成功。
6. 失败先看 `error.code` 再修正：
   - `NOT_FOUND` → 路径不存在，先 `ls` 上级目录
   - `EXISTS` / `EXISTS_LOCAL` → 需要用户同意后加 `--overwrite` / `--force`
   - `CONFIRM_REQUIRED` → 向用户确认后再带 `--yes`
   - `NEED_2FA` → 走上面的 2FA 流程
   - `AUTH_FAILED` → 告诉用户检查 Apple ID / 密码（App 专用密码）；可试 `--region cn` 或 `--region global`
   - `NETWORK` → 稍后重试一次
7. 不要尝试用 `cat`、`sed`、`python` 直接改 `~/.config/muse-icloud/` 或 `~/.local/share/muse-icloud/` 里的文件。
