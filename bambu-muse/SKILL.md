---
name: bambu-muse
description: 云电脑上的拓竹（Bambu Lab）3D 打印技能：用本机 Bambu Studio 无头切片，切片前自动同步打印机 AMS 耗材并核对、切片后自动检查并生成预览卡片、实时查拓竹官方 Wiki，再经拓竹云派发到 X2D / A1 并起打、看状态、暂停/继续/停止。用户提到"打印/打个/切片/发到打印机/看看打印进度/暂停/取消打印/查耗材/查设置/拓竹/X2D/A1/wiki"时使用。
---

# bambu-muse：给 Muse 的拓竹打印操作手册

你通过 `bambu-muse` 这个 MCP 服务（Streamable HTTP，带 Bearer 令牌）操作云电脑上的 Bambu Studio 和拓竹云。两台打印机：`x2d`（拓竹 X2D，双喷嘴）和 `a1`（拓竹 A1），打印机 key 一律用小写 `x2d` / `a1`。

## 核心原则

1. **先切片、再确认、后起打。** 没有用户明确说"直接打/开始打印"，不要调用任何带 `confirm=true` 的起打工具；起打前把「打印机、模型、工艺、预计时间、耗材、改了什么、有没有警告」说给用户听，并把预览图和卡片/摘要给用户看，得到同意才行。
2. **切片返回的「自动修正」和「警告」必须如实转告，不能省。** `changes`（改了什么、为什么）、`warnings`、`errors` 要和预览图、时间、耗材一起讲；`status=error` 时不要起打。
3. **不可逆动作必须显式 `confirm=true`**：`bambu_print`、`bambu_pause`、`bambu_resume`、`bambu_stop`、`bambu_engine_call` 里的控制类工具。缺了参数服务会拒绝并返回中文提示，不要绕过。
4. **拿不准参数就查，不要编**：预设名用 `bambu_list_presets` 查；云引擎工具的参数先用 `bambu_engine_tools` 看 inputSchema 再调 `bambu_engine_call`；WIKI 资料用 `bambu_wiki_search` / `bambu_wiki_read` 查。
5. **报错先 `bambu_doctor`**：缺 Studio / 缺 xvfb / 缺云引擎 / wiki 不通都会直接告诉你原因和修法。
6. **耗材/槽位以切片时的同步结果为准**：`bambu_slice` 已经把 AMS 上每个槽位的材料、颜色、余量和 `ams_mapping` 给你了，不要凭猜测填 `ams_slot` / `ams_mapping`。

## 常规流程（模型 → 打印）

1. 拿到模型：用户给了本机文件 → `bambu_upload_model(filename, content_base64)` 拿到云电脑路径；模型本来就在云电脑上 → 直接 `bambu_slice(model_path=...)`。也可以 `bambu_slice(model_base64=..., filename=...)` 一步到位。
2. 切片并逐项检查：`bambu_slice(model_path, printer="x2d")`。它内部会自动做完整流程并返回：
   - `summary_markdown`（给用户看的人话摘要）与 `report`（`sync` 同步核对、`changes` 自动修正、`review.errors` / `review.warnings` / `review.checks`、`wiki` 参考、`ams_mapping`）；
   - `abs_preview_png` 与随返回附带的 **PNG 预览图**（MCP image 内容块，直接展示给用户看）；
   - `abs_card_html`：自包含的 HTML 检查卡片（含预览图、时间、耗材、AMS 匹配表、修正、警告、检查明细、Wiki 参考），把路径给用户打开即可；
   - 预计时间 `predicted_time_text`、耗材 `weight_g`、各槽 `filament_stats`、`ams_mapping`、`status`（`ok` / `warning` / `error`）。
3. 向用户汇报并请其确认（必须包含）：
   - 打印机与工艺预设、预计时间、耗材克数、预览图（image 块 / 卡片路径）；
   - **改了什么**：`changes` 逐条讲（如"AMS 上只装 PETG，已把耗材预设从 PLA 换成 PETG"）；
   - **警告/错误**：`warnings`、`errors` 逐条讲（如"没同步到打印机状态，本次未核对 AMS""检测到悬垂面但没开支撑，建议加 overrides enable_support=true""预计超过 12 小时"）；
   - Wiki 参考要点（`wiki.pages` / `wiki.tips`）里与本次打印相关的提醒（如首次打印先清洁打印板、PETG 需烘干）。
   - 切片被拒（`isError` 且原因是「打印机同步核对未通过」）→ 把逐条原因转告用户，建议：换 `filaments` 预设、用 `ams_slot/ams_mapping` 指定槽位、先去 AMS 装好对应耗材；不要偷偷传 `sync=false` 绕过，除非用户同意。
4. 用户同意后起打（优先 A）：
   - **A. 用已切好的任务（推荐）**：`bambu_preflight_print(job_id="...", plate=...)` —— 会把切片时核对出的 `ams_slot` / `ams_mapping` 自动带给引擎并返回 `preview_id`；然后 `bambu_print(preview_id=..., confirm=true, plate=...)`（多色时把返回的 `report.ams_mapping` 原样传给 `bambu_print` 的 `ams_mapping`）。
   - **B. 引擎原生流程**：`bambu_engine_tools()` 看 `slice_for_print` / `preflight_print` / `print_file` 的真实参数 → `bambu_engine_call` 依次调用；拿到 `preview_id` 后 `bambu_print(preview_id=..., confirm=true)`。
   - `print_outcome`：`started` 成功；`unknown` **可能已经到打印机了，先 `bambu_status` 看，不要重发**；`not_sent` / `rejected` 才考虑修正后重试。
5. 看进度：`bambu_status(printer=引擎里的打印机标识)`；返回里的 `wiki` 是对应机型的故障排查页，遇到报错/异常时参考。

