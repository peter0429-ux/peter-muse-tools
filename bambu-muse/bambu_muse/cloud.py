"""云打印引擎适配：把 bambu-cloud-mcp（下游 MCP 服务）包装成可调用的一层。

为什么用引擎而不是自己实现云协议：
  拓竹 2025 年起在云模式 / 普通局域网模式下要求打印控制指令带官方客户端证书签名，
  第三方直接调云 HTTP / MQTT 会被拒（403 / 84033543 mqtt message verify failed）。
  开源项目 bambu-cloud-mcp 通过加载本机 Bambu Studio 自带的网络插件（官方登录态 +
  官方签名）走通云上传 + 起打，且无需开启开发者模式、Handy 照常可用。本工具只做编排。
"""
from __future__ import annotations

import os
import shutil
from pathlib import Path

from . import config as _config
from .protocol import EngineTimeout, EngineUnavailable, StdioMcpTool

DANGEROUS_TOOLS = {"print_file", "pause_print", "resume_print", "stop_print", "delete_file",
                   "start_print", "start_prints", "gcode_line", "set_bed_temp"}


class EngineError(RuntimeError):
    pass


def _engine_env(cfg: dict) -> dict:
    env = dict(os.environ)
    scfg = cfg.get("studio") or {}
    if scfg.get("bin"):
        env.setdefault("BAMBU_STUDIO_BIN", str(Path(os.path.expanduser(scfg["bin"]))))
    if scfg.get("resources"):
        env.setdefault("BAMBU_STUDIO_RESOURCES", str(Path(os.path.expanduser(scfg["resources"]))))
    for k, v in ((cfg.get("engine") or {}).get("env") or {}).items():
        env[str(k)] = str(v)
    return env


def engine_status(cfg: dict) -> dict:
    ecfg = cfg.get("engine") or {}
    node = ecfg.get("node") or "node"
    node_path = shutil.which(node) or (node if Path(node).is_file() else None)
    edir = Path(os.path.expanduser(str(ecfg.get("dir") or "~/bambu-cloud-mcp")))
    entry = edir / str(ecfg.get("entry") or "dist/index.js")
    info = {
        "enabled": bool(ecfg.get("enabled", True)),
        "dir": str(edir),
        "entry": str(entry),
        "node": node_path,
        "available": False,
        "reason": "",
    }
    if not info["enabled"]:
        info["reason"] = "配置里 engine.enabled=false"
    elif not node_path:
        info["reason"] = "找不到 node（需要 Node.js 18+）"
    elif not entry.is_file():
        info["reason"] = f"找不到引擎入口 {entry}；请先运行 scripts/install_engine.sh 安装 bambu-cloud-mcp"
    else:
        info["available"] = True
    return info


class Engine:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.ecfg = cfg.get("engine") or {}
        self.timeout = float(self.ecfg.get("timeout_s") or 240)

    def _require(self) -> tuple[list[str], Path, dict]:
        st = engine_status(self.cfg)
        if not st["available"]:
            raise EngineError(f"云引擎不可用：{st['reason']}")
        edir = Path(st["dir"])
        cmd = [st["node"], st["entry"]]
        return cmd, edir, _engine_env(self.cfg)

    def _open(self, timeout: float | None = None) -> StdioMcpTool:
        cmd, edir, env = self._require()
        tool = StdioMcpTool(cmd, cwd=str(edir), env=env,
                            stderr_log=_config.log_dir() / "engine-stderr.log",
                            connect_timeout=min(60.0, timeout or 60.0))
        return tool

    def list_tools(self) -> list[dict]:
        try:
            with self._open(60) as t:
                return t.list_tools(timeout=60)
        except (EngineUnavailable, EngineTimeout) as exc:
            raise EngineError(f"引擎调用失败：{exc}") from exc

    def call(self, name: str, arguments: dict | None = None, timeout: float | None = None) -> dict:
        to = float(timeout or self.timeout)
        try:
            with self._open(to) as t:
                return t.call_tool(name, arguments or {}, timeout=to)
        except (EngineUnavailable, EngineTimeout) as exc:
            raise EngineError(f"引擎调用 {name} 失败：{exc}") from exc
        except RuntimeError as exc:
            raise EngineError(str(exc)) from exc


def normalize_call(raw: dict) -> dict:
    """把下游 tools/call 结果整理成 {ok, text, structured}。"""
    content = raw.get("content") or []
    texts = [c.get("text", "") for c in content if isinstance(c, dict) and c.get("type") == "text"]
    return {
        "ok": not bool(raw.get("isError")),
        "text": "\n".join(t for t in texts if t),
        "structured": raw.get("structuredContent"),
    }
