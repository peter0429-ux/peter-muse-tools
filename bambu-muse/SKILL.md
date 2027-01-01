---
name: bambu-muse
description: 云电脑上的拓竹（Bambu Lab）3D 打印技能：用本机 Bambu Studio 无头切片，切片前自动同步打印机 AMS / 外挂料盘耗材与双喷嘴流量类型/挤出机分配并核对、切片后自动检查并生成预览卡片、实时查拓竹官方 Wiki，再经拓竹云派发到 X2D / A1 并起打、看状态、暂停/继续/停止。用户提到"打印/打个/切片/发到打印机/看看打印进度/暂停/取消打印/查耗材/查设置/拓竹/X2D/A1/wiki"时使用。
---

# bambu-muse：给 Muse 的拓竹打印操作手册

你通过 `bambu-muse` 这个 MCP 服务（Streamable HTTP，带 Bearer 令牌）操作云电脑上的 Bambu Studio 和拓竹云。两台打印机：`x2d`（拓竹 X2D，双喷嘴）和 `a1`（拓竹 A1），打印机 key 一律用小写 `x2d` / `a1`。

## 核心原则

1. **先切片、再确认、后起打。** 没有用户明确说"直接打/开始打印"，不要调用任何带 `confirm=true` 的起打工具；起打前把「打印机、模型、工艺、预计时间、耗材、改了什么、有没有警告」说给用户听，并把预览图和卡片/摘要给用户看，得到同意才行。
2. **切片返回的「自动修正」和「警告」必须如实转告，不能省。** `changes`（改了什么、为什么）、`warnings`、`errors` 要和预览图、时间、耗材一起讲；`status=error` 时不要起打。
3. **不可逆动作必须显式 `confirm=true`**：`bambu_print`、`bambu_pause`、`bambu_resume`、`bambu_stop`、`bambu_engine_call` 里的控制类工具。缺了参数服务会拒绝并返回中文提示，不要绕过。
4. **拿不准参数就查，不要编**：预设名用 `bambu_list_presets` 查；云引擎工具的参数先用 `bambu_engine_tools` 看 inputSchema 再调 `bambu_engine_call`；WIKI 资料用 `bambu_wiki_search` / `bambu_wiki_read` 查。
5. **报错先 `bambu_doctor`**：缺 Studio / 缺 xvfb / 缺云引擎 / wiki 不通都会直接告诉你原因和修法。
6. **耗材/槽位以切片时的同步结果为准**：`bambu_slice` 已经把打印机上每个装料位置（AMS 槽位 A1–D4，或外挂料盘 254/255）的材料、子类型、**品牌名（`brand`，如“大简”）**、型号 ID（`filament_id`）、颜色、余量、温度范围（`temp_min`/`temp_max`，仅展示）和 `ams_mapping` 给你了，不要凭猜测填 `ams_slot` / `ams_mapping`。**外挂料盘在映射里是 254/255，起打时只能通过 `ams_mapping` 传（云引擎的 `ams_slot` 只接受 0–15）。** 外挂料盘不报余量时 `remain` 为 `null`（显示“余量未知”），不要当成 0% 去提醒用户。

   **按用户预置的耗材参数打**：用户说“用我预置的参数 / 用打印机上设好的参数”时，选 `filaments` 就用用户点名的自定义预设（名字常是 `xxx @Bambu Lab X2D 0.4 nozzle` 或 `大简 PETG HF`，用 `bambu_list_presets` 查，返回里的 `user_presets` 是全部用户自建预设）；不指定时照常调 `bambu_slice`，`auto_fix` 会按槽位实际材料/子类型/`filament_id` 自动换预设并记在 `changes`；显式指定 `ams_slot=254/255` 或 AMS 槽位时，即使默认材料不符也会自动换预设，**保持指定槽位不变**（v0.6.2）。用户自建预设优先；真实产品 ID（如 `P050E559`）无法和预设 `GFDJ01` 严格对应时继续切片，但必须转告 `filament_id_unverified` 警告。**同步核对品牌型号（`filament_id`）与双喷嘴流量/挤出机**：预设的 `filament_id` 与槽位上报的 `tray_info_idx` 不符（`filament_id_mismatch`）时，`auto_fix=true` 会按槽位 `filament_id` 自动换成同型号预设（如“大简 PETG HF”）；本机没有任何预设带这个 `filament_id` 时，退回按材料/子类型选预设继续切片并给 `filament_id_unverified` 警告（要如实转告用户，建议在 Studio 新建该耗材预设）。只有 `auto_fix=false`、或显式指定了错误型号预设且本机有正确预设时才拦——把报错逐条转告用户，建议换用与槽位同型号的预设（`bambu_list_presets` 查）或把槽位耗材改对；不要擅自传 `sync=false` 绕过。**温度范围（打印机槽位的 `temp_min/temp_max` vs 预设的 nozzle_temperature_range_*）从 v0.5.1 起不参与核对、不拦切片**，两者不一致是常态（同一卷料两边填的数常不同），不要因此拒切或自行改用户参数。**双喷嘴（X2D/H2D）喷嘴流量类型（标准/高流量）与耗材所在喷嘴必须与机型配置一致**，否则起打后打印机暂停报 `05FE_803C`（左/右喷嘴设置与切片文件不一致）。X2D/H2D 的 MQTT physical id 是 **1=左、0=右**，Studio 切片数组是 **index 0=左、index 1=右**，不要按 id 升序猜左右；以 `nozzle_units[].side_label` / `physical_id` 为准。`auto_fix=true` 会自动写 `nozzle_volume_type` / `filament_map`（字符串数组，如 `["2"]`）并对齐，记入 `changes`（`nozzle_align`）；切片后还会审计最终 3MF，`report.nozzle_audit.ok` 必须为 true，盘级映射也会同步为 `Manual`。`auto_fix=false` 时会拦切片（`nozzle_flow_mismatch` / `extruder_mismatch`），按文案改机型配置或开 `auto_fix`。**遇到 05FE_803C 必须升级 v0.6.4 并重新切片，不能复用旧 3MF。**

