# bambu-muse

**给 Muse 用的拓竹 3D 打印工具**：部署在装了 Linux 版 Bambu Studio 的云电脑上，Muse 通过一个带令牌的 MCP 端点远程调用它，完成 **切片 → 派发 → 起打 → 看状态/暂停/继续/停止**。打印机保持云模式（不用开「仅局域网 + 开发者模式」），**Bambu Handy 照常可用**。

> 需求原话："做一个 muse 工具部署在云电脑上，让 muse 可以使用电脑上安装的 Linux 版本的拓竹 studio 进行切片、打发、起打等操作，从云接到打印机"。"打发"按"派发"理解。

---

## 1. 能做什么、不能做什么

| 环节 | 实现方式 | 状态 |
|---|---|---|
| 切片（STL/3MF/STEP/OBJ → `.gcode.3mf`） | 直接调云电脑上的 `bambu-studio` 命令行（无桌面时套 `xvfb-run`）；自动展开 Studio 自带预设的 `inherits/include` 继承链 | ✅ 已实测（见 §9） |
| 预计时间 / 耗材克数 / 各槽用料 | 解析切片产出的 `result.json` + `slice_info.config` | ✅ 已实测 |
| 派发到打印机（云上传） | 云引擎（开源项目 `bambu-cloud-mcp`）加载 **Bambu Studio 自带的网络插件**，走 Studio 自己的云通道 | ⚠️ 依赖引擎，见 §6 |
| 起打 | 同上：引擎 `preflight_print` 拿一次性 `preview_id` → `print_file` 经拓竹云下发 | ⚠️ 见 §6 |
| 状态 / 相机 / 历史 / 暂停继续停止 | 引擎 `get_status` 等工具，本工具透传 | ⚠️ 暂停/继续/停止在云模式下对 Studio 版本敏感，见 §6.4 |
| 模型修复、预览评审、自动调整摆放 | 不做（`arrange` 仅自动排盘） | ❌ |

**为什么"派发/起打"不是自己写协议？** 拓竹 2025 年起在云模式和普通局域网模式下启用打印控制授权：起打（LAN 或云）必须由 Bambu Studio / Bambu Connect 或装了官方网络插件的客户端发出，第三方直接调云 HTTP / MQTT 会被拒（`403` / `84033543 mqtt message verify failed`）。Bambu Studio **命令行本身只切片、不能发送**，Bambu Connect **没有 Linux 版**。目前 Linux 上不开启开发者模式还能走通云起打的公开可行路径，就是开源引擎 `bambu-cloud-mcp`（加载你已登录的 Studio 的网络插件，用官方签名）。所以本工具的分工是：**切片自己写（可控、已实测），云派发交给引擎，外面包一层带令牌的 HTTP MCP + 确认闸 + 给 Muse 的说明书**。

---

## 2. 架构

```
                 Muse（本机 / 任何地方）
                         │  Streamable HTTP + Bearer Token
                         ▼
      ┌──────────────────────────────────────────────┐
      │  云电脑 Linux                                │
      │  bambu-muse MCP server  :8787/mcp            │
      │   ├─ bambu_slice  ──► bambu-studio CLI       │
      │   │                   (xvfb-run, 预设展开)     │
      │   │                   → jobs/<id>/*.gcode.3mf │
      │   │                                           │
      │   └─ bambu_status / bambu_print / ...        │
      │            │ stdio JSON-RPC                  │
      │            ▼                                 │
      │      bambu-cloud-mcp 引擎（Node + C++ agent） │
      │      加载 ~/.config/BambuStudio 的官方网络插件  │
      └────────────┼─────────────────────────────────┘
                   │ 拓竹云（api.bambulab.cn / 云 MQTT / 云存储）
                   ▼
            拓竹 X2D / A1（云模式，Handy 正常）
```

---

## 3. 目录结构

