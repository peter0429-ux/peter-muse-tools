# muse-icloud — 给 Muse 云电脑用的 iCloud Drive 工具

在 Muse 的云电脑（Linux）上直接操作 Apple iCloud Drive：列目录、上传、下载、新建文件夹、移动/重命名、删除、搜索、查配额。**不经过浏览器**，底层通过 `pyicloud` 调用 iCloud Drive 的 Web API。

> 产物清单
>
> | 文件 | 作用 |
> |---|---|
> | `icloud_tool.py` | 主程序（单文件，Python ≥ 3.10） |
> | `install.sh` | 云电脑一键安装（venv + pyicloud + 启动器 + 自检），可重复执行 |
> | `SKILL.md` | 给 Muse 的技能说明（用法、规则、错误码处理） |
> | `README.md` | 本文件 |

## 安装（在 Muse 云电脑上执行）

```bash
mkdir -p ~/muse-icloud-tool
python3 -m zipfile -e muse-icloud-tool.zip /tmp/muse-icloud-x
# 如果 zip 内层带 muse-icloud-tool/ 目录，把里面的文件移到 ~/muse-icloud-tool/
cp -r /tmp/muse-icloud-x/muse-icloud-tool/. ~/muse-icloud-tool/ 2>/dev/null || cp -r /tmp/muse-icloud-x/. ~/muse-icloud-tool/
cd ~/muse-icloud-tool && bash install.sh
```

安装脚本会：

1. 检查 Python ≥ 3.10；
2. 在 `~/.local/share/muse-icloud/venv` 建虚拟环境并 `pip install pyicloud`（没有 venv 模块时退回 `pip --user`）；
3. 把 `icloud_tool.py` 复制到 `~/.local/share/muse-icloud/`；
4. 生成启动器 `~/.local/bin/muse-icloud`（必要时把 `~/.local/bin` 加进 `~/.bashrc` / `~/.profile` 的 PATH）；
5. 跑离线自检 `muse-icloud selftest`，结尾显示 `selftest : ok` 即成功。

若 `~/.local/bin` 不在 PATH，直接用绝对路径 `~/.local/bin/muse-icloud` 或 `export PATH="$HOME/.local/bin:$PATH"`。

## 认证（二选一）

### 方式 A：App 专用密码（推荐，稳定、不需要 2FA）

1. 用 Safari/浏览器登录 <https://account.apple.com>（Apple ID 账户页）；
2. 「登录与安全」→「App 专用密码」→ 生成一个（形如 `abcd-efgh-ijkl-mnop`）；
3. 设置为环境变量（不要让密码进入聊天记录）：

```bash
export ICLOUD_EMAIL="your-apple-id@example.com"
export ICLOUD_PASSWORD="abcd-efgh-ijkl-mnop"
muse-icloud auth login --email "$ICLOUD_EMAIL"
```

### 方式 B：主密码 + 两步验证（2FA）

```bash
export ICLOUD_EMAIL="your-apple-id@example.com"
export ICLOUD_PASSWORD="你的 Apple ID 主密码"
muse-icloud auth login --email "$ICLOUD_EMAIL"
# → 返回 NEED_2FA：验证码已发到可信设备。拿到 6 位码后：
muse-icloud auth login --email "$ICLOUD_EMAIL" --code 123456
```

2FA 成功后 `trust_session` 会保存受信任会话（存于 `~/.config/muse-icloud/cookies/`），之后一段时间内免验证码。

可选：`--save-password` 把密码写进 `~/.config/muse-icloud/config.json`（权限 0600）；不推荐在共享机器上这么做。`ICLOUD_PASSWORD` 环境变量优先于保存的密码。

### 区域（中国区 / 国际区）

默认 `--region auto`：先试国际区，失败自动再试中国区，成功后记住（`~/.config/muse-icloud/config.json` 的 `region`）。也可显式指定 `--region cn` 或 `--region global`。

## 命令

所有命令输出**一行 JSON** 到 stdout：

- 成功：`{"ok":true,"tool":"muse-icloud","version":"1.0.0","data":{...}}`，退出码 0
- 失败：`{"ok":false,...,"error":{"code":"...","message":"...","detail":...}}`，退出码非 0

| 命令 | 说明 |
|---|---|
| `muse-icloud status`（= `auth status`） | 登录状态：是否已配置、是否已认证、是否需要 2FA、区域 |
| `muse-icloud auth login --email <id> [--code <码>] [--wait-code] [--save-password] [--region auto\|cn\|global]` | 登录 / 完成 2FA |
| `muse-icloud auth logout` | 清除本地会话（cookies）和保存的密码 |
| `muse-icloud quota` | 存储用量：已用 / 总量 / 剩余 / 百分比 |
| `muse-icloud ls [<path>]` | 列目录（缺省 `/`）；条目含 `name`/`type`/`size`/`date_modified`/`path` |
| `muse-icloud stat <path>` | 单个文件/文件夹信息（文件夹带 `children_count`） |
| `muse-icloud search <关键字> [--path /] [--limit 50] [--max-depth 4] [--case-sensitive]` | 按文件名递归搜索 |
| `muse-icloud mkdir <path> [-p/--parents]` | 新建文件夹；`-p` 自动建上级、已存在不报错 |
| `muse-icloud upload <本地> <远程> [--name <名>] [--overwrite] [-r/--recursive]` | 上传文件/文件夹 |
| `muse-icloud download <远程> <本地> [--force] [-r/--recursive]` | 下载文件/文件夹 |
| `muse-icloud mv <源> <目标>` | 移动或重命名（目标是已存在目录则移入该目录） |
| `muse-icloud rm <路径> --yes [--permanent]` | 删除；默认进“最近删除”（可恢复），`--permanent` 永久删除 |
| `muse-icloud selftest` | 离线自检（不联网、不需要账号） |