## 常规流程（模型 → 打印）

1. 拿到模型：用户给了本机文件 → `bambu_upload_model(filename, content_base64)` 拿到云电脑路径；模型本来就在云电脑上 → 直接 `bambu_slice(model_path=...)`。也可以 `bambu_slice(model_base64=..., filename=...)` 一步到位。
2. 切片并逐项检查：`bambu_slice(model_path, printer="x2d")`。它内部会自动做完整流程并返回：
   - `summary_markdown`（给用户看的人话摘要）与 `report`（`sync` 同步核对、`changes` 自动修正、`review.errors` / `review.warnings` / `review.checks`、`wiki` 参考、`ams_mapping`）；
   - `abs_preview_png` 与随返回附带的 **PNG 预览图**（MCP image 内容块，直接展示给用户看）；
   - `abs_card_html`：自包含的 HTML 检查卡片：首屏只有重要信息（预览图、时间、耗材、同步速览、自动修正、警告），耗材匹配表 / 完整同步 / 检查明细 / Wiki 参考**默认折叠**、点开再看，把路径给用户打开即可；
   - 预计时间 `predicted_time_text`、耗材 `weight_g`、各槽 `filament_stats`、`ams_mapping`、`status`（`ok` / `warning` / `error`）；双喷嘴任务还要看 `report.nozzle_audit.ok`（最终 3MF 的喷嘴流量/耗材映射审计，false 时不要起打）。
3. 向用户汇报并请其确认（必须包含）：
   - 打印机与工艺预设、预计时间、耗材克数、预览图（image 块 / 卡片路径）；
   - **改了什么**：`changes` 逐条讲（如"AMS 上只装 PETG，已把耗材预设从 PLA 换成 PETG"）；
   - **警告/错误**：`warnings`、`errors` 逐条讲（如"没同步到打印机状态，本次未核对 AMS""检测到悬垂面但没开支撑，建议加 overrides enable_support=true""预计超过 12 小时"）；
   - Wiki 参考要点（`wiki.pages` / `wiki.tips`）里与本次打印相关的提醒（如首次打印先清洁打印板、PETG 需烘干）。
   - 切片被拒（`isError` 且原因是「打印机同步核对未通过」）→ 把逐条原因转告用户：`filament_missing` / 显式槽位 `material_mismatch` 在 `auto_fix=true` 时会按槽位实际耗材自动换预设；仍被拦时建议换 `filaments` 预设或先去 AMS / 外挂料盘装好对应耗材；`filament_id_mismatch` 建议换用与槽位同型号的预设（或把打印机槽位的耗材改对）；`nozzle_flow_mismatch` / `extruder_mismatch` 建议开 `auto_fix` 自动对齐喷嘴流量与耗材分配，或按文案改机型预设的 `nozzle_volume_type` / `filament_map`；都可用 `ams_slot/ams_mapping` 指定槽位（AMS 用 0–15，外挂料盘用 254/255）；不要偷偷传 `sync=false` 绕过，除非用户同意。温度范围不一致不会拦切片，不用处理。