```
bambu-muse/
├── README.md                     ← 本文件
├── SKILL.md                      ← 给 Muse 的操作手册（用法、确认规则、机型要点）
├── install.sh                    ← 云电脑一键安装（--with-engine 顺带装云引擎，--service 注册 systemd 用户服务）
├── config.example.json           ← 配置样例（路径：~/.config/bambu-muse/config.json）
├── pyproject.toml                ← 可选 pip install -e . （获得 bambu-muse 命令）
├── muse/mcp-config.example.json  ← 给 Muse 的 mcpServers 片段
├── samples/cube_20mm.stl         ← 冒烟用 20mm 方块
├── scripts/
│   ├── install_engine.sh         ← 安装/构建 bambu-cloud-mcp
│   └── smoke.sh                  ← 只切不打的冒烟测试
├── bambu_muse/                   ← 全部源码（零第三方依赖，纯标准库，Python ≥3.10）
│   ├── __main__.py               ← 命令行：doctor / presets / slice / jobs / serve / token / engine
│   ├── config.py                 ← 配置与令牌
│   ├── studio.py                 ← 探测 Bambu Studio（PATH / AppImage / 解包 / Flatpak / Windows / xvfb）
│   ├── presets.py                ← BBL 预设继承链展开
│   ├── slicer.py                 ← 无头切片、产物校验、统计
│   ├── jobs.py                   ← jobs/<id>/ 管理
│   ├── protocol.py               ← MCP stdio 客户端（与引擎通信）
│   ├── cloud.py                  ← 引擎适配层
│   ├── diagnose.py               ← 环境自检
│   └── mcpserver.py              ← Streamable HTTP MCP 服务 + 15 个工具
└── tests/                        ← 自带测试（python -m unittest discover -s tests）
```

---

## 4. 部署（云电脑，Linux，约 5 分钟）

前提：云电脑上已经装了 Linux 版 Bambu Studio，并且**用它的图形界面登录过你的拓竹账号**（引擎要复用登录态）；`python3` ≥ 3.10。

```bash
# 1) 传包、解压、进入目录
unzip bambu-muse.zip && cd bambu-muse

# 2) 一键安装（装系统依赖见下面的提示；--with-engine 会克隆并构建云引擎）
bash install.sh --with-engine

# 3) 若上一步 doctor 报 studio 找不到 / 缺 xvfb，按提示修一下再验：
sudo apt install -y xvfb                      # 无桌面的服务器需要
bambu-muse doctor                             # 看 [FAIL] 行后面的修复建议

# 4) 冒烟：只切片不碰打印机（内置 20mm 方块，X2D 和 A1 各切一次）
bash scripts/smoke.sh

# 5) 启动 MCP 服务（install.sh --service 已注册成 systemd 用户服务；也可手动前台跑）
PYTHONPATH="$PWD" python3 -m bambu_muse serve
```

**Studio 路径自动探测**顺序：`config.json` 的 `studio.bin` → PATH 里的 `bambu-studio` → 常见解包目录（`/opt/bambu-studio/squashfs-root/AppRun` 等）→ `~/Applications/*Bambu*Studio*.AppImage` → Flatpak（`flatpak run com.bambulab.BambuStudio`）→ Windows 默认目录。
AppImage 报 FUSE 错时：`./BambuStudio.AppImage --appimage-extract`，然后把 `config.json` 的 `studio.bin` 指到解包出来的 `squashfs-root/AppRun`。

**端口与防火墙**：默认监听 `0.0.0.0:8787`。云控制台安全组放行 TCP 8787（**最好只放行你自己的出口 IP**）。不想开公网端口就走 SSH 隧道（见 §5）。

---

## 5. 接入 Muse

把 `muse/mcp-config.example.json` 里的条目并进 Muse 的 `mcpServers`（例如 `~/.workbuddy/mcp.json`）：

```json
"bambu-muse": {
  "type": "streamableHttp",
  "url": "http://<云电脑公网IP>:8787/mcp",
  "headers": { "Authorization": "Bearer <config.json 里的 server.token>" },
  "timeout": 600000
}
```

令牌在云电脑上 `bambu-muse token` 查看（`bambu-muse token --new` 可重置，旧令牌立即失效）。
**更安全的替代**：云电脑安全组不开放 8787，本地开隧道 `ssh -N -L 8787:127.0.0.1:8787 user@云电脑`，Muse 里 url 填 `http://127.0.0.1:8787/mcp`。
把 `SKILL.md` 的内容也喂给 Muse（作为技能/系统提示），它就知道什么时候该切片、起打前必须先问、`confirm=true` 怎么用。

自检（Muse 或 curl 都行）：

