"""bambu-muse — 给 Muse 用的拓竹 3D 打印工具（切片 + 云打印派发）。

部署在装了 Bambu Studio 的 Linux 云电脑上：
  * 模型：搜索 MakerWorld，选择打印配置并下载 3MF 工程
  * 切片：调用本机 bambu-studio 命令行（headless，必要时 xvfb-run）
  * 派发 / 起打 / 状态：通过 bambu-cloud-mcp 引擎走拓竹云（打印机保持云模式，Handy 照常可用）
  * 对外：一个带 Bearer Token 的 Streamable HTTP MCP 端点，Muse 远程就能调
"""

__version__ = "0.7.0"