### 上传目标规则

- `remote` 指向**已存在文件夹** → 文件放进该目录，保持本地文件名（或 `--name` 指定的名字）。
- `remote` 指向**已存在文件** → 覆盖它（需要 `--overwrite`）。
- `remote` **不存在** → 把 `remote` 当作目标文件路径，父目录必须已存在。
- `remote` 是 `/` → 上传到根目录、保持原名。
- 目标已存在默认报 `EXISTS`；`--overwrite` 会先把旧文件移入“最近删除”，再上传新文件。
- 上传文件夹必须加 `-r`：自动创建远程目录并逐文件上传。

### 示例

```bash
muse-icloud status
muse-icloud ls /
muse-icloud ls /Documents
muse-icloud quota
muse-icloud mkdir /Documents/2026-备份 -p
muse-icloud upload /tmp/report.pdf /Documents/2026-备份
muse-icloud upload /tmp/report.pdf /Documents/2026-备份 --name report-v2.pdf
muse-icloud upload /tmp/photos /Documents/photos-2026 -r
muse-icloud download /Documents/2026-备份/report.pdf /tmp/report.pdf
muse-icloud download /Documents/2026-备份 /tmp/backup -r
muse-icloud mv /Documents/a.pdf /Documents/2026-备份/a.pdf
muse-icloud mv /Documents/a.pdf /Documents/b.pdf
muse-icloud search 报销 --path /Documents --limit 20
muse-icloud rm /Documents/test.txt          # → CONFIRM_REQUIRED（退出码 3）
muse-icloud rm /Documents/test.txt --yes    # → 移入最近删除
```

成功返回示例（`ls`）：

```json
{"ok":true,"tool":"muse-icloud","version":"1.0.0","data":{"path":"/Documents","type":"folder","count":2,"entries":[
  {"name":"2026-备份","type":"folder","size":null,"date_modified":"2026-12-20T08:00:00Z","id":"...","path":"/Documents/2026-备份"},
  {"name":"report.pdf","type":"file","size":10240,"date_modified":"2026-12-21T09:30:00Z","id":"...","path":"/Documents/report.pdf"}
]}}
```

## 错误码

| code | 含义 | 处理 |
|---|---|---|
| `USAGE` | 参数错误 | 看 `message` 修正参数 |
| `NO_ACCOUNT` | 没有 Apple ID | 设 `ICLOUD_EMAIL` 或 `auth login --email` |
| `NO_PASSWORD` | 没有密码 | 设 `ICLOUD_PASSWORD`（App 专用密码） |
| `AUTH_FAILED` | 账号/密码错，或区域不对 | 检查 Apple ID 与 App 专用密码；试 `--region cn` / `--region global` |
| `ACCOUNT_LOCKED` | Apple ID 被锁 | 先到 Apple 官方解锁 |
| `TERMS_REQUIRED` | Apple 要求先同意条款 | 先在网页确认条款 |
| `NEED_2FA` | 需要两步验证（退出码 2） | 按提示 `auth login --email <id> --code <6位码>` |
| `INVALID_2FA_CODE` | 验证码错/过期（退出码 2） | 重新不带 `--code` 触发新验证码 |
| `NOT_FOUND` | 远程路径不存在 | 先 `ls` 上级目录 |
| `NOT_A_DIR` | 父级不是文件夹 | 用 `ls` 检查路径 |
| `EXISTS` | 远程目标已存在 | 确认后加 `--overwrite`，或换名字 |
| `EXISTS_LOCAL` | 本地文件已存在 | 确认后加 `--force` |
| `CONFIRM_REQUIRED` | 删除未带 `--yes`（退出码 3） | 用户确认后加 `--yes` |
| `INVALID_PATH` / `INVALID_NAME` | 非法路径/文件名 | 修正参数（不能有 `..`、`/` 等） |
| `LOCAL_NOT_FOUND` / `LOCAL_NOT_FILE` / `IS_DIR` / `IS_DIR_LOCAL` | 本地/远程文件类型不符 | 修正参数；目录操作加 `-r` |
| `SIZE_MISMATCH` | 上传/下载后字节数不一致 | 用 `ls` / 本地文件检查，必要时重试 |
| `UPLOAD_FAILED` / `DOWNLOAD_FAILED` / `MOVE_FAILED` / `DELETE_FAILED` / `MKDIR_FAILED` | 上游操作失败 | 看 `message`，稍后重试 |
| `NETWORK` / `UPSTREAM_ERROR` | 网络或 iCloud 接口错误 | 稍后重试 |
| `DEPENDENCY_MISSING` | 没装 pyicloud | 重新运行 `bash install.sh` |
| `SELFTEST_FAILED` | 自检失败 | 看 `detail.checks` |
| `INTERNAL_ERROR` | 未预期错误 | 看 `message` |