```bash
curl -s http://127.0.0.1:8787/healthz                     # {"ok":true,...}
# MCP 握手：
curl -s http://127.0.0.1:8787/mcp -H "Authorization: Bearer <token>" -H 'Content-Type: application/json' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}' | head -c 400
```

---

## 6. 云引擎（bambu-cloud-mcp）

本工具不重写云协议，派发/起打/状态都通过引擎。引擎是第三方开源项目（MIT，2026-12 活跃开发中），`install.sh --with-engine` 或 `bash scripts/install_engine.sh` 会克隆到 `~/bambu-cloud-mcp` 并 `npm ci && npm run build && npm run build:agent`。

### 6.1 安装前准备

1. **云电脑上的 Bambu Studio 必须登录过拓竹账号**（打开 Studio 图形界面登录一次即可，之后可以关掉；引擎复用 `~/.config/BambuStudio` 的登录态与网络插件）。
2. 引擎的运行依赖：Node.js 18+、make、g++、curl、ffmpeg、Python3 + Pillow（详见引擎 README；`install_engine.sh` 会检查基础项）。
3. 按引擎 README 导出切片预设：`cd ~/bambu-cloud-mcp && python3 scripts/export-presets.py --list`，再导出 machine / process / filament（引擎自带的 `slice_for_print` 需要）。

### 6.2 添加打印机

引擎需要知道打印机在哪。在 Muse 里：先 `bambu_engine_tools` 看 `add_printer` 的参数（IP、访问码、序列号），然后 `bambu_engine_call(tool="add_printer", arguments={...})` 把 X2D 和 A1 各加一次。之后 `bambu_status(printer=...)` 验证。

**网络前提（重要）**：引擎的云模式起打（`start_local_print_with_record`）通常是"把文件传上去 + 在拓竹云登记任务"，上传那一段可能仍需云电脑能访问打印机的局域网地址（FTPS 990 / MQTT 8883），部分路径会回退到纯云上传。所以：
- 如果云电脑和打印机在同一局域网 / 已有组网（Tailscale、ZeroTier 等）：直接填打印机在该网络里的 IP 即可。
- 如果云电脑是公网 VPS、家里打印机在 NAT 后面：先实测 `bambu_engine_call("get_status")` 与 `preflight_print`/`print_file`；若报连不上打印机，两条路——在云电脑和家里常开设备之间组网（让云电脑能访问打印机 990/8883），或改成"云电脑只管切片、派发交给家里那台常开的电脑"。

### 6.3 起打流程（引擎原生）

```
bambu_engine_tools()                          # 看真实参数
bambu_engine_call("slice_for_print", {...})    # 引擎用你的 Studio 预设切片并展示
bambu_engine_call("preflight_print", {...})    # 检查耗材/AMS 匹配，返回 preview_id（10 分钟有效、一次性）
bambu_print(preview_id=..., confirm=true)      # 走拓竹云上传 + 起打，看 print_outcome
bambu_status(printer=...)                      # 看进度
```

`print_outcome` 取值：`started`（成功）/ `submitted` / `not_sent` / `rejected` / `unknown`（**可能已到打印机，先查状态，别重发**）。
也支持把本工具切好的任务交给引擎：`bambu_preflight_print(job_id="...")` 会把 `jobs/<id>/*.gcode.3mf` 作为 `file` 传给引擎 `preflight_print`；引擎若不接受该文件（比如要求必须由它自己的 `slice_for_print` 产出），以其报错为准，改走 6.3 的原生流程。

### 6.4 已知限制（照实写在前头）