4. 用户同意后起打（优先 A）：
   - **A. 用已切好的任务（推荐）**：`bambu_preflight_print(job_id="...", plate=...)` —— 会把切片时核对出的槽位映射自动带给引擎并返回 `preview_id`（AMS 单槽自动用 `ams_slot`；多色或含外挂料盘 254/255 时自动用 `ams_mapping`）；然后 `bambu_print(job_id="...", preview_id=..., confirm=true, plate=...)`。**不要省略 `job_id`**：引擎的 `print_file` 同时要求 `file` 与 `preview_id`，`job_id` 会自动带上该任务的 `.gcode.3mf`，否则会报 `expected string, received undefined at file`。也可以直接 `bambu_print(job_id="...", confirm=true)`，服务会复用该任务上次 preflight 的 `preview_id`、文件与槽位映射。**只要映射里含外挂料盘（或不止一项），`bambu_print` 必须原样带上 `ams_mapping=report.ams_mapping`**，否则与 preflight 的选项不一致会被引擎拒绝。
   - **B. 引擎原生流程**：`bambu_engine_tools()` 看 `slice_for_print` / `preflight_print` / `print_file` 的真实参数 → `bambu_engine_call` 依次调用；拿到 `preview_id` 后，若已有 `bambu_slice` 的 `job_id`，用 `bambu_print(job_id=..., preview_id=..., confirm=true)`；纯引擎文件则用 `bambu_print(file="...", preview_id=..., confirm=true)`。
   - **`preview_id` 只在同一次服务运行内有效**（引擎进程常驻保存，一次性消费）。若报 `preview_id` 找不到/过期/无效：立刻重新 `bambu_preflight_print(job_id=...)` 拿新的，紧接着 `bambu_print(job_id=..., preview_id=..., confirm=true)`；中间不要重启服务，也不要隔很久再打。
   - `print_outcome`：`started` 成功；`unknown` **可能已经到打印机了，先 `bambu_status` 看，不要重发**；`not_sent` / `rejected` 才考虑修正后重试。
5. 看进度：`bambu_status(printer=引擎里的打印机标识)`。返回的 `spools` 是解析好的耗材位置：`ams`（已装料的 AMS 槽位）、`external`（外挂料盘 254/255，含空位）、`loaded`（全部装料位置），每项带 `brand`（品牌名，如“大简”）、`brand_preset`、`brand_note`（查不到品牌时的原因说明）；`nozzle_units`（顶层与 `spools` 都有，含 `side_label`: `左主喷嘴`/`右辅助喷嘴`）与 `nozzle_summary`（如“左主喷嘴 0.4mm 标准 · 右辅助喷嘴 0.4mm 高流量”）。**喷嘴左右一律以 `nozzle_units[].side_label` / `nozzle_summary` 为准（extruder 1=左主、2=右辅），不要用引擎 markdown 里 Right/Left extruder 的标签（X2D 上相反）。** 返回里的 `wiki` 是对应机型的故障排查页。

## 外挂料盘（254/255）怎么打

打印机上预置好参数的外挂料盘（拓竹屏幕上设好材料/颜色，或 A1 的外挂料架）不需要额外操作，走标准流程即可：

