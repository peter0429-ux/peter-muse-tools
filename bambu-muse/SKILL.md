---
name: bambu-muse
description: 云电脑上的拓竹（Bambu Lab）3D 打印技能：用本机 Bambu Studio 无头切片，经拓竹云派发到 X2D / A1 并起打、看状态、暂停/继续/停止。用户提到"打印/打个/切片/发到打印机/看看打印进度/暂停/取消打印/拓竹/X2D/A1"时使用。
---

# bambu-muse：给 Muse 的拓竹打印操作手册

你通过 `bambu-muse` 这个 MCP 服务（Streamable HTTP，带 Bearer 令牌）操作云电脑上的 Bambu Studio 和拓竹云。两台打印机：`x2d`（拓竹 X2D，双喷嘴）和 `a1`（拓竹 A1），打印机 key 一律用小写 `x2d` / `a1`。

## 核心原则

1. **先切片、再确认、后起打。** 没有用户明确说"直接打/开始打印"，不要调用任何带 `confirm=true` 的起打工具；起打前把「打印机、模型、工艺、预计时间、耗材克数」说给用户听并得到同意。
2. **不可逆动作必须显式 `confirm=true`**：`bambu_print`、`bambu_pause`、`bambu_resume`、`bambu_stop`、`bambu_engine_call` 里的控制类工具。缺了参数服务会拒绝并返回中文提示，不要绕过。
3. **拿不准参数就查，不要编**：预设名用 `bambu_list_presets` 查；云引擎工具的参数先用 `bambu_engine_tools` 看 inputSchema 再调 `bambu_engine_call`。
4. **报错先 `bambu_doctor`**：缺 Studio / 缺 xvfb / 缺云引擎都会直接告诉你原因和修法。
5. **不知道 AMS 槽位就先看状态**：`bambu_status` 会列出每个 AMS 槽位的材料与颜色，不要凭猜测填 `ams_slot` / `ams_mapping`。

## 常规流程（模型 → 打印）

1. 拿到模型：用户给了本机文件 → `bambu_upload_model(filename, content_base64)` 拿到云电脑路径；模型本来就在云电脑上 → 直接 `bambu_slice(model_path=...)`。也可以 `bambu_slice(model_base64=..., filename=...)` 一步到位。
2. 切片：`bambu_slice(model_path, printer="x2d")`。返回 `job_id`、`predicted_time_text`、`weight_g`、`abs_gcode_3mf`。要改参数就传 `process`（如 `"0.16mm Standard @BBL X2D"`）或 `overrides`（如 `{"sparse_infill_density":"15%","enable_support":true}`）。
3. 向用户汇报：打印机、工艺预设、预计时间、耗材克数；问要不要打。
4. 用户同意后起打（两条路，优先 A）：
   - **A. 引擎原生流程（推荐）**：`bambu_engine_tools()` 看 `slice_for_print` / `preflight_print` / `print_file` 的真实参数 → 用 `bambu_engine_call` 依次调用；拿到 `preview_id` 后用 `bambu_print(preview_id=..., confirm=true)` 起打。
   - **B. 用已切好的任务**：`bambu_preflight_print(job_id=..., ...)` 把本工具切出的 `.gcode.3mf` 交给引擎 preflight；返回 `preview_id` 后同样 `bambu_print(preview_id=..., confirm=true)`。
   - 工具返回的 `print_outcome`：`started` 成功；`unknown` **可能已经到打印机了，先 `bambu_status` 看，不要重发**；`not_sent` / `rejected` 才考虑修正后重试。
5. 看进度：`bambu_status(printer=引擎里的打印机标识)`。

## 其它工具速查

| 想做的事 | 工具 |
|---|---|
| 环境自检 | `bambu_doctor` |
| 打印机列表/默认预设 | `bambu_printers` |
| 查预设名 | `bambu_list_presets(printer="x2d", kind="process", query="0.16")` |
| 切片 | `bambu_slice` |
| 最近任务 / 任务详情 | `bambu_jobs` / `bambu_job(job_id)` |
| 实时状态 | `bambu_status` |
| 打印前检查（拿 preview_id） | `bambu_preflight_print` |
| 起打 / 暂停 / 继续 / 停止 | `bambu_print` / `bambu_pause` / `bambu_resume` / `bambu_stop`（都要 `confirm=true`） |
| 引擎全部能力（相机、历史、AMS…） | `bambu_engine_tools` → `bambu_engine_call` |

## 机型要点

- **X2D（`x2d`）**：双喷嘴，默认预设 `Bambu Lab X2D 0.4 nozzle`；默认耗材 `Bambu PLA Basic @BBL X2D 0.4 nozzle`。多色/多耗材时 `filaments` 按槽位顺序传（第 1 项=槽 1）。AMS 槽位编码 `0=A1 … 15=D4`。
- **A1（`a1`）**：单喷嘴，默认预设 `Bambu Lab A1 0.4 nozzle`；默认耗材 `Bambu PLA Basic @BBL A1`。
- 用户没指定打印机时用 `bambu_printers` 的 `default`（配置里是 `x2d`）；用户说"用 A1 打"就传 `printer="a1"`。
- 模型尺寸明显超过机型打印范围时提醒用户（X2D 256×256×260mm，A1 256×256×256mm）。

## 边界（照实说，别硬撑）

- 本服务只切片 + 经拓竹云派发；**不做**模型修复、支撑优化、自动排版评审（`arrange` 只是自动排盘）。
- 云模式下暂停/继续/停止依赖引擎的签名设置，引擎版本或 Studio 版本不匹配时可能失败——把报错原文告诉用户，并建议直接用 Bambu Handy 或 Studio 操作。
- 耗材是否真的装在打印机上、热床是否清空，工具无法确认；起打前提醒用户自己看一眼热床和 AMS。