- **中国区账号**：引擎文档没有明确写 `api.bambulab.cn` / 中国区支持（社区验证集中在北美/欧洲区）。你如果是国区账号，先跑 `bambu_engine_call("get_status")` 看能否连上；不行就是引擎侧不支持，这个工具改不了，只能等引擎更新或换路线。
- **机型验证情况**（截至 2026-12，来自引擎 README）：Linux + X1 云模式全流程验证；Linux + X2D（Ubuntu 24.04 + Studio AppImage 02.09.02.65）验证了状态、切片、历史、相机，**起打未在该报告中明确**；H2C + 4 AMS 社区验证了三色 `print_file` 成功。**A1 和 X2D 的云起打属于"按同一机制可用、但需你实测确认"**。
- **暂停 / 继续 / 停止**：云模式下引擎需要额外做 `setup:signing`（从 Studio 提取签名材料），文档写明只在 Linux Flatpak + Studio 2.08.02 验证过，2.09.02 有已知问题（引擎 issue #41）。失败时直接把报错给用户，让他用 Handy / Studio 操作。
- **版本敏感**：引擎依赖 Studio 网络插件的内部行为，Studio 升级后可能失效；升级前先确认引擎 README 的兼容表。
- **合规**：引擎通过加载你本机已登录的 Studio 网络插件工作（不修改 Studio、不开开发者模式），属于社区逆向集成，请自行评估使用风险，仅用于你自己的设备和账号。

---

## 7. 给 Muse 的工具清单（`POST /mcp`，15 个）

| 工具 | 作用 | 关键参数 |
|---|---|---|
| `bambu_doctor` | 环境自检 | — |
| `bambu_printers` | 列出打印机与默认预设 | — |
| `bambu_list_presets` | 查 Studio 预设名 | `printer`, `kind`(machine/process/filament), `query` |
| `bambu_upload_model` | 上传模型到云电脑 | `filename`, `content_base64` |
| `bambu_slice` | 无头切片 → `.gcode.3mf` + 预计时间/克数 | `model_path` 或 `model_base64`+`filename`；`printer`(x2d/a1)、`process`、`filaments[]`、`plate`、`arrange`、`orient`、`overrides` |
| `bambu_jobs` / `bambu_job` | 任务列表 / 详情 | `limit` / `job_id` |
| `bambu_status` | 实时打印状态（引擎 `get_status`） | `printer` |
| `bambu_preflight_print` | 打印前检查，返回 `preview_id` | `job_id` 或 `arguments{...}` |
| `bambu_print` | 云起打（引擎 `print_file`） | `confirm=true`、`preview_id`、`ams_slot`/`ams_mapping`、`arguments` |
| `bambu_pause` / `bambu_resume` / `bambu_stop` | 暂停/继续/停止 | `confirm=true`、`printer`、`arguments` |
| `bambu_engine_tools` | 列出引擎全部工具及参数 | — |
| `bambu_engine_call` | 透传调用任意引擎工具（高级/兜底） | `tool`、`arguments`、控制类需 `confirm=true` |

确认闸：`bambu_print` / `bambu_pause` / `bambu_resume` / `bambu_stop`，以及 `bambu_engine_call` 调用 `print_file`、`pause_print`、`resume_print`、`stop_print`、`delete_file`、`start_print(s)`、`gcode_line`、`set_bed_temp` 时，**必须**显式 `confirm=true`，否则直接返回中文拒绝原因，不触达引擎。

---

## 8. 命令行用法（在云电脑上直接调试，不走 MCP）

```bash
bambu-muse doctor                                         # 环境自检（--json 机器可读）
bambu-muse presets --printer x2d --kind process --query 0.16
bambu-muse slice model.stl --printer x2d                  # 默认工艺/耗材
bambu-muse slice model.stl --printer a1 --process "0.24mm Draft @BBL A1" \
    --override sparse_infill_density=15% --override enable_support=true --orient
bambu-muse jobs
bambu-muse token                                          # 查看令牌；--new 重置
bambu-muse engine tools                                   # 引擎工具列表
bambu-muse engine call get_status '{"printer":"x2d"}'
bambu-muse serve                                          # 启动 MCP HTTP 服务
```

配置在 `~/.config/bambu-muse/config.json`（首次运行自动生成，权限 600，含随机令牌）。字段见 `config.example.json`；`BAMBU_MUSE_HOME` 可整体替换配置/数据目录（测试用），`BAMBU_MUSE_TOKEN` 可覆盖令牌。

---

## 9. 实测记录（诚实版）

**这台开发机上已实际跑通**（Windows，Bambu Studio 02.07.01.62 官方安装版，真实 BBL 预设）：