1. `bambu_status(printer=...)` 看 `spools.external` 确认外挂料盘的材料/子类型/颜色（`temp_min/temp_max` 仅作展示，不参与核对；`loaded=true` 表示有料）；`spools.loaded` 里也会出现 `slot: 254/255` 的条目。
2. `bambu_slice` 照常调用：切片前同步会把 AMS 和外挂料盘一起参与匹配——AMS 没有对应材料而外挂料盘有 → 自动映射到 254/255（若材料也与默认预设不同，会在 `auto_fix` 下自动换成匹配预设并记进 `changes`；自动挑预设时优先与打印机槽位参数一致的自定义预设，如 `Aliz ... @Bambu Lab X2D 0.4 nozzle`）；AMS 与外挂料盘都有同材料时，默认优先 AMS，颜色更接近外挂料盘（或你用 `ams_slot=254/255`、`ams_mapping={"1": 254}` 明确指定）才会选外挂。
3. 起打：`bambu_preflight_print(job_id=..., ams_mapping={"1": 254})` → `bambu_print(job_id=..., preview_id=..., ams_mapping={"1": 254}, confirm=true)`；`report.next` 里会直接给出这句话的写法。
4. 映射槽位含义：`254` = 单喷嘴机型的外挂料盘，或双喷嘴机型（X2D/H2D）的左侧/副喷嘴外挂；`255` = 双喷嘴机型的右侧/主喷嘴外挂。用户说"用外挂打"但没说是哪个 → 用 `bambu_status` 的 `spools.external` 里 `loaded=true` 的那个；两个都装了不同材料就按模型耗材匹配。
5. 外挂料盘报"没有装料"时：先确认拓竹屏幕上外挂已设置好材料（外挂是手动编辑的，不会像 AMS 一样读 RFID）；`external_spool=off` 是用户在配置里关掉外挂自动匹配，不是故障。

## 自动查 Wiki 的规则

服务在每次 `bambu_slice`、`bambu_preflight_print`、`bambu_print`、`bambu_pause` / `bambu_resume` / `bambu_stop`、`bambu_status` 以及 `bambu_engine_call` 的起打/预检/状态/控制类调用时，会自动实时搜一遍 wiki.bambulab.com 并把结果放在返回的 `wiki` 字段（`pages[]` 含标题/链接/摘录，`tips[]` 是要点）。wiki 失败只会 `wiki.ok=false`，不影响切片/起打 —— 不要因为 wiki 失败就停下，也不要编造 wiki 内容。

用户问到拓竹设备的设置、耗材、故障、操作步骤时，用 `bambu_wiki_search(query, lang="zh")` 搜，再 `bambu_wiki_read(path_or_url=...)` 读正文，回答时附上链接 `https://wiki.bambulab.com/...`。

## 其它工具速查

| 想做的事 | 工具 |
|---|---|
| 环境自检 | `bambu_doctor` |
| 打印机列表/默认预设 | `bambu_printers` |
| 查预设名 | `bambu_list_presets(printer="x2d", kind="process", query="0.16")`；查耗材预设用 `kind="filament"`，用户自建预设在返回的 `user_presets` 里（不受 `query` 过滤） |
| 切片（同步→切片→审查→预览/卡片→wiki） | `bambu_slice`（可传 `auto_fix=false` / `sync=false` / `wiki=false` 关闭对应环节，需用户同意） |
| 最近任务 / 任务详情 | `bambu_jobs` / `bambu_job(job_id)` |
| 实时状态（含 `spools` 耗材位置） | `bambu_status` |
| 打印前检查（拿 preview_id） | `bambu_preflight_print(job_id=..., ...)`（自动带槽位映射） |
| 起打 / 暂停 / 继续 / 停止 | `bambu_print` / `bambu_pause` / `bambu_resume` / `bambu_stop`（都要 `confirm=true`） |
| 查拓竹官方 Wiki | `bambu_wiki_search` → `bambu_wiki_read` |
| 引擎全部能力（相机、历史、AMS…） | `bambu_engine_tools` → `bambu_engine_call` |

## 切片结果怎么读