## 验收清单（在云电脑上逐项执行，全程不打开浏览器）

```bash
muse-icloud selftest                                   # 1. 离线自检 passed
muse-icloud auth login --email "$ICLOUD_EMAIL"         # 2. 登录（或 NEED_2FA → --code）
muse-icloud status                                     # 3. authenticated: true, region: cn|global
muse-icloud ls /                                       # 4. 列出根目录
muse-icloud quota                                      # 5. 返回用量数字

# 6. 上传 → 下载比对 → 管理 → 清理
printf 'muse-icloud smoke %s\n' "$(date -u +%FT%TZ)" > /tmp/muse-icloud-smoke.txt
muse-icloud upload /tmp/muse-icloud-smoke.txt /muse-icloud-smoke.txt --overwrite
muse-icloud stat /muse-icloud-smoke.txt
muse-icloud download /muse-icloud-smoke.txt /tmp/muse-icloud-smoke.back.txt --force
cmp /tmp/muse-icloud-smoke.txt /tmp/muse-icloud-smoke.back.txt && echo DOWNLOAD_MATCH
muse-icloud mkdir /muse-icloud-test -p
muse-icloud mv /muse-icloud-smoke.txt /muse-icloud-test/smoke-renamed.txt
muse-icloud search smoke --path /muse-icloud-test
muse-icloud rm /muse-icloud-test/smoke-renamed.txt --yes
muse-icloud rm /muse-icloud-test --yes
```

预期：`DOWNLOAD_MATCH`、`mv` 后 `ls /muse-icloud-test` 能看到 `smoke-renamed.txt`、最后的 `rm` 返回 `{"removed": ..., "mode": "trash", "recoverable": true}`（文件进了 iCloud 的“最近删除”）。

## 故障排查

| 现象 | 处理 |
|---|---|
| `command not found: muse-icloud` | 用 `~/.local/bin/muse-icloud` 全路径，或 `export PATH="$HOME/.local/bin:$PATH"` |
| `install.sh` 报 `python3-venv` 缺失 | `apt-get install -y python3-venv python3-pip` 后重跑；脚本也会尝试 `pip --user` 回退 |
| `pip install pyicloud` 失败 | 看 `~/.local/share/muse-icloud/pip-error.log`；检查云电脑能否访问 pypi.org |
| `AUTH_FAILED` | 确认用的是 **App 专用密码**而不是 Apple ID 主密码；确认 `--region` 匹配（先试 auto） |
| `NEED_2FA` 反复出现 | 验证码过期/已用过；重新不带 `--code` 发新码后立刻输入；或改用 App 专用密码 |
| 上传报 `429`/超时 | 文件大或 iCloud 限流，稍后重试；先用 `ls` 确认是否已上传成功 |
| 中文乱码 | 工具固定以 UTF-8 输出 JSON；终端设置 `export PYTHONUTF8=1` |

## 限制与安全

- **非官方接口**：`pyicloud` 通过 iCloud 网页端 API 工作；Apple 改接口可能暂时失效，届时升级包（`pip install -U pyicloud`）即可。只操作 **iCloud Drive**，不触碰照片、邮件、日历、Find My。
- **凭据**：优先用环境变量（`ICLOUD_EMAIL` / `ICLOUD_PASSWORD`）；`--save-password` 会把密码写入 `~/.config/muse-icloud/config.json`（0600）。不要用 Apple ID 主密码当默认方案，优先 App 专用密码。
- **删除**：必须显式 `--yes`；默认移入“最近删除”（30 天内可恢复），`--permanent` 才是永久删除。
- **会话**：登录 cookie 存 `~/.config/muse-icloud/cookies/`；`auth logout` 清除。
- **单文件路径规范**：远程路径统一以 `/` 开头并代表 iCloud Drive 根目录；不支持 `..`。

## 卸载

```bash
rm -rf ~/.local/share/muse-icloud ~/.local/bin/muse-icloud ~/.config/muse-icloud
# 并删除 ~/.bashrc / ~/.profile 里 "# muse-icloud PATH" 那一行
```

## 已知问题（Known Issues）

- **两步验证反复出现**：验证码过期/已用过会触发 `NEED_2FA`，重新触发新验证码后立刻输入，或改用 App 专用密码；应用专用密码路线在部分账号上可能失败，优先主密码+两步验证。
- **区域判定**：默认 `--region auto` 先试国际区再试中国区；判定不对时显式指定 `--region cn` 或 `--region global`。
- **上游操作失败**：上传/下载/移动/删除失败看返回的 `message`/`detail`，稍后重试；大文件与小文件批量传输速度受 iCloud 接口限制。
- **远程路径规范**：路径以 `/` 开头代表 Drive 根目录，不支持 `..`。
