# bambu-muse v0.7.0

Muse 现在能直接搜索 MakerWorld、按打印配置下载 3MF 工程。试着说「在 MakerWorld 国内站找一个适合 A1 的手机支架，列出可选配置」，或把模型分享链接发给 Muse，说明「只下载这个配置」。首次使用请先看下面的授权说明。

> 从老版本升级时请重新切片、核对卡片并重新预检。旧版预检记录缺少打印机和盘号，不能继续使用。详见 [升级说明](HANDOVER.md) 和下文 §6.3。

**给 Muse 用的拓竹 3D 打印工具**：部署在装了 Linux 版 Bambu Studio 的云电脑上，Muse 通过一个带令牌的 MCP 端点远程调用它，完成 **同步打印机 → 切片 → 检查/修正 → 预览卡片 → 派发 → 起打 → 看状态/暂停/继续/停止**。打印机保持云模式（不用开「仅局域网 + 开发者模式」），**Bambu Handy 照常可用**。切片时会自动核对打印机上的 AMS 与外挂料盘耗材，生成带预览图的检查卡片，并实时查一遍拓竹官方 Wiki。

> 需求原话："做一个 muse 工具部署在云电脑上，让 muse 可以使用电脑上安装的 Linux 版本的拓竹 studio 进行切片、打发、起打等操作，从云接到打印机"。"打发"按"派发"理解。

---

## 1. 能做什么、不能做什么

### 从 MakerWorld 下载模型

入口在 Muse 对话和命令行。可用关键词搜索，也可直接传国内站或国际站的 HTTPS 模型页链接。带有 `#profileId-8986` 的链接会选中对应配置。只有一个打印配置时可直接下载。未选配置且有多个候选时，Muse 会列出机型、喷嘴、盘数、耗材、时长和 AMS 需求，等用户选定。站点给出的时间和用量只供参考。

**下载授权**

| 站点 | 搜索及公开详情 | 获取 3MF |
|---|---|---|
| 国内站 `cn` | 默认使用，无需登录 | 在服务端配置 `makerworld.cn_token_file`，指向已有权限的国内站授权文件 |
| 国际站 `global` | 加 `--region global` 或使用国际站分享链接 | 默认调用云引擎的 `makerworld_download`。在云引擎安装目录运行一次 `npm run login` 完成 MakerWorld 登录。也可配置 `makerworld.global_token_file` 使用直连下载 |

配置文件默认为 `~/.config/bambu-muse/config.json`。保留已有配置，按需添加这一段。示例中的文件路径需要换成服务账号可读的实际路径。

```json
{
  "makerworld": {
    "region": "cn",
    "cn_token_file": "~/.config/bambu-muse/makerworld-cn.token",
    "global_token_file": "",
    "timeout_s": 30,
    "max_mb": 256
  }
}
```

直连授权文件仅放一行对应站点的有效访问令牌，不带 `Bearer` 前缀。请给文件设置仅服务账号可读的权限，例如 Linux 下使用 `chmod 600`。登录 Bambu Studio 不会自动为本工具的国内站下载授权。当前未提供国内站交互登录。若没有可用授权，可在官方客户端完成下载，再交给本地文件入口。请勿将账号密码、Cookie 或令牌发送给 Muse。服务端的 MCP 访问令牌也不能用于 MakerWorld。

修改配置后重启服务并刷新 Muse 工具清单。`bambu-muse doctor` 显示两站下载配置，检查时不读取令牌内容，授权有效性以实际下载结果为准。遇到登录、验证码或权限限制时停止，按站点提示处理。使用模型时请遵守作者标注的许可。

```bash
bambu-muse makerworld search "手机支架" --limit 5
bambu-muse makerworld info 125824 --region cn
bambu-muse makerworld download 125824 --region cn --instance-id 8986 --json
bambu-muse makerworld info 'https://makerworld.com/en/models/40146-benchy-bambu-pla-basic'
```

数字模型 ID 和搜索默认使用 `makerworld.region`。链接优先按域名识别站点。选配置请传 `profiles[].instance_id`。模型 ID、配置编号和打印盘号分别表示三个不同的值。命令行退出码 0 表示成功，1 表示失败，2 可能表示还需选择配置，程序可检查 `needs_selection`。每个子命令均支持 `--json`。

下载成功返回 `model_path`、`bytes`、`sha256`、模型来源、许可和选中的配置。文件保存在数据目录的 `uploads/makerworld/` 中。用户要求继续切片时，可把 `slice_args` 直接传给 `bambu_slice`，再按需指定 `printer` 和 `plate`。初次切片采用 `arrange=false`，保留作者排盘，原有越界修正仍可能重排。切片使用本地机型、工艺和耗材预设，请检查预览与报告。下载不会自动切片、派发或打印。

单个 3MF 默认上限为 256 MiB，最多 1 万个归档成员，展开后合计不超过 2 GiB。直连请求的单次网络超时默认 30 秒，逐块下载。国际站云引擎由 `engine.timeout_s` 控制，先下载至独立临时目录，再按大小限制校验保存。两种路径均检查已知文件大小、ZIP 完整性和 3D 模型结构。不会执行内嵌的 G-code。仅提供原始 STL 等文件、没有打印配置的模型暂不支持此下载入口。

### 功能概览