| 字段 | 含义 |
|---|---|
| `card_status` / `report.status` | `ok` 检查通过；`warning` 有提醒；`error` 有修不了的问题（不要起打） |
| `report.sync` | 同步结果：`state_text`、`nozzles`、`nozzle_units`（左右喷嘴 `{extruder, side, side_label, diameter, flow, type, physical_id, raw_id}`；X2D/H2D physical id 1=左、0=右，输出顺序为 Studio 的左/右；`flow` 为 `standard`/`high_flow`/`tpu_high_flow`）、`nozzle_summary`（中文喷嘴速览）、`trays`（AMS 各槽 label/material/subtype/filament_id/brand/brand_preset/brand_note/color/remain/temp_min/temp_max）、`external`（外挂料盘 254/255，同样带品牌与型号字段；余量未知时 `remain=null`）、`filament_checks`（含 `expected_filament_id`/`actual_filament_id`/`filament_id_match` 型号核对、`actual_brand`/`actual_brand_preset`/`actual_brand_note`、`extruder`/`nozzle_side`；`printer_temp`/`preset_temp` 仅展示，不参与核对）、`ams_mapping`、`machine_overrides`（本次自动对齐的机型覆盖）；`skipped=true` 表示没同步到（离线/没引擎/关闭） |
| `report.changes` | 自动修正记录 `{title, from, to, why, slot, trigger}`（换耗材预设——含按材料 `filament_missing`、显式槽位材料 `material_mismatch`、按槽位型号/品牌 `filament_id_mismatch`、对齐喷嘴流量/耗材分配 `nozzle_align`、越界时排盘重切）——**必须告诉用户**；显式槽位换预设时 `slot` 保持不变 |
| `report.machine_overrides` | 本次切片为对齐打印机喷嘴流量/挤出机而覆盖的机型配置（`nozzle_volume_type` / `default_nozzle_volume_type` / `filament_map` / `filament_map_mode`），`filament_map` 是字符串数组；只作用于本次切片，不改预设文件 |
| `report.nozzle_audit` | 最终 3MF 产物审计：`ok`、实际/预期 `nozzle_volume_type` 与 `filament_map`、`problems`。`ok=false` 表示切片文件不可信，不要 preflight/起打 |
| `report.review.errors` / `.warnings` | 错误 / 警告，每条有 `title` + `detail`；`outside_bed` 若自动重切后仍在才留在这里 |
| `report.review.checks` | 全部检查明细（G-code、盘面、可打印范围、切片器警告、悬垂面、耗时、耗材用量） |
| `report.preview` | `{file, source}`；`source`: `studio`（切片器缩略图）/ `render`（软件渲染兜底，云上 Linux 常见）/ `model_3mf`（输入 3mf 自带）；有预览图就不要再报「没有取到预览图」 |
| `report.ams_mapping` | `{"耗材编号(1 基)": 槽位}`；AMS 槽位 `0–15`（0=A1…15=D4），外挂料盘 `254`（单喷嘴外挂 / 双喷嘴左）或 `255`（双喷嘴右）。preflight/print 用；含 254/255 时只能以 `ams_mapping` 传给引擎 |
| `report.wiki` | 本次自动查的 Wiki：`queries`、`pages[{title,url,snippet}]`、`tips[]` |

## 机型要点

- **X2D（`x2d`）**：双喷嘴，默认预设 `Bambu Lab X2D 0.4 nozzle`；默认耗材 `Bambu PLA Basic @BBL X2D 0.4 nozzle`。多色/多耗材时 `filaments` 按槽位顺序传（第 1 项=槽 1）。AMS 槽位编码 `0=A1 … 15=D4`；外挂料盘 `254`=左/副喷嘴、`255`=右/主喷嘴。双喷嘴要确认左右喷头的流量类型（标准 / 高流量）与耗材接的喷嘴：`bambu_status.nozzle_summary` / `nozzle_units[].side_label` 看实际值（MQTT physical id 1=左、0=右；Studio/extruder 1=左主、2=右辅）。与切片机型配置不一致会触发打印机 `05FE_803C` 暂停——保持 `auto_fix=true` 会自动写 `nozzle_volume_type` / `filament_map` 对齐（`changes` 里有 `nozzle_align`），并审计最终 3MF（`report.nozzle_audit.ok=true`）。
- **A1（`a1`）**：单喷嘴，默认预设 `Bambu Lab A1 0.4 nozzle`；默认耗材 `Bambu PLA Basic @BBL A1`。外挂料盘（外挂料架）只有一个，槽位 `254`，显示名"外挂料盘"。
- 外挂料盘参与自动匹配由 `printers.<key>.external_spool` 控制（默认 `auto`；`off` 时自动匹配只看 AMS，但显式传 `ams_slot=254/255` 仍然有效）。
- 用户没指定打印机时用 `bambu_printers` 的 `default`（配置里是 `x2d`）；用户说"用 A1 打"就传 `printer="a1"`。
- 模型尺寸明显超过机型打印范围时提醒用户（X2D 256×256×261mm，A1 256×256×256mm）；超出会被审查标成 `outside_bed`（会自动排盘重切一次，仍超出则报错）。
- 热床板类型由 `config.json` 的 `printers.<key>.plate_type` 决定；留空默认冷板时切 PETG/ABS 会报 `Filaments are not compatible with the plate type` —— 遇到就把报错原文和修法（让用户在配置里填实际打印板，或 `overrides: {"curr_bed_type": "Textured PEI Plate"}`）告诉用户。

