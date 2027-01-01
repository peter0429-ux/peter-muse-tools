# bambu-muse v0.7.0 升级与验证

本版从 v0.6.5 升级，新增 3 个 MakerWorld 工具，共 20 个 MCP 工具。继续使用 Python 3.10 及以上版本的标准库，旧配置可直接加载。完整部署说明见 [README.md](README.md)，Muse 的操作说明见 [SKILL.md](SKILL.md)。

## 启用 MakerWorld

1. 切换到新版本后，重启服务并刷新 Muse 工具清单。确认出现 `bambu_makerworld_search`、`bambu_makerworld_info` 和 `bambu_makerworld_download`。
2. 搜索及查询公开详情无需登录。运行 `bambu-muse makerworld search "手机支架"`，用返回的链接运行 `bambu-muse makerworld info "链接"`。搜索和纯数字编号默认走国内站，链接按域名识别站点。
3. 国内站下载需要在 `config.json` 设置 `makerworld.cn_token_file`，指向已授权的国内站访问令牌文件。国际站默认由云引擎下载，在引擎目录用 `npm run login` 完成登录。直连和授权文件格式见 [README 的下载说明](README.md#从-makerworld-下载模型)。`doctor` 只检查本地配置，不能确认登录是否有效。
4. 选择配置后可运行 `bambu-muse makerworld download 125824 --region cn --instance-id 8986 --json`。成功后检查 `model_path`、`bytes` 和 `sha256`。`needs_selection=true` 表示还没下载。下载与切片相互独立，切片前请核实机型、盘号、耗材和工艺。

## 升级前后

1. 保留现有配置、预设、任务目录和旧版本，先在新源码目录离线运行下列检查。安装脚本将命令指向源码目录，换目录部署时需要更新启动路径。
2. 确认没有正在提交的任务后再切换版本和重启服务。重启会结束常驻引擎会话，请重新预检。若从 v0.6.4 及更早版本升级，请先重新切片并核对卡片。
3. X2D 和 H2D 先对照打印机屏幕核实 `bambu_status` 的 `physical_id`、`side_label`、喷嘴流量和外挂槽位。再检查 `report.nozzle_audit`。右侧外挂 255 对应 Studio 挤出机 2，单色时项目映射应为 `["2"]`，盘级映射应为 `Manual` 和 `2`。原分配一致时可能没有 `nozzle_align` 变更。
4. 使用 `bambu_preflight_print(job_id="...")`。若切了全部盘，请从 `report.review.stats.plate_ids` 选定单盘并传 `plate`。检查预检结果后，只有用户明确同意才可调用带 `confirm=true` 的起打工具。超时、无回执、断线或 `unknown` 时先查打印机状态，切勿直接重发。

```sh
python3 -m bambu_muse --version
python3 -B -W error::ResourceWarning -m unittest discover -s tests
```

## 关键改动

| 模块 | 行为 | 测试 |
|---|---|---|
| `makerworld.py`、`makerworld_http.py` | 两站搜索、打印配置归属核对、按站点授权下载 | `test_makerworld.py` |
| `makerworld_engine.py`、`makerworld_file.py` | 国际站引擎下载、检查回执、流式校验 3MF 和原子保存 | `test_makerworld_engine.py`、`test_makerworld_file.py` |
| `__main__.py`、`mcpserver.py` | 命令行和 Muse 对话入口、选择配置、返回切片参数 | `test_makerworld_commands.py` |
| `workflow.py`、`sync.py` | 保留 0 号槽与显式外挂。在线双喷嘴核对通过并启用自动修正时写完整的手动映射。审查结束前任务为 `reviewing` | `test_workflow_alignment.py` |
| `slicer.py` | 分块复制 3MF，映射正确时跳过改写。逐盘核对最终配置。只汇总对应盘的时间和用量，缺少分盘数据时不报完整总量 | `test_artifact_audit.py` |
| `review.py`、`card.py` | 按实际 G-code 逐盘审查。Studio 2.7 缺少 `objects` 时核对同盘边界、最高 Z 和越界标志。卡片区分全盘合计与单盘缩略图 | `test_plate_review.py`、`test_stl_memory.py` |
| `mcpserver.py` | 预检与起打使用相同文件、打印机、盘号和槽位。有文件摘要时两次核对。提交前作废该任务的预检记录 | `test_print_flow.py` |
| `cloud.py`、`protocol.py` | 初始化失败、引擎超时或异常断开时回收进程。等待响应使用单调时钟，不自动重试打印 | `test_engine_lifecycle.py` |

## 验证范围

- Windows、Python 3.12.14，本地 188 项测试通过，含 38 项 MakerWorld 测试。国内站与国际站公开搜索、详情、多配置选择已联网验证。匿名下载均收到 HTTP 403 登录要求。授权下载使用模拟响应，另以本机 Bambu Studio 自带的 5 个校准工程核对了文件保存的一致性。
- 用模拟下载返回的 3MF 和切片参数，在本机 Bambu Studio 02.07.01.62 上分别使用 A1、X2D 预设离线切片。两次都识别出 9 个模型，通过盘面审查并生成了 G-code、预览图和检查卡片。验证时关闭了云引擎、打印机同步和 Wiki 查询。
- 尚未实测登录后的 3MF 下载、Linux 云电脑或真实打印。现场 `05FE_803C` 是否消失仍需确认。
- 相同本地任务和预检并发提交 12 次，只有 1 次到达模拟引擎。该保护在单一服务进程内生效。纯引擎文件和直接透传调用由下游引擎校验，不共享本地任务的提交记录。
- 性能数据见 README §9。内存测量只覆盖 3MF 盘级配置改写和 STL 悬垂审查。软件预览需要多次遍历模型，仍会保留三角面列表。