| 环节 | 实现方式 | 状态 |
|---|---|---|
| 切片前同步打印机 | 云引擎 `get_status`（JSON）→ 解析 AMS 各槽与外挂料盘（slot 254/255，`vir_slot` 与 `vt_tray` 都读）的材料/子类型/**filament_id（tray_info_idx，品牌型号）**/颜色/余量/**喷嘴温度范围（nozzle_temp_min/max，仅展示）**、喷嘴直径与**流量类型（标准/高流量）**；品牌按 `filament_id` 反查本机预设（含用户自建预设目录）显示品牌名；与切片要用的耗材预设、机型喷嘴逐项核对。`auto_fix` 可对齐喷嘴/挤出机、按槽位换耗材预设；显式槽位材料不符也自动换预设且保持槽位不变（v0.6.2）；X2D/H2D 按 physical id 1=左、0=右重排为 Studio 顺序（v0.6.4） | ✅ 已实测（用假引擎的实时状态结构，见 §9）；真实引擎待云电脑确认 |
| 切片（STL/3MF/STEP/OBJ → `.gcode.3mf`） | 直接调云电脑上的 `bambu-studio` 命令行（无桌面时套 `xvfb-run`）；自动展开 Studio 自带预设的 `inherits/include` 继承链 | ✅ 已实测（见 §9） |
| 预计时间 / 耗材克数 / 各槽用料 | 解析切片产出的 `result.json` + `slice_info.config` | ✅ 已实测 |
| 切片后检查 + 自动修正 | 从 3mf 取盘面预览图（没有时自动软件渲染兜底）；检查越界/空盘/超高/悬垂无支撑/切片器警告/耗时/耗材统计；能修的自动改（打印机实际材料（AMS 或外挂料盘）不符→换预设；越界且未排盘→开启排盘重切）并记录 changes | ✅ 已实测 |
| 检查卡片 | 每个切片任务生成 `card.html`：首屏只放重要信息（预览图、预计时间/耗材/层高/喷嘴、同步速览、自动修正、错误与警告），耗材匹配表 / 完整同步 / 检查明细 / Wiki 参考折叠展示，点开再看 | ✅ 已实测（含浏览器截图检查） |
| 拓竹 Wiki | 每次切片 / 预检 / 起打 / 暂停继续停止 / 状态 自动实时搜一遍 wiki.bambulab.com 并读 1–2 篇（JSON 缓存正文 7 天）；另给 Muse 两个 wiki 查询工具 | ✅ 已实测（真实访问 wiki） |
| 派发到打印机（云上传） | 云引擎（开源项目 `bambu-cloud-mcp`）加载 **Bambu Studio 自带的网络插件**，走 Studio 自己的云通道 | ⚠️ 依赖引擎，见 §6 |
| 起打 | 预检通过并经用户确认后，用 `bambu_print(job_id=..., preview_id=..., confirm=true)` 提交。服务自动使用同一文件、打印机、盘号和槽位 | ⚠️ 见 §6 |
| 状态 / 相机 / 历史 / 暂停继续停止 | 引擎 `get_status` 等工具，本工具透传；`bambu_status` 额外返回解析好的 `spools`（AMS 已装槽位 + 外挂料盘 254/255）和 `nozzle_units`（左右喷嘴直径与流量类型）；返回里附 `wiki` 建议 | ⚠️ 暂停/继续/停止在云模式下对 Studio 版本敏感，见 §6.4 |
| 网格修复、完整视觉评审、自动换支撑 | 不做：审查只覆盖上面能验证的项；`enable_support` 等工艺改动只会作为警告建议，不会偷偷改 | ❌ |

### 1.1 一次切片的完整流程（v0.2.0 起，v0.3.0 加入外挂料盘）

```
bambu_slice
  ① 同步打印机：引擎 get_status → 解析 AMS 槽位 / 外挂料盘（254/255）/ 喷嘴（离线或没装引擎 → 记一条警告，仍可切片）
  ② 核对耗材：切片预设的材料（PLA/PETG/ABS…）必须和打印机上某个装料位置（AMS 或外挂料盘）对得上
       · 对得上 → 记下 ams_mapping（耗材编号 → 槽位 0–15 或 254/255），起打时自动复用
      · 对不上但打印机上只装了一种材料、且本机有匹配预设 → 自动换预设并记入 changes
        （材料/子类型一致优先；支持 `@Bambu Lab <机型>` 与 `@BBL <机型>` 后缀）
      · 显式指定槽位（如 --ams-slot 254）但材料不符 → auto_fix 按该槽位实际耗材换预设，保持槽位不变（v0.6.2）
       · 预设的 filament_id 与槽位上报的 filament_id（tray_info_idx）不同 → auto_fix 按该槽位型号自动换成同型号预设
         （如用户自建的“大简 PETG HF”，含用户预设目录）；本机没有该型号预设时退回按材料/子类型选并给
         `filament_id_unverified` 警告（不拦）；auto_fix=false 时拦截（品牌/型号不符）
       · 双喷嘴：喷嘴流量（标准/高流量）或耗材所在喷嘴与机型配置不一致 → 拦截；
         auto_fix 会自动覆盖 nozzle_volume_type / filament_map 并记入 changes（v0.6.0，防 05FE_803C 暂停）
       · 在线但对不上又修不了 → 不切片，返回逐条原因
  ③ 切片（Bambu Studio CLI）
  ④ 审查：越界（可自动 arrange 重切一次）/ 空盘 / 超高 / 悬垂面无支撑（仅 STL）/ 切片器 warning / 耗时 / 耗材统计
  ⑤ 取预览图：3mf 里的 Metadata/plate_N.png → jobs/<id>/preview.png；
     没有（Linux 无头 Studio 缺 OpenGL 时不写缩略图）→ 用输入模型软件渲染兜底，来源记在 report.preview.source
  ⑥ 实时查 Wiki：机型首次打印页 + 对应耗材指南页（filament/pla、filament/petg…）
  ⑦ 生成卡片：jobs/<id>/card.html（自包含单文件）+ job.json 的 report
```

**打印机耗材型号核对（v0.5.0 起；v0.5.1 起去掉温度核对）**：
- 拓竹屏幕上“编辑耗材”里设的耗材信息会随状态上报：`nozzle_temp_min`/`nozzle_temp_max`（如 PETG HF 220–270℃）和 `tray_info_idx`（即耗材的 `filament_id`，如 `GFA00`=Bambu PLA Basic、`GFG02`=Bambu PETG HF、`GFG99`=Generic PETG；AMS 槽位和外挂料盘都有，但外挂料盘常为空 = 没填品牌）。
- 这些字段会解析进快照（`bambu_status.spools.*.filament_id/temp_min/temp_max`、`report.sync.*.filament_id`、`filament_checks[].actual_filament_id / expected_filament_id / filament_id_match`；`printer_temp`/`preset_temp` 仍保留但只用于展示）。
- **`filament_id` 核对**：预设的 `filament_id` 与槽位上报的 `filament_id` 都可见且不相等 → `filament_id_mismatch`，**拦截切片**（品牌/型号不符）。任一方没上报（例如外挂料盘没填品牌）或自定义预设用的是本机生成的非 `GF…` 编号 → 这一项记为“无法比较”，不误拦（也不再有温度兜底）。
- **温度范围不参与核对（v0.5.1 起去掉）**：打印机槽位设置的 `nozzle_temp_min/max` 与预设的 `nozzle_temperature_range_low/high` 仍会解析并在状态/卡片里展示，但不再拦截、不产生警告。原因：同一卷料在打印机“编辑耗材”里设的范围和 Studio 预设经常不同（实测大简 PETG HF 打印机 220–270℃、预设 230–270℃），且不同品牌预设温度常常一样，拿温度拦切片会误伤；v0.4.0 的 `temp_range_diff` 警告与 v0.5.0 的 `temp_range_mismatch` 拦截都已移除。
- 自动换预设时优先挑 `filament_id` 与槽位一致的预设；不再按温度范围加权（v0.5.1 起）。
- 被拦时按报错换用与槽位一致的预设（`bambu_list_presets` 可查），或把打印机槽位的耗材改成与预设一致；确认无误要用 `sync=false` 跳过核对需先征得用户同意。

**用户自建预设 / 品牌名 / 外挂余量 / 喷嘴左右（v0.6.1）**：
- **用户自建预设也进预设库**：`PresetLibrary(profiles_dir, user_dirs=…)` 除 Studio 自带 `resources/profiles/BBL` 外，还索引用户预设目录（Linux `~/.config/BambuStudio/user/<uid>`、Flatpak `~/.var/app/com.bambulab.BambuStudio/{config,data}/BambuStudio/user/<uid>`、Windows `%APPDATA%/BambuStudio/user/<uid>`；也可在 config 的 `studio.user_dir` 指定）。`origin()` 区分 `system`/`user`；`bambu_list_presets` 返回 `user_presets`（全部用户自建预设，不受 query 过滤）/`user_count`/`user_dirs`，`presets` 上限 120；`doctor` 的 `preset_index` 显示用户预设数量，并新增 `user_presets` 项列出扫描到的目录。
- **品牌名反查**：`sync.resolve_filament_brand(lib, filament_id)` 按槽位 `filament_id`（`tray_info_idx`）在本机预设里找同 ID 预设 → `brand`（如“大简”）、`brand_preset`（如 `大简 PETG HF @Bambu Lab X2D 0.4 nozzle`）、`brand_source`、`brand_note`；`attach_brands()` 把结果写到快照里每个已装料槽位（AMS + 外挂）。`bambu_status.spools.*`、`report.sync.trays/external`、`filament_checks[].actual_brand/actual_brand_preset/actual_brand_note`、卡片 chip / 匹配表、摘要都显示品牌名；查不到（例如 255 上报 `GFZZ99` 而本机没有该预设）时 `brand_note` 写明原因，卡片显示「品牌未识别：…」。
- **外挂余量 0 不再误报**：`vir_slot`/`vt_tray` 的 `remain` 为 0 / -1 / 缺省时一律当未知（`None`），不触发 `low_filament` 0% 警告；AMS 的 0% 仍当“空了”提醒。
- **喷嘴左右统一**：`nozzle_units[]` 每项加 `side_label`（`左主喷嘴` / `右辅助喷嘴`），新增 `nozzle_summary`（如「左主喷嘴 0.4mm 标准 · 右辅助喷嘴 0.4mm 高流量」）；`bambu_status` 顶层与 `spools`、`report.sync`、卡片（「左主 … · 右辅 …」）、摘要共用这一份。X2D/H2D 的 MQTT physical id 是 **1=左、0=右**，而 Studio 切片数组是 **index 0=左、index 1=右**；v0.6.4 起先按 physical id 重排，再生成 Studio 配置。`bambu_status` / `bambu_engine_call(get_status)` 会把引擎 markdown 的 `**Nozzles:**` 段替换成统一后的中文说明，避免把物理编号和切片数组顺序混用。
- **auto_fix 处理 `filament_id_mismatch`**：按槽位 `filament_id` 调 `find_preset_for_material` 找同型号预设（用户预设 +10 分优先）并记 `filament_auto_switch`；如果本机没有任何预设带这个 `filament_id`，把 `filament_id_mismatch` 降级为 `filament_id_unverified` 警告（`filament_checks[].filament_id_match=null`）继续切片，不再直接拦。

**双喷嘴流量类型与耗材所在喷嘴对齐（v0.6.0 起，防 `05FE_803C` 暂停）**：
- X2D/H2D/H2C 这类双喷嘴机型，打印机上报的喷嘴流量类型（标准 / 高流量 / TPU 高流量 / E3D 高流量）和耗材接在哪一侧喷嘴必须与切片机型配置一致，否则起打后打印机会暂停并报 `05FE_803C`（左/右喷嘴设置与切片文件不一致）。
- `sync.parse_status` 从 `device.nozzle.info[]` 解析每个喷嘴的直径与流量类型（固件编码 `HS01`=标准硬化钢、`HH01`=高流量硬化钢、`HU01`=TPU 高流量；也认 `flow_type`/`nozzle_volume_type` 等字段）→ `bambu_status.nozzle_units` / `report.sync.nozzle_units`。每项保留 `physical_id` / `raw_id`，但输出顺序固定为 Studio 的 **左、右**（extruder 1=左主喷嘴、2=右辅助喷嘴）；卡片和摘要显示「左主 0.4mm 高流量 · 右辅 0.4mm 标准」。
- `sync.compare` 新增两类拦截：`nozzle_flow_mismatch`（机型配置的 `nozzle_volume_type` 与打印机实际不一致）和 `extruder_mismatch`（耗材所在槽位物理接的喷嘴与机型配置 `filament_map` 分给的喷嘴不一致；外挂 254=左、255=右，AMS 按 `extruder_ams_count` 判断）。
- `bambu_slice(auto_fix=true)` 会自动调用 `sync.plan_machine_alignment` 生成 `nozzle_volume_type` / `default_nozzle_volume_type` / `filament_map` 覆盖，写进本次切片的机型配置（`machine_overrides`，不修改预设文件），并在 `changes` 记一条 `nozzle_align`、在 `report.machine_overrides` / `report.sync.machine_overrides` 留档；卡片和摘要展示对齐后的喷嘴。`filament_map` 使用字符串数组（如 `["2"]`）并同时写 `filament_map_mode="Manual"`，避免 Studio 拒绝整数数组或导出时回退到自动映射。
- **最终 3MF 审计（v0.6.4）**：切片成功后读取 `Metadata/project_settings.config`，核对 `nozzle_volume_type` / `filament_map` 是否真的写进产物；不一致就直接判切片失败，不把错误文件交给起打。由于 Studio 项目级 `Manual` 仍可能把盘级 `Metadata/model_settings.config` 导出成 `Auto For Flush`，工具还会把每个盘的 `filament_map_mode` / `filament_maps` 同步成手动映射；审计结果保存在 `job.settings.nozzle_audit` 与 `report.nozzle_audit`。
- 常驻引擎会话保存一次性 `preview_id`。本地任务的最近一次有效预检记录保存在 `job.json`，发起提交前即作废。超时或结果未知时，先查打印机状态，切勿重发。

**外挂料盘（slot 254/255）**：打印机上报的外挂料盘和 AMS 一起参与同步与匹配。`254` = 单喷嘴机型（如 A1）的外挂料盘，或双喷嘴机型（X2D/H2D）的左侧主喷嘴外挂；`255` = 双喷嘴机型的右侧辅助喷嘴外挂。状态字段：X/H/P2 系列在 `vir_slot[] {id:"254"/"255", tray_type, tray_sub_brands, tray_color}`，A1/P1 系列在 `vt_tray {tray_type, ...}`，两种都解析。AMS 与外挂料盘都有同材料时默认优先 AMS；预设带颜色且外挂颜色更接近时选外挂；也可以用 `ams_slot=254/255` 或 `ams_mapping={"1":254}` 明确指定。起打阶段云引擎的 `ams_slot` 只接受 0–15，**外挂料盘必须用 `ams_mapping`**（`bambu_preflight_print(job_id=...)` 会自动这样做，切片结果的 `next` 字段会给出示例）。`printers.<key>.external_spool` 设为 `off` 可让自动匹配只看 AMS（显式指定 254/255 仍有效）。

**返回给 Muse 的内容**：`structuredContent`（同 `jobs/<id>/job.json` 的 `report`，含 `sync / changes / review.errors / review.warnings / review.checks / wiki / ams_mapping / preview / card`）+ 一段 JSON 文本 + **PNG 预览图**（MCP `image` 内容块，直接在对话里展示）。`report.preview.source`：`studio`（切片器缩略图）/ `render`（本工具软件渲染，卡片上标「软件渲染预览」）/ `model_3mf`（输入 3mf 自带缩略图）。卡片摘要也在 `summary_markdown` 里。

**状态含义**：
- `status=ok`：已同步且耗材一致、审查无错误无警告。
- `status=warning`：切片可用，但有提醒（例如没同步到打印机、颜色与预设默认色不同、AMS 余量 ≤10%、外挂料盘未设置材料、悬垂面没开支撑、耗时 >12h…）——**逐条转告用户**。
- `status=error`：审查发现修不了的问题（超出可打印范围且重切仍越界、超高、空盘…）——不要起打。
- 同步被跳过（离线/引擎不可用）时 `sync.skipped=true`，并有一条 `未能同步打印机状态` 警告。

**热床板类型**：`config.json` 的 `printers.<key>.plate_type` 留空 = Studio 默认冷板，此时 PETG/ABS 会报 `Filaments are not compatible with the plate type`。填你实际用的板（如 `Textured PEI Plate`、`High Temp Plate`）后本工具会以 `curr_bed_type` 传给 Studio（README §9 已实测 PETG + Textured PEI Plate）。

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
      │   ├─ bambu_slice                              │
      │   │    ├─ 同步：云引擎 get_status（AMS / 外挂料盘 / 喷嘴）│
      │   │    ├─ bambu-studio CLI (xvfb-run) → 3mf   │
      │   │    ├─ 审查/预览图/卡片 jobs/<id>/card.html │
      │   │    └─ 实时查 wiki.bambulab.com            │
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
│   ├── __main__.py               ← 命令行：doctor / presets / slice / jobs / wiki / serve / token / engine
│   ├── config.py                 ← 配置与令牌
│   ├── studio.py                 ← 探测 Bambu Studio（PATH / AppImage / 解包 / Flatpak / Windows / xvfb）
│   ├── presets.py                ← BBL 预设继承链展开
│   ├── slicer.py                 ← 无头切片、产物校验、统计
│   ├── sync.py                   ← 切片前同步打印机状态：解析 AMS 槽位 / 外挂料盘(254/255) / 喷嘴、核对材料 / filament_id、按材料挑预设
│   ├── review.py                 ← 切片审查：预览图提取、越界/悬垂/警告检查
│   ├── preview.py                ← 无缩略图时的纯标准库软件渲染预览（STL/3MF/OBJ）
│   ├── card.py                   ← 自包含 HTML 检查卡片（重要信息常显 + 明细折叠）
│   ├── workflow.py               ← 一次切片的完整编排（同步→切片→审查→重切→卡片→wiki）
│   ├── wiki.py                   ← 拓竹官方 Wiki 搜索/读页/按动作自动查询 + 本地缓存
│   ├── jobs.py                   ← jobs/<id>/ 管理
│   ├── protocol.py               ← MCP stdio 客户端（与引擎通信）
│   ├── cloud.py                  ← 引擎适配层
│   ├── diagnose.py               ← 环境自检
│   ├── makerworld*.py            ← 模型搜索、打印配置、分区下载与 3MF 校验
│   └── mcpserver.py              ← Streamable HTTP MCP 服务 + 20 个工具
└── tests/                        ← 自带测试（python -m unittest discover -s tests）
```

---

## 4. 部署（云电脑，Linux，约 5 分钟）

前提：云电脑上已经装了 Linux 版 Bambu Studio，并且**用它的图形界面登录过你的拓竹账号**（引擎要复用登录态）；`python3` ≥ 3.10。

```bash
# 1) 传包、解压、进入目录
unzip bambu-muse-v0.7.0.zip && cd bambu-muse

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

**用户自建预设**：默认自动扫描 Studio 用户目录（Linux `~/.config/BambuStudio/user/<uid>`；Flatpak 在 `~/.var/app/com.bambulab.BambuStudio/config/BambuStudio/user/<uid>`）。自建预设放在别处时在 `config.json` 的 `studio.user_dir` 填那个含 `filament/` 的目录；`bambu-muse doctor` 的 `user_presets` 项会列出扫描到的目录，`bambu-muse presets --kind filament --query 大简` 能看到带 `[用户]` 标记的预设。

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

### 6.3 切片任务与起打

**优先使用本工具的任务 ID。** 先向用户展示预览、预计时间、耗材、自动修正和警告。检查 `report.status`、`report.review.errors` 以及 `report.nozzle_audit`。任务仍在审查、存在审查错误、产物丢失或摘要不匹配时，服务拒绝预检与起打。

```text
bambu_preflight_print(job_id="...")
# 仅在预检通过、拿到有效 ID 且用户明确同意起打后执行下一行
bambu_print(job_id="...", preview_id="...", confirm=true)
bambu_status(printer="x2d")
```

- 单盘切片默认用第 1 盘。`bambu_slice(plate=0, ...)` 切全部盘，审查每个有效盘并汇总用量。`report.review.stats.plate_ids` 列出可选盘，Studio 缩略图只展示其中一盘。预检时选定一个实际盘号，例如 `bambu_preflight_print(job_id="...", plate=2)`。
- 服务按配置名解析 `engine_id`。单色 AMS 默认传 `ams_slot`，多色或外挂传 `ams_mapping`。即使显式传入 `preview_id`，服务也会带入原文件、打印机、盘号、槽位。重复提供的参数必须一致。省略 ID 时只取本任务最近一次有效预检。
- 服务或引擎重启后要重新预检。无有效 ID、预检失败或任务已提交时请停止。起打结果为 `unknown`、请求超时或连接断开时，**先查打印机状态，切勿自动重发**。`submitted` 表示已提交，`started` 表示已开始，`not_sent` 或 `rejected` 需要先处理原因。

**使用纯引擎文件时**，先用 `bambu_engine_tools()` 确认引擎的参数。若使用 `slice_for_print` 生成文件，可用 `bambu_preflight_print(file="...", ...)` 预检。得到用户确认后，用 `bambu_print(file="...", preview_id="...", confirm=true, ...)` 提交同一文件并显式传相同选项。此路径没有本地任务记录，文件和预检校验由引擎负责。

### 6.4 已知限制（照实写在前头）

- **中国区账号**：引擎文档没有明确写 `api.bambulab.cn` / 中国区支持（社区验证集中在北美/欧洲区）。你如果是国区账号，先跑 `bambu_engine_call("get_status")` 看能否连上；不行就是引擎侧不支持，这个工具改不了，只能等引擎更新或换路线。
- **机型验证情况**（截至 2026-12，来自引擎 README）：Linux + X1 云模式全流程验证；Linux + X2D（Ubuntu 24.04 + Studio AppImage 02.09.02.65）验证了状态、切片、历史、相机，**起打未在该报告中明确**；H2C + 4 AMS 社区验证了三色 `print_file` 成功。**A1 和 X2D 的云起打属于"按同一机制可用、但需你实测确认"**。
- **暂停 / 继续 / 停止**：云模式下引擎需要额外做 `setup:signing`（从 Studio 提取签名材料），文档写明只在 Linux Flatpak + Studio 2.08.02 验证过，2.09.02 有已知问题（引擎 issue #41）。失败时直接把报错给用户，让他用 Handy / Studio 操作。
- **版本敏感**：引擎依赖 Studio 网络插件的内部行为，Studio 升级后可能失效；升级前先确认引擎 README 的兼容表。
- **合规**：引擎通过加载你本机已登录的 Studio 网络插件工作（不修改 Studio、不开开发者模式），属于社区逆向集成，请自行评估使用风险，仅用于你自己的设备和账号。

---

## 7. 给 Muse 的工具清单（`POST /mcp`，20 个）

| 工具 | 作用 | 关键参数 |
|---|---|---|
| `bambu_doctor` | 环境自检（含可选 wiki 连通性检查，显示为 `[WARN]`/`optional`） | — |
| `bambu_printers` | 列出打印机与默认预设 | — |
| `bambu_list_presets` | 查 Studio 预设名（含用户自建预设；返回 `presets`、`user_presets`、`user_count`、`user_dirs`） | `printer`, `kind`(machine/process/filament), `query` |
| `bambu_upload_model` | 上传模型到云电脑 | `filename`, `content_base64` |
| `bambu_makerworld_search` | 搜索模型，返回作者、许可和模型链接 | `query`、`region`、`limit`、`offset` |
| `bambu_makerworld_info` | 查看模型和打印配置 | `model`、`region` |
| `bambu_makerworld_download` | 下载选定配置的 3MF，返回本地 `model_path` | `model`、`region`、`instance_id` |
| `bambu_slice` | **完整切片流程**：同步打印机核对耗材（AMS + 外挂料盘）/喷嘴 → 切片 → 审查/自动修正 → 预览图 → Wiki → 检查卡片。返回结构化报告 + PNG 预览图 | `model_path` 或 `model_base64`+`filename`；`printer`、`process`、`filaments[]`、`plate`、`arrange`、`orient`、`overrides`、`ams_slot`(0–15 或 254/255)、`ams_mapping`、`auto_fix`(默认 true)、`sync`(默认 true)、`wiki`(默认 true) |
| `bambu_jobs` / `bambu_job` | 任务列表 / 详情（含 card 状态、changes、warnings、卡片/预览图路径） | `limit` / `job_id` |
| `bambu_status` | 实时打印状态（引擎 `get_status`，format=json），额外返回 `spools`：`ams` / `external`(254/255) / `loaded`（每项带 `brand` / `brand_preset` / `brand_note`）、`nozzle_units`（含 `side_label`）/ `nozzle_summary`（左主/右辅），引擎 markdown 的喷嘴段会被校正；附 `wiki` | `printer`（配置名或 `engine_id`）、`detailed` |
| `bambu_preflight_print` | 核对本地任务并返回一次性 `preview_id`，自动传递槽位和目标打印机 | `job_id` 或原生 `file`。全盘任务还需 `plate` |
| `bambu_print` | 使用预检时的文件、打印机、盘号与槽位，冲突时拒绝提交 | `confirm=true`，推荐同时提供 `job_id` 和 `preview_id`。原生文件用 `file` 和 `preview_id` |
| `bambu_pause` / `bambu_resume` / `bambu_stop` | 暂停/继续/停止，附 `wiki` | `confirm=true`、`printer`、`arguments` |
| `bambu_engine_tools` | 列出引擎全部工具及参数 | — |
| `bambu_engine_call` | 透传调用任意引擎工具（高级/兜底）；起打/预检/状态/控制类会自动附 `wiki` | `tool`、`arguments`、控制类需 `confirm=true` |
| `bambu_wiki_search` | 实时搜索拓竹官方 Wiki | `query`、`lang`(zh/en)、`limit` |
| `bambu_wiki_read` | 读一篇 Wiki 文章正文（纯文本，带本地缓存） | `path_or_url`、`lang`、`max_chars` |

确认闸：`bambu_print` / `bambu_pause` / `bambu_resume` / `bambu_stop`，以及 `bambu_engine_call` 调用 `print_file`、`pause_print`、`resume_print`、`stop_print`、`delete_file`、`start_print(s)`、`gcode_line`、`set_bed_temp` 时，**必须**显式 `confirm=true`，否则直接返回中文拒绝原因，不触达引擎。

---

## 8. 命令行用法（在云电脑上直接调试，不走 MCP）

```bash
bambu-muse doctor                                         # 环境自检（--json 机器可读）
bambu-muse presets --printer x2d --kind process --query 0.16
bambu-muse slice model.stl --printer x2d                  # 同步→切片→审查→预览图→Wiki→卡片
bambu-muse slice model.stl --printer a1 --process "0.24mm Draft @BBL A1" \
    --override sparse_infill_density=15% --override enable_support=true --orient
bambu-muse slice model.stl --no-sync --no-wiki --no-auto-fix   # 调试时跳过对应环节
bambu-muse slice model.stl --ams-slot 2                   # 指定耗材 1 用 A3 槽
bambu-muse slice model.stl --ams-slot 254                 # 指定耗材 1 用外挂料盘（254=单喷嘴外挂/双喷嘴左，255=右）
bambu-muse wiki search "X2D 首次打印"                      # 搜拓竹 Wiki（--lang en/--json）
bambu-muse wiki read zh/filament/petg                     # 读一篇文章（--max-chars）
bambu-muse jobs
bambu-muse token                                          # 查看令牌；--new 重置
bambu-muse engine tools                                   # 引擎工具列表
bambu-muse engine call get_status '{"printer":"x2d"}'
bambu-muse serve                                          # 启动 MCP HTTP 服务
```

配置在 `~/.config/bambu-muse/config.json`（首次运行自动生成，权限 600，含随机令牌）。字段见 `config.example.json`；`BAMBU_MUSE_HOME` 可整体替换配置/数据目录（测试用），`BAMBU_MUSE_TOKEN` 可覆盖令牌。

---

## 9. 实测记录

### v0.7.0 的 MakerWorld 验证

- Windows、Python 3.12.14，全部 188 项自动化测试通过，其中 38 项覆盖 MakerWorld。
- 国内站和国际站均实测过搜索、读取模型详情和多配置待选。国内站中文搜索使用「手机支架」。两个站点的匿名下载请求均返回 HTTP 403，要求登录。
- 授权下载的成功路径使用模拟 HTTP 响应和模拟云引擎验证。另用本机 Bambu Studio 自带的 5 个校准工程验证 3MF 检查与保存，保存结果和原文件逐字节一致。未登录实际账号下载或连接打印机。
- 模拟下载返回 Studio 自带的 `flowrate-test-pass1.3mf` 后，将 `slice_args` 传给本机 Bambu Studio 02.07.01.62 离线切片。A1、X2D 预设都通过了审查并生成预览图和 HTML 卡片。两次均识别出 9 个模型。Studio 预估 A1 耗时 30 分 7 秒、用料 13.38 g，X2D 耗时 26 分 24 秒、用料 13.29 g。
- 如果 Studio 没在 `result.json` 中提供模型列表，程序会核对该盘的三角面数、`plate_N.json` 中的模型边界、G-code 头部的最高 Z。缺少可靠数据时会提示无法核对盘面，明确的空盘或越界仍会阻止通过审查。

### v0.6.5 本地验证

- Windows、Python 3.12.14，运行 `python -m unittest discover -s tests`，140 项测试全部通过。覆盖模拟 Studio 导出、3MF 逐盘核对、STL 审查、预检、打印回执和引擎进程清理。对同一任务和预检并发提交 12 次，只有 1 次到达模拟引擎。并发保护范围为单个服务进程。
- 用 `tracemalloc` 分别测量特定函数的 Python 峰值内存。合成的 48 MiB G-code 首次修补 3MF 盘级映射从 125.5 MiB 降至 3.5 MiB。10 万个三角面的二进制 STL 悬垂审查从 50.5 MiB 降至约 112 KiB。软件预览、Studio 进程及整个服务的内存未计入。
- 本版未连接真实 Bambu Studio、云引擎或打印机。X2D 的 `05FE_803C`、实际喷嘴编码和 A1 外挂料盘预检仍需现场确认。

### 历史版本验证记录

以下是此前开发机和现场的记录，保留供排障参考。早期 Windows 环境使用 Bambu Studio 02.07.01.62 官方安装版和真实 BBL 预设。

- 预设继承链展开：`Bambu Lab X2D 0.4 nozzle` / `0.20mm Standard @BBL X2D` / `Bambu PLA Basic @BBL X2D 0.4 nozzle` 与 A1 对应预设展开为完整配置（含 `include` 模板 gcode）。
- 真实切片：`samples/cube_20mm.stl` →
  - X2D + 0.20mm Standard：831 s / 3.66 g；0.24mm Standard + 覆盖 `sparse_infill_density=15%` + 支撑：761 s / 3.72 g
  - A1 + 0.20mm Standard：1160 s / 3.72 g；`--orient 1` 与 override 组合：1149 s / 3.37 g
  - 产物校验：3mf 内含 `Metadata/plate_1.gcode`、`Metadata/project_settings.config`、`Metadata/slice_info.config`；中文文件名输入 OK。
- 踩到并修掉的坑：① `--datadir` 指向空目录会让 Studio 直接以 `-2` 退出（已不用 `--datadir`）；② 这版 Studio 裸 `--orient` 直接崩，必须写 `--orient 1`；③ `--load-filaments` 数量超过实际耗材会崩，按数量传。
- MCP HTTP 服务：401/202/405/初始化/工具清单/`tools/call` 切片/确认闸/引擎不可用报错/带图片内容透传（用假引擎）。

**v0.2.0 新增部分已在本机实测**（同一台 Windows + Studio 02.07.01.62；云引擎用 `tests/fake_engine.py` 提供引擎 `get_status` 的 JSON 结构）：

- **同步 + 核对**：假引擎状态 `A1=PLA Basic 绿 87%`、喷嘴 0.4+0.4 → 切片前核对通过，`ams_mapping={"1":0}`，卡片与返回都带上「A1 PLA 87%」。
- **自动换预设（真实切片）**：假引擎只给 `B3=PETG HF 黑色 55%`、请求默认 PLA → 自动把耗材预设从 `Bambu PLA Basic @BBL X2D 0.4 nozzle` 换成 `Bambu PETG HF @BBL X2D 0.4 nozzle`（changes 里写明原因）→ 真实切片成功 1394 s / 3.6 g，`ams_mapping={"1":6}`，Wiki 参考换成《PETG 使用指南》。
- **踩到并处理的热床板坑**：X2D 默认冷板下切 PETG，Studio 报 `Filaments are not compatible with the plate type`；实测在 overrides 里传 `curr_bed_type=Textured PEI Plate` 可正常切片（plate_1.json 的 bed_type 变为 textured_plate）。因此新增 `printers.<key>.plate_type` 配置，并在报错信息里追加这条修法。
- **审查 / 预览图 / 卡片**：真实切片取到 `Metadata/plate_1.png`（512×512）存为 `preview.png`；审查 7 项检查（G-code、盘面内容、可打印范围、切片器警告、悬垂面、耗时、耗材用量）全部通过；卡片用无头 Chrome 截图人眼检查了「检查通过」和「自动修正 1 项」两个版本。
- **Wiki**：真实访问 wiki.bambulab.com：GraphQL 搜索、读 `zh/x2d/manual/first-print`、`zh/filament/pla`、`zh/filament/petg` 均正常；切片自动查 2 篇（机型首次打印 + 耗材指南）；`bambu_status` / `bambu_print` / `bambu_preflight_print` 返回里都带上了 `wiki` 字段；断网/异常时只记 `ok=false`，不拦主流程。
- **MCP 实测**：17 个工具；`bambu_slice` 返回 `[text, image/png]` 两个内容块（预览图可解码为有效 PNG）；`bambu_preflight_print(job_id=...)` 自动把 `ams_slot: 0` 传给引擎；`bambu_doctor` 的 wiki 检查为 optional（不通过只标 WARN，不影响 `ok`）。
- 自动测试：`python -m unittest discover -s tests`，**33 项通过**（新增同步 8、审查 4、卡片 1、Wiki 5、工作流 3：不一致阻止切片 / 自动换预设 / 越界重切）。

**v0.3.0 外挂料盘部分**：

- 字段依据（读引擎 `abdel-darwish-27/bambu-cloud-mcp` 源码 + 拓竹 Fleet Hub 文档）：外挂料盘在状态里是 `vir_slot[]`（X/H/P2 系列，`id` 为 `"254"`/`"255"`）或 `vt_tray`（A1/P1 系列，无 id）；引擎的 `ams_mapping` 接受 `0–15` 或 `254`/`255`（`src/ams-mapping.ts`），`ams_slot` 只接受 `0–15`；引擎 `print_file` 把外挂转换成 `ams_mapping: -1` + `ams_mapping2: {ams_id: 254/255, slot_id: 0}` 下发。引擎 preflight 只在显式选中 254/255 时才检查外挂料盘（不会自动建议外挂）。
- 本机实测（假引擎 + 真实 Studio 02.07.01.62）：假引擎状态里 AMS 为空、`vir_slot` 只有 `254=PETG HF 黑`，请求默认 PLA → 自动换成 `Bambu PETG HF @BBL X2D 0.4 nozzle`、真实切片成功，`ams_mapping={"1":254}`，卡片显示「外挂料盘（左）· PETG HF」「外挂」标签与自动修正说明；`bambu_status` 的 `spools.external` / `loaded` 能看到 254；`bambu_preflight_print(job_id=...)` 对外挂 job 自动改传 `ams_mapping={"1":254}`，普通 AMS 单槽仍传 `ams_slot=0`。
- 自动测试：**42 项通过**（新增 9 项：vir_slot/vt_tray 解析、自动选外挂、AMS 优先+颜色选外挂、显式外挂空/错/正确、`external_spool=off`、非法槽位拒绝、自动换预设到外挂、MCP 状态与 preflight 映射）。

**v0.3.1 预览兜底 + 卡片折叠**：

- 云电脑实测卡片里出现「没有取到预览图」：Linux 无头 Bambu Studio 缺 OpenGL/EGL 时不会写 `Metadata/plate_N.png`（上游已知问题）。现在 `preview.py` 用纯标准库把输入模型（STL/3MF/OBJ）渲染成 512×512 等轴测预览（约 6 万三角面 1 秒），`report.preview.source=render`，不再报 `no_preview`；卡片折叠后总高度从约 2200px 降到约 940px（390px 宽手机屏一屏多）。
- 自动测试：**45 项通过**（新增软件渲染 PNG、3mf 缩略图优先/3mf 几何渲染、工作流无缩略图自动兜底、折叠卡片断言）。

**v0.4.0 同步打印机耗材参数（温度范围）+ 优先用户预置预设**：

- 现场案例：打印机外挂料盘在屏幕上“编辑耗材”设为 PETG HF、最低 220℃ / 最高 270℃；切片卡片里用的是通用/第三方预设，参数未必和打印机一致。
- `sync.parse_status` 现在读每个槽位（AMS + 外挂 `vir_slot`/`vt_tray`）的 `nozzle_temp_min`/`nozzle_temp_max` → `temp_min`/`temp_max`；`bambu_status.spools`、`report.sync`、卡片同步区、`filament_checks` 都带出主机参数。
- `sync.find_preset_for_material`：机型后缀同时支持 `@BBL <model>` 与 `@Bambu Lab <model>`（原来自建预设的 `@Bambu Lab X2D 0.4 nozzle` 会被漏掉）；带子类型提示（如 `PETG HF`）并与打印机槽位温度范围一致时强加分（+6），优先用户自建预设，其次官方 / Generic。
- `sync.compare`：预设温度范围与打印机不同（端点差 >5℃）→ `temp_range_diff` 警告（v0.5.0 曾改为 `temp_range_mismatch` 拦截；**v0.5.1 起整项温度核对已去掉**）；`filament_checks[]` 新增温度字段（现仅展示）。
- 卡片：首屏同步速览 chip 带 `PETG HF · 220–270℃`；耗材表显示子类型与「打印机参数：220–270℃」。（“温度不同”标签已在 v0.5.1 去掉）
- 本机实测（假引擎：AMS 空、外挂 254 = PETG HF 220–270；真实 Studio 02.07.01.62）：自动选 `Generic PETG HF @BBL X2D 0.4 nozzle`（真实 Studio 里它的温度范围正好 220–270，与打印机一致；若云电脑上有用户的 `Aliz PETG HF @Bambu Lab X2D 0.4 nozzle` 且 220–270，会优先选它）→ 真实切片 47 分 47 秒 / 3.6 g，`ams_mapping` 为 1→254，当时 `temp_match=true`（该字段 v0.5.1 已移除），卡片首屏显示 `耗材 1 → 外挂料盘（左）· PETG HF · 220–270℃ · 外挂`。
- 自动测试：**48 项通过**（新增自定义预设温度匹配选预设、温度不一致警告、工作流优先自建预设并写卡片）。
- 未验证（v0.4.0 当时）：真实打印机是否在 `vir_slot`/`vt_tray` 上报 `nozzle_temp_min/max`（不上报时只是没有温度核对，其它逻辑不变）；云电脑上自建预设的温度字段若与打印机设置不同，当时只会得到“温度不同”警告，不会自动改预设温度（v0.5.0 起改为拦截）。
- 未在本机验证：真实引擎 preflight 对 `vt_tray`-only 机型（A1）是否放行外挂映射（引擎源码只读 `vir_slot`；本工具遇到该报错会追加原因提示）；真打印机的外挂云起打；双喷嘴 254/255 分别对应左/右喷嘴在实际机器上的行为；外挂料盘余量（通常 `-1`/未知，不做余量提醒）。

**v0.5.1 去掉温度核对（实测大简被误拦）**：

- 实测反馈：v0.5.0 装上后 Aliz 预设被温度拦下，但打印机外挂实际装的是大简（打印机“编辑耗材”选大简 PETG HF，最低 220℃/最高 270℃），大简预设是 230–270℃，同样被拦，导致两个预设都切不了。
- 结论：打印机槽位里的 `nozzle_temp_min/max` 只是用户/厂商给的粗粒度包络，和 Studio 预设的温度范围对不上是常态（同一卷料两边填的数不同），不同品牌预设温度也常常一样，**温度不能当品牌指纹**。
- 改动：`sync.compare` 不再做任何温度核对（无 `temp_range_mismatch`、无 `temp_range_diff` 警告），只保留材料、`filament_id`、颜色（提示）、余量（提示）、喷嘴直径核对；`filament_checks[]` 保留 `printer_temp/preset_temp` 仅作展示，去掉 `temp_match`。卡片去掉“温度超出/温度不同”标签。`sync.find_preset_for_material` 去掉温度加权与降权，只按材料/子类型/`filament_id` 选预设。
- 自动测试：**54 项通过**（温度不再拦截、大简 220–270/230–270 与 Aliz 组合均通过、选预设不再受温度影响；保留 filament_id 相关用例）。

**v0.5.0 品牌/型号 + 温度范围严格核对（防选错品牌；温度部分已被 v0.5.1 去掉）**：

- 背景：外挂料盘只上报了 `PETG / 白色 / 温度 220–270℃`、没上报品牌（`tray_info_idx` 为空），同步原先只核对材料/颜色，导致预设与实际装的不是同一品牌（例如装的是大简、切片选的是 Aliz）也能通过；温度范围不同也只是警告，不拦切片。
- `sync.parse_status`：AMS / `vir_slot` / `vt_tray` 都解析 `tray_info_idx`（兼容 `filament_id`）→ 快照 `filament_id`；`bambu_status.spools.*.filament_id`、`report.sync.trays/external[].filament_id` 都会带出。
- `sync.compare`：① 预设 `filament_id` 与槽位 `filament_id` 都是标准 `GF…` 编号且不相等 → `filament_id_mismatch`（拦截）；任一方没上报或自定义预设是本机 `P…` 编号 → 该项记 `filament_id_match=null`（不可比，不误拦）；② 打印机槽位温度范围与预设温度范围端点差 >5℃ → `temp_range_mismatch`（拦截；**v0.5.1 已去掉**）。多槽位同材料时按「型号一致 > 颜色接近 > 子类型名 > AMS 优先」排序选槽（v0.5.1 起不再看温度）。
- `sync.find_preset_for_material`：`filament_id` 与槽位一致 +10 分，已知不一致 -4 分（温度加权 v0.5.1 已去掉）。
- 卡片耗材表在（理论上可能出现的）型号不一致时显示“型号不同”标签；`filament_checks[]` 新增 `expected_filament_id / actual_filament_id / filament_id_match`。
- 自动测试：**54 项通过**（新增 filament_id 解析、型号一致/不一致/不可比/自定义编号、预设继承保留 filament_id、温度不一致拦截、自动换预设优先型号一致、工作流拦截温度/型号不符、MCP 状态带出 filament_id）。
- 未验证：真实打印机 AMS / 外挂的 `tray_info_idx` 是否会按预期上报真实型号（外挂可能为空）；若为空则型号项跳过（v0.5.1 起温度也不再兜底）。`filament_id` 只在机内是标准 `GF…` 编号时才比较，避免把自建预设的本机编号误判成品牌不符。

**v0.6.0 双喷嘴流量/挤出机对齐（防 05FE_803C 暂停）+ 常驻引擎会话（preview_id 不再丢）**：

- 现场案例：X2D 双喷嘴左高流量、右标准（或耗材接在另一侧喷嘴）时，机型预设默认全标准/耗材分给左喷嘴，起打后打印机暂停并报 `05FE_803C`「左/右喷嘴设置与切片文件不一致」；以及 `bambu_preflight_print` 之后单独调 `bambu_print` 报 `preview_id` 找不到/过期（每次调用都新起引擎进程，`preview_id` 只在那个进程内存里）。
- `sync.py`：新增 `normalize_flow` / `flow_label`（`High Flow`/`Standard`/固件编码 `HS01`/`HH01`/`HU01` 等）、`_nozzle_units_from`、`ams_unit_extruder_map` / `slot_extruder`、`plan_machine_alignment`；`parse_status` 新增 `nozzle_units[] {extruder, side, diameter, flow, type, raw_id}`；`compare` 新增 `nozzle.flow` 与 `nozzle_flow_mismatch`（标题注明会触发 `05FE_803C`）、`extruder_mismatch`（双喷嘴 + 有 `ams_mapping` 时逐个耗材核对），`filament_checks[]` 增加 `extruder` / `nozzle_side`；双喷嘴直径按左/右顺序比较（不再被排序掩盖）。
- `slicer.py`：`slice_model(..., machine_overrides=...)` 把覆盖写进本次切片的机型配置（不写回预设文件），`job.settings.machine_overrides` 留档。
- `workflow.py`：同步核对的 auto_fix 循环里，遇到 `nozzle_flow_mismatch` / `extruder_mismatch` 自动调用 `plan_machine_alignment` 更新覆盖并重新核对，`changes` 记 `nozzle_align`、`report.machine_overrides` 与 `report.sync.machine_overrides` 记录；`auto_fix=false` 时按新拦截文案说明怎么改 `nozzle_volume_type` / `filament_map`。
- `card.py`：新增 `_nozzle_summary`（如「左 0.4mm 高流量 · 右 0.4mm 标准」），卡片与 `summary_markdown` 都带喷嘴速览。
- `cloud.py` / `protocol.py`：引擎改为常驻会话（线程锁 + 存活检查 + 配置变化自动重启，`close_engine()` 清理），`preflight_print` 与 `print_file` 落在同一引擎进程；`mcpserver.py`：`_extract_preview_id` 从引擎返回取 `preview_id`，`bambu_preflight_print` 把它记进 `job.json` 的 `print.preflight`，`bambu_print(job_id=...)` 自动复用 `preview_id` / `ams_slot` / `ams_mapping`；preview 失效时追加重新 preflight 的提示；`bambu_status` 顶层与 `spools` 都返回 `nozzle_units`。
- 自动测试：**62 项通过**（新增流量编码解析、`nozzle_units`、槽位→挤出机映射、`nozzle_flow_mismatch`/`extruder_mismatch` 与对齐后通过、`_nozzle_summary`、workflow 自动对齐写 `machine_overrides` / `nozzle_align` / 关闭 auto_fix 拦截、常驻引擎复用同 pid、preview_id 复用与失效提示等；测试用假引擎改为校验 preview_id 必须由同进程 preflight 生成）。
- 未真机验证：真实打印机 `device.nozzle.info[].type` 是否使用 `HS01`/`HH01` 这类编码（不认时只是不做流量核对，不会误拦）；真实云引擎 preflight 返回里 `preview_id` 的具体字段名/格式（已兼容 structuredContent 与文本 JSON 两种提取方式）。

**v0.6.4 修正 X2D/H2D 喷嘴左右顺序 + 最终 3MF 审计（修 `05FE-803C`）**：

- 现场复现：v0.6.3 已成功提交，但打印机暂停报 `[05FE-803C] 左喷嘴设置与切片文件不一致`。卡片显示「左主标准 · 右辅高流量」，但切片文件里的左右配置仍可能反了。
- 根因：旧代码把 MQTT `device.nozzle.info[].id` 升序直接当成 Studio 左右顺序。X2D/H2D 的 physical id 是 **0=右、1=左**，Studio 的 `nozzle_volume_type` 数组却是 **index 0=左、index 1=右**，两者相反。
- `sync.py`：双喷嘴先按 physical id 重排为左/右，再生成 `nozzle_volume_type`；`nozzle_units` 保留 `physical_id` / `raw_id` 便于核对。`filament_map` 覆盖改为字符串数组（`["2"]`），并加 `filament_map_mode="Manual"`。
- `slicer.py`：切片后读取最终 3MF 的 `project_settings.config` 审计喷嘴流量与耗材映射；不一致就失败，不进入预检/起打。另修补 `model_settings.config` 的盘级 `filament_map_mode=Manual` 与 `filament_maps`，防止盘级 `Auto For Flush` 覆盖项目设置。
- 本机真实 Studio 02.07.01.62 复现并验证：整数 `filament_map:[2]` 会被判预设非法，`["2"]` 可正常导出；项目级 `Manual` 仍可能导出盘级 `Auto For Flush`，因此需要盘级同步。
- v0.6.4 真实 Studio 端到端（只切片、不打印）：20mm 方块 + `nozzle_volume_type/default_nozzle_volume_type=["High Flow","Standard"]` + `filament_map=["2"]` + `Manual` → 831 s / 3.66 g；最终 3MF 审计 `ok=true`，项目级映射为 `["2"]`，盘级为 `filament_map_mode=Manual` / `filament_maps=2`。
- 回归测试：**78 项通过**（新增 3 项 3MF 产物审计/盘级修补测试，并更新全部左右映射与字符串数组期望）。本次**没有调用真实起打**；仍需在云电脑更新后重切、preflight，再由用户确认是否真机复验。

**v0.6.3 起打自动补 G-code 文件参数（修 `print_file` 的 `file=undefined`）**：

- 现场复现：切片与 preflight 成功，但 `bambu_print(job_id, preview_id, ams_mapping, confirm=true)` 被引擎拒绝：`expected string, received undefined at file`。
- 根因：`t_print` 只在“未传 `preview_id`、只传 `job_id`”时读取任务记录；显式传 `preview_id` 时没有把 job 的 `.gcode.3mf` 路径补进引擎参数。
- `mcpserver.py`：新增 `_job_gcode_file()` 统一解析产物路径；`t_print` 只要收到 `job_id` 就校验任务已切片并 `setdefault("file", ...)`，无论 `preview_id` 是显式还是复用。`t_preflight` 也复用同一路径解析。
- `workflow.py` / `SKILL.md`：后续步骤改为明确提示 `bambu_print(job_id=..., preview_id=..., confirm=true)`，避免只传 `preview_id`。
- 回归测试：假引擎 `print_file` 现在强制要求 `file` 与 `preview_id`；覆盖显式 `preview_id + job_id` 和只传 `job_id` 两条路径，均断言 `.gcode.3mf` 路径正确。完整 **75 项通过**；真实云引擎起打仍需更新后实测。

**v0.6.2 显式槽位材料不符自动换预设（修现场 `--ams-slot 254` 被拦）**：

- 现场复现：默认 PLA + `--ams-slot 254` + 外挂大简 PETG HF，被 `material_mismatch` 直接拦截；原因是 auto_fix 只处理 `filament_missing` / `filament_id_mismatch`，漏了显式槽位材料不符。
- `workflow.py`：auto_fix 纳入 `material_mismatch`，只按该指定槽位的实际材料/子类型/`filament_id` 选预设，保持 slot 254（或指定 AMS 槽位）不变，不改用其他槽位；`changes` 增加 `slot` / `trigger` 并写明原因。
- `sync.py`：用户自建预设评分 +10 分优先。真实外挂若上报 `P050E559` 这类产品编号、而本机大简预设是 `GFDJ01`，无法精确对上时仍按材料/子类型选用户预设继续切，但给 `filament_id_unverified` 警告，不伪装成严格同型号。
- 自动测试：**75 项通过**，新增显式外挂 254、显式 AMS 6、真实 `P050E559` 回退警告、`auto_fix=false` 仍拦截 4 项。现场命令原样重跑仍需在云电脑确认。

**v0.6.1 用户预设 / 品牌名 / 外挂余量 / 喷嘴左右统一**：

- 现场反馈：① 引擎状态与卡片左右喷嘴对不上；② 默认 PLA 碰上外挂 PETG 直接拦切片，不自动换 PETG 预设，要手动指定大简 PETG HF 才行——预设库只读了系统 BBL 目录，用户自建预设（大简）不在候选里，且 auto_fix 只处理 `filament_missing`；③ 外挂余量误报 0%——外挂不报余量（上报 0）被当 0%；④ 品牌只给 ID（`GFDJ01`）不写名字，255 查不到品牌也不说明。**注意：v0.6.1 当时对 physical id 左右的解释不完整，误把 id 0 当左；v0.6.4 已按 1=左、0=右修正。**
- `presets.py`：`PresetLibrary(profiles_dir, user_dirs=…)` 索引用户目录、`origin()` 区分 system/user；新增 `find_user_preset_dirs()`（Linux/Flatpak/Windows/macOS 常见位置 + `studio.user_dir`）。
- `sync.py`：`nozzle_units[].side_label` + `nozzle_summary()` + `correct_engine_nozzle_text()`；外挂 `remain ≤ 0` 当 `None`；`_brand_from_name` / `resolve_filament_brand` / `attach_brands`；`compare` 的 `filament_id_mismatch` 文案带品牌名，`filament_checks` 增加 `actual_brand*`；`find_preset_for_material` 允许用户预设名不带机型/喷嘴后缀（降权）。
- `workflow.py`：同步后 `attach_brands`；auto_fix 同时处理 `filament_missing` 与 `filament_id_mismatch`（按槽位 `filament_id` 选同型号预设）；本机没有该型号预设时把 `filament_id_mismatch` 降级为 `filament_id_unverified` 警告。
- `card.py` / `mcpserver.py` / `__main__.py` / `diagnose.py`：卡片 chip 与匹配表显示品牌（大简 PETG HF）与「品牌未识别：…」；喷嘴显示「左主 / 右辅」；`bambu_status` 增加 `nozzle_summary`、品牌字段并校正引擎 markdown 的喷嘴段（`bambu_engine_call(get_status)` 同样处理）；`bambu_list_presets` 增加 `user_presets`；doctor 增加 `user_presets` 项。
- 本机实测：**71 项单测通过**（新增 9 项：用户预设索引/继承/列表、`find_user_preset_dirs`、外挂 remain=0、喷嘴 side_label 与引擎文本校正、品牌反查与 attach、默认 PLA→大简 PETG HF 自动切换、`filament_id_mismatch` 自动换 Generic PETG、无对应预设降级警告）。
- 真实 Studio 02.07.01.62 + 假引擎端到端（外挂 254 = 大简 PETG HF，用户自建预设继承系统 Bambu PETG HF，`tray_info_idx=GFDJ01`，remain=0，温度 220–270；X2D 喷嘴 id0 HS01 / id1 HH01）：自动把 `Bambu PLA Basic @BBL X2D 0.4 nozzle` 换成 `大简 PETG HF @Bambu Lab X2D 0.4 nozzle`，真实切片 23 分 14 秒 / 3.6 g，`ams_mapping={"1":254}`，`status=ok`，无余量警告；本机真实用户目录也验证了 17 个自建预设能被列出（`[用户]` 标记）。**当时按 id 升序生成了 `["Standard","High Flow"]`，现在看这是左右反的；v0.6.4 已修正为按 physical id 重排，同一状态应生成 `["High Flow","Standard"]`（左高流量、右标准）。**
- 未真机验证：真实打印机 `tray_info_idx` 是否就是 Studio 预设的 `filament_id`（如大简的 `GFDJ01`）；若不是则查不到品牌 → 走 `filament_id_unverified` 警告继续切。云电脑 Studio 用户目录若不在默认位置（AppImage/Flatpak 变体），需在 `studio.user_dir` 指定。

**未在本机验证（需要你在云电脑上确认）**：

- Linux 下 `xvfb-run` 套壳切片、AppImage / Flatpak 路径探测（代码路径已写，没机会在 Linux 实跑）。
- 真实 `bambu-cloud-mcp` 引擎的安装构建与云起打（本机没装 Node 版引擎、也没有真打印机可连）。第一次请按 §4 顺序，先 `bambu_doctor`，再 `bash scripts/smoke.sh`，最后在 Muse 里走 `bambu_engine_tools` → `get_status` 验证引擎。
- 引擎对国区账号、X2D/A1 云起打、暂停继续停止的支持程度（§6.4）。
- 真实 `bambu-cloud-mcp` 的 `get_status(format=json)` 返回是否与本工具按引擎源码/类型定义写的解析（`ams.ams[].tray[]`、`device.nozzle.info[].diameter`、`gcode_state`）完全一致；解析是容错的，对不上时会退化为「未能同步打印机状态」警告而不是报错，届时把 `bambu_status` 原文发回来即可对齐字段。
- Linux 上 wiki 抓取（OpenSSL 证书）、`plate_type` 对 A1 的效果（本机只实测了 X2D）。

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
| 切片报 `Filaments are not compatible with the plate type` | 耗材与热床板类型不兼容（默认冷板切 PETG/ABS 等）。在 `config.json` 的 `printers.<key>.plate_type` 填你实际用的板（`Textured PEI Plate` / `High Temp Plate` / `Cool Plate SuperTack`）或 `overrides` 传 `curr_bed_type` |
| 卡片预览图显示「软件渲染预览」 | 正常兜底：Linux 无头 Studio 没写 `plate_N.png` 时本工具自己渲染；能看外形，但不是切片器盘面截图。若连兜底都失败才出现「没有取到预览图」 |
| 卡片/警告里出现「未能同步打印机状态」 | 打印机离线、引擎没装，或 `get_status` 没取到状态——切片本身已完成，起打前自己核对 AMS。修法看 `bambu_doctor` 的 engine 项与 `report.sync.reason` |
| 切片被拒：`打印机同步核对未通过` | 逐条看 `mismatches`：`filament_missing`（打印机上找不到对应材料）、`filament_id_mismatch`（预设型号与槽位设置不一致）、`nozzle_flow_mismatch`（双喷嘴流量类型与打印机实际不一致）、`extruder_mismatch`（耗材接的喷嘴与 `filament_map` 分配不一致）。按提示换 `filaments` 预设、用 `ams_slot/ams_mapping` 指定槽位（外挂 254/255），或开 `auto_fix` 让工具自动对齐喷嘴/挤出机；确实要跳过核对得用户同意后传 `sync=false` |
| 打印机暂停报 `05FE_803C` | 更新至 v0.6.5，重新切片。对照实机核对 `nozzle_units` 的左右与流量，再看 `report.nozzle_audit.ok` 及每盘的 `filament_maps`。右外挂 255 对应 `["2"]`。原分配已匹配时可能没有 `nozzle_align` 变更 |
| 找不到 `file` 或文件摘要不符 | 使用同一任务的 `job_id`。产物被移动或修改后应重新切片、重新预检 |
| 旧预检记录不完整、ID 过期或找不到 | 升级、服务或引擎重启后重新预检。若已尝试起打，先查打印机状态确认没有收到任务 |
| 起打超时、断连或 `print_outcome=unknown` | 任务可能已经到达打印机。用 `bambu_status` 或 Handy 核实，切勿直接重发 |
| 找不到盘号或缺少盘面信息 | 对照 `report.review.stats.plate_ids` 和 `result.json`。缺少对应 G-code 或盘面记录时重新切片 |
| 温度范围和打印机上设的不一样 | v0.5.1 起温度不再参与核对、也不拦切片：打印机“编辑耗材”里的 220–270℃ 与预设的 230–270℃ 不一致不影响切；卡片/同步结果里仍能看到两边数值，只是不再比对了 |
| 切片被拒：`预设型号与打印机槽位设置不一致`（`filament_id_mismatch`） | 槽位上报的 `tray_info_idx`（如 `GFG99`=Generic PETG）与预设的 `filament_id`（如 `GFG02`=Bambu PETG HF）不同。换用同型号的预设，或在打印机上把槽位耗材改成与预设一致的品牌型号（外挂料盘要在屏幕/Handy 里手动编辑并选对型号） |
| `bambu_list_presets` 看不到自建耗材预设 / 读不到云端所有预设 | v0.6.1 起会扫描 Studio 用户目录；先看 `bambu-muse doctor` 的 `user_presets` 项是否列出目录、`bambu_list_presets` 的 `user_presets` 是否有你的预设。没有的话确认目录（Linux `~/.config/BambuStudio/user/<uid>/filament`，Flatpak 在 `~/.var/app/com.bambulab.BambuStudio/config/BambuStudio/user/<uid>/filament`），或在 config.json 的 `studio.user_dir` 填那个含 `filament/` 的目录后重启服务 |
| 卡片/报告只写型号 ID（如 `GFDJ01`）不写品牌名；255 查不到品牌也不说明 | v0.6.1 起按 `filament_id` 反查本机预设显示品牌名（`brand`，如“大简”）；查不到时 `brand_note` 与卡片「品牌未识别：…」会写明原因（本机没有该 ID 的预设，第三方/自定义耗材） |
| 外挂料盘余量显示 0% 并告警 | v0.6.1 起外挂（254/255）`remain ≤ 0` 一律当未知（`null`），不再告警；AMS 的 0% 仍当空料提醒 |
| `bambu_status` 的左右喷嘴和卡片/引擎状态对不上 | 以 `nozzle_units[].side_label` / `nozzle_summary` 为准。X2D/H2D 的 MQTT physical id 是 1=左、0=右，Studio 数组是 index 0=左、1=右；v0.6.4 会先重排再生成切片配置。`physical_id` / `raw_id` 可用于对照原始状态，不要直接把 id 升序当左右 |
| 默认 PLA 碰上外挂 PETG 直接拦切片，不会自动换 PETG 预设 | v0.6.2 起 auto_fix 也处理显式槽位 `material_mismatch`：保持 `--ams-slot 254` 不变，按该槽实际材料/子类型/ID 换预设；用户自建预设优先。ID 无法严格对应（如真实 `P050E559` vs 预设 `GFDJ01`）时继续切片但给 `filament_id_unverified` 警告；只有 `auto_fix=false` 或修不了时才拦 |
| 自建预设没被自动选中 | 确认预设名后缀是 `@Bambu Lab <机型>` 或 `@BBL <机型>`（如 `@Bambu Lab X2D 0.4 nozzle`），云电脑的 Studio 用户预设目录里有它；自动换预设优先按材料/子类型和 `filament_id` 挑（不再看温度）。要指定就用 `filaments` 显式传预设名（输入里有温度关键字也不会触发拦截） |
| 外挂料盘没出现在同步结果里 | 先在拓竹屏幕（或 Handy）里给外挂料盘设好材料——外挂是手动编辑的，不会像 AMS 一样读 RFID；设好后 `bambu_status` 的 `spools.external` 里应出现 `slot 254/255`。若打印机只在 `vt_tray` 上报而解析不到，把 `bambu_status` 原文发回来对字段；`external_spool=off` 只是不参与自动匹配，不是故障 |
| preflight 报外挂料盘"没有装料"但屏幕上有 | 云引擎 preflight 只读 `vir_slot`（X/H/P2 系列）；A1/P1 等只在 `vt_tray` 上报外挂的机型会被它误判。先用 AMS 槽位，或 `bambu_engine_call` 调引擎原生命令；起打前以 `bambu_status` 的 `spools.external` 为准 |
| Wiki 参考为空 / doctor 的 wiki 是 `[WARN]` | 云电脑访问不了 wiki.bambulab.com：只影响卡片里的资料，不影响切片与起打；可设 `wiki.enabled=false` 关掉自动查询，或检查出网/代理 |
| Muse 连不上 8787 | 安全组/防火墙是否放行；服务是否在跑（`systemctl --user status bambu-muse` 或 `curl /healthz`）；令牌是否带对 |
| 起打后 `print_outcome=unknown` | 先 `bambu_status` 看打印机是否已在打，别重复发送 |

---

## 11. 安全

- 服务默认监听 `0.0.0.0`，所有 `/mcp` 请求都要 `Authorization: Bearer <token>`；`/healthz` 不带业务数据。**建议安全组只放行你的 IP** 或走 SSH 隧道。
- 访问码、账号会话属于引擎/Studio 的配置（`~/.config/BambuStudio`、`~/.bambu-mcp` 等），本工具不读不写不打印它们；`config.json` 里只有监听地址与令牌（权限 600）。
- 起打/暂停/继续/停止/删除文件必须 `confirm=true`；Muse 的 SKILL 里也写了"先问用户再打"。
- 模型通过 base64 上传上限 80MB；更大的模型请直接放到云电脑上用 `model_path`。
- Wiki 功能只访问公开站点 `wiki.bambulab.com`（不接受其它域名的 URL 抓取），页面正文缓存在数据目录的 `wiki_cache/` 下；不读取、不上传任何账号凭据。

## 已知问题（Known Issues）

- **MakerWorld 国内站下载需配置 token**：搜索/详情可用；下载需在配置里填 `makerworld.cn_token_file`（指向你自己的 token 文件），未配置时下载会失败。不要把 token 提交到 Git。
- **MakerWorld 国际站登录状态未验证**：国际站走云引擎，登录态未经完整验证，下载失败先查登录。
- **云 MQTT 隧道重启需重跑**：云电脑/服务重启后 MQTT 隧道可能断开，需重新启动隧道脚本再查打印机状态。
- **双喷嘴映射要核对**：切片/起打前先同步打印机与耗材槽位；单色打印把模型合并为一份耗材，避免映射到没料的喷嘴导致失败。左右喷嘴分工以同步识别结果为准，不要凭记忆派发。
- **云模式退料受限**：退料可能被打印机拒绝，需在打印机屏幕或 Bambu Handy 操作。
- **中国区/机型验证有限**：见上文「已知限制」；A1/X2D 云起打需实测确认，Studio 升级后引擎可能失效。