## 边界（照实说，别硬撑）

- 本服务做切片 + 有限的项目检查（越界/空盘/超高/悬垂面无支撑/切片器警告/耗时/耗材统计）和有限自动修正（按打印机实际材料（AMS 或外挂料盘）换耗材预设、越界时开启排盘重切）；**不做**网格修复、不做完整视觉评审、不会偷偷开支撑或改你的工艺参数（支撑只会给警告建议）。
- 预览图优先用 Bambu Studio 切片时生成的盘面缩略图；Linux 无头环境没有缩略图时本工具会软件渲染一张（卡片标「软件渲染预览」），能看外形但不是盘面截图。要检查首层/支撑/接缝等细节，请让用户在 Bambu Studio 或切片结果里复核。
- 云模式下暂停/继续/停止依赖引擎的签名设置，引擎版本或 Studio 版本不匹配时可能失败——把报错原文告诉用户，并建议直接用 Bambu Handy 或 Studio 操作。
- 同步核对只能依赖打印机上报的状态（云引擎 `get_status`）；打印机离线/没装引擎时只会有「未能同步打印机状态」警告，不会拦切片。耗材颜色不一致、余量偏少只是提示，不拦切片；**材料对不上（`filament_missing`）、预设型号和槽位 `filament_id` 不符（`filament_id_mismatch`）、双喷嘴流量类型不符（`nozzle_flow_mismatch`）与耗材所在喷嘴不符（`extruder_mismatch`）会拦切片**——`auto_fix=true` 时 `filament_missing`/显式槽位 `material_mismatch`/`filament_id_mismatch` 会自动换成匹配预设（显式槽位保持槽位不变，按实际材料/子类型/`filament_id` 找，如“大简 PETG HF”；用户预设优先），后两项自动对齐喷嘴；`filament_id_mismatch` 若本机没有对应型号的预设则降级为 `filament_id_unverified` 警告（`filament_checks[].filament_id_match=null`）继续切。温度范围不参与核对，不会拦。外挂料盘余量通常未知（`0`/`-1`/`null` 一律当未知），不会做余量提醒。
- 打印机上的耗材温度范围来自状态的 `nozzle_temp_min`/`nozzle_temp_max`，只解析用于展示（`bambu_status`/`report.sync`/卡片），**v0.5.1 起不再用来核对、不拦切片**（实测同一卷料打印机设 220–270℃、Studio 预设 230–270℃ 很常见，不同品牌预设温度也常相同，拿温度拦会误伤）。耗材型号来自槽位的 `tray_info_idx`（= 预设的 `filament_id`），品牌名由 `filament_id` 反查本机预设（含用户自建预设目录）得到；查不到时 `brand_note` 会说明原因（第三方/自定义耗材，本机没有该型号预设）。外挂料盘没上报品牌/型号时型号项跳过、不误拦。工具不会修改任何预设参数；`auto_fix=true` 时型号不一致会自动换成同型号预设或降级为警告，显式槽位材料不符也会自动换预设且保持槽位不变，`auto_fix=false` 时才拦，需换用与槽位同型号的预设或征得用户同意后 `sync=false`。
- 外挂料盘的状态字段：X/H/P2 系列在 `vir_slot`，A1/P1 系列在 `vt_tray`，本工具两者都解析（`bambu_status` 的 `spools.external`、`bambu_slice` 的 `report.sync.external` 都能看到）。但**云引擎自己的 preflight 只读 `vir_slot`**：如果某台机器只在 `vt_tray` 上报外挂料盘（例如 A1），起打前 preflight 可能报"外挂没有装料"——把报错和这条原因一起告诉用户，建议先用 AMS 槽位，或用 `bambu_engine_call` 走引擎原生命令。
- `preview_id` 保存在常驻引擎进程内存里（且一次性使用），服务重启、引擎进程退出或已经成功起打一次后都会失效；不要跨重启复用旧 `preview_id`，失效时重新 `bambu_preflight_print` 即可。
- 热床是否真的清空、外挂料盘是否真的把料送进喷嘴，工具无法确认；起打前提醒用户自己看一眼热床、AMS 和外挂料盘。