- 预设继承链展开：`Bambu Lab X2D 0.4 nozzle` / `0.20mm Standard @BBL X2D` / `Bambu PLA Basic @BBL X2D 0.4 nozzle` 与 A1 对应预设展开为完整配置（含 `include` 模板 gcode）。
- 真实切片：`samples/cube_20mm.stl` →
  - X2D + 0.20mm Standard：831 s / 3.66 g；0.24mm Standard + 覆盖 `sparse_infill_density=15%` + 支撑：761 s / 3.72 g
  - A1 + 0.20mm Standard：1160 s / 3.72 g；`--orient 1` 与 override 组合：1149 s / 3.37 g
  - 产物校验：3mf 内含 `Metadata/plate_1.gcode`、`Metadata/project_settings.config`、`Metadata/slice_info.config`；中文文件名输入 OK。
- 踩到并修掉的坑：① `--datadir` 指向空目录会让 Studio 直接以 `-2` 退出（已不用 `--datadir`）；② 这版 Studio 裸 `--orient` 直接崩，必须写 `--orient 1`；③ `--load-filaments` 数量超过实际耗材会崩，按数量传。
- MCP HTTP 服务：401/202/405/初始化/工具清单/`tools/call` 切片/确认闸/引擎不可用报错/带图片内容透传（用假引擎），全部有自动测试（`python -m unittest discover -s tests`，12 项通过）。

**未在本机验证（需要你在云电脑上确认）**：

- Linux 下 `xvfb-run` 套壳切片、AppImage / Flatpak 路径探测（代码路径已写，没机会在 Linux 实跑）。
- 真实 `bambu-cloud-mcp` 引擎的安装构建与云起打（本机没装 Node 版引擎、也没有真打印机可连）。第一次请按 §4 顺序，先 `bambu_doctor`，再 `bash scripts/smoke.sh`，最后在 Muse 里走 `bambu_engine_tools` → `get_status` 验证引擎。
- 引擎对国区账号、X2D/A1 云起打、暂停继续停止的支持程度（§6.4）。

---

## 10. 排障

| 现象 | 原因 / 处理 |
|---|---|
| `studio` 检查 FAIL | 在 `config.json` 的 `studio.bin` 填 `bambu-studio` 可执行文件路径；AppImage 报 FUSE 错就 `--appimage-extract` 后指向 `squashfs-root/AppRun` |
| `studio_profiles` FAIL | `studio.resources` 指向 Studio 的 `resources` 目录（里面要有 `profiles/BBL/machine`） |
| 切片报 `Failed to load Qt platform plugin "xcb"` / `could not connect to display` | 没桌面又没装 xvfb：`sudo apt install -y xvfb`，确认 `studio.use_xvfb=true` 且没设 `DISPLAY` 到坏值 |
| 切片 `exit code -2`（无 result.json） | 参数写法问题：别传 `--datadir` 空目录；`--orient` 要带值（本工具已处理） |
| 切片结果 `error_string` 非 Success | 看 `jobs/<id>/slice.log` 与 `job.json` 里的日志尾部；常见是预设不匹配机型、模型越界、耗材槽数不对 |
| `bambu_status` 报"云引擎不可用" | 没装引擎或 `engine.dir` 不对：`bash scripts/install_engine.sh`，再 `bambu-muse doctor` |
| 引擎报 403 / 验证失败 / 找不到 key | 见 §6.4：账号区域、Studio 版本、signing 限制；把引擎原文报错留存 |
| Muse 连不上 8787 | 安全组/防火墙是否放行；服务是否在跑（`systemctl --user status bambu-muse` 或 `curl /healthz`）；令牌是否带对 |
| 起打后 `print_outcome=unknown` | 先 `bambu_status` 看打印机是否已在打，别重复发送 |

---

## 11. 安全

- 服务默认监听 `0.0.0.0`，所有 `/mcp` 请求都要 `Authorization: Bearer <token>`；`/healthz` 不带业务数据。**建议安全组只放行你的 IP** 或走 SSH 隧道。
- 访问码、账号会话属于引擎/Studio 的配置（`~/.config/BambuStudio`、`~/.bambu-mcp` 等），本工具不读不写不打印它们；`config.json` 里只有监听地址与令牌（权限 600）。
- 起打/暂停/继续/停止/删除文件必须 `confirm=true`；Muse 的 SKILL 里也写了"先问用户再打"。
- 模型通过 base64 上传上限 80MB；更大的模型请直接放到云电脑上用 `model_path`。