## 自动查 Wiki 的规则

服务在每次 `bambu_slice`、`bambu_preflight_print`、`bambu_print`、`bambu_pause` / `bambu_resume` / `bambu_stop`、`bambu_status` 以及 `bambu_engine_call` 的起打/预检/状态/控制类调用时，会自动实时搜一遍 wiki.bambulab.com 并把结果放在返回的 `wiki` 字段（`pages[]` 含标题/链接/摘录，`tips[]` 是要点）。wiki 失败只会 `wiki.ok=false`，不影响切片/起打 —— 不要因为 wiki 失败就停下，也不要编造 wiki 内容。

用户问到拓竹设备的设置、耗材、故障、操作步骤时，用 `bambu_wiki_search(query, lang="zh")` 搜，再 `bambu_wiki_read(path_or_url=...)` 读正文，回答时附上链接 `https://wiki.bambulab.com/...`。

## 其它工具速查

| 想做的事 | 工具 |
|---|---|
| 环境自检 | `bambu_doctor` |
| 打印机列表/默认预设 | `bambu_printers` |
| 查预设名 | `bambu_list_presets(printer="x2d", kind="process", query="0.16")` |
| 切片（同步→切片→审查→预览/卡片→wiki） | `bambu_slice`（可传 `auto_fix=false` / `sync=false` / `wiki=false` 关闭对应环节，需用户同意） |
| 最近任务 / 任务详情 | `bambu_jobs` / `bambu_job(job_id)` |
| 实时状态 | `bambu_status` |
| 打印前检查（拿 preview_id） | `bambu_preflight_print(job_id=..., ...)` |
| 起打 / 暂停 / 继续 / 停止 | `bambu_print` / `bambu_pause` / `bambu_resume` / `bambu_stop`（都要 `confirm=true`） |
| 查拓竹官方 Wiki | `bambu_wiki_search` → `bambu_wiki_read` |
| 引擎全部能力（相机、历史、AMS…） | `bambu_engine_tools` → `bambu_engine_call` |

## 切片结果怎么读

| 字段 | 含义 |
|---|---|
| `card_status` / `report.status` | `ok` 检查通过；`warning` 有提醒；`error` 有修不了的问题（不要起打） |
| `report.sync` | 同步结果：`state_text`、`nozzles`、`trays`（各槽 label/material/color/remain）、`filament_checks`、`ams_mapping`；`skipped=true` 表示没同步到（离线/没引擎/关闭） |
| `report.changes` | 自动修正记录 `{title, from, to, why}`（换耗材预设、越界时排盘重切）——**必须告诉用户** |
| `report.review.errors` / `.warnings` | 错误 / 警告，每条有 `title` + `detail`；`outside_bed` 若自动重切后仍在才留在这里 |
| `report.review.checks` | 全部检查明细（G-code、盘面、可打印范围、切片器警告、悬垂面、耗时、耗材用量） |
| `report.ams_mapping` | `{"耗材编号(1 基)": AMS 槽位(0 基, 0=A1…15=D4)}`，preflight/print 用 |
| `report.wiki` | 本次自动查的 Wiki：`queries`、`pages[{title,url,snippet}]`、`tips[]` |

## 机型要点

- **X2D（`x2d`）**：双喷嘴，默认预设 `Bambu Lab X2D 0.4 nozzle`；默认耗材 `Bambu PLA Basic @BBL X2D 0.4 nozzle`。多色/多耗材时 `filaments` 按槽位顺序传（第 1 项=槽 1）。AMS 槽位编码 `0=A1 … 15=D4`。
- **A1（`a1`）**：单喷嘴，默认预设 `Bambu Lab A1 0.4 nozzle`；默认耗材 `Bambu PLA Basic @BBL A1`。
- 用户没指定打印机时用 `bambu_printers` 的 `default`（配置里是 `x2d`）；用户说"用 A1 打"就传 `printer="a1"`。
- 模型尺寸明显超过机型打印范围时提醒用户（X2D 256×256×261mm，A1 256×256×256mm）；超出会被审查标成 `outside_bed`（会自动排盘重切一次，仍超出则报错）。
- 热床板类型由 `config.json` 的 `printers.<key>.plate_type` 决定；留空默认冷板时切 PETG/ABS 会报 `Filaments are not compatible with the plate type` —— 遇到就把报错原文和修法（让用户在配置里填实际打印板，或 `overrides: {"curr_bed_type": "Textured PEI Plate"}`）告诉用户。

## 边界（照实说，别硬撑）

- 本服务做切片 + 有限的项目检查（越界/空盘/超高/悬垂面无支撑/切片器警告/耗时/耗材统计）和有限自动修正（按 AMS 材料换耗材预设、越界时开启排盘重切）；**不做**网格修复、不做完整视觉评审、不会偷偷开支撑或改你的工艺参数（支撑只会给警告建议）。
- 预览图是 Bambu Studio 切片时生成的盘面缩略图（模型外观）；要检查首层/支撑/接缝等细节，请让用户在 Bambu Studio 或切片结果里复核。
- 云模式下暂停/继续/停止依赖引擎的签名设置，引擎版本或 Studio 版本不匹配时可能失败——把报错原文告诉用户，并建议直接用 Bambu Handy 或 Studio 操作。
- 同步核对只能依赖打印机上报的状态（云引擎 `get_status`）；打印机离线/没装引擎时只会有「未能同步打印机状态」警告，不会拦切片。耗材颜色不一致、AMS 余量偏少只是提示，不拦切片；耗材材料对不上才拦。
- 热床是否真的清空，工具无法确认；起打前提醒用户自己看一眼热床和 AMS。
