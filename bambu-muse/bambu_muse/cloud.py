"""云打印引擎适配：把 bambu-cloud-mcp（下游 MCP 服务）包装成可调用的一层。

为什么用引擎而不是自己实现云协议：
  拓竹 2025 年起在云模式 / 普通局域网模式下要求打印控制指令带官方客户端证书签名，
  第三方直接调云 HTTP / MQTT 会被拒（403 / 84033543 mqtt message verify failed）。
  开源项目 bambu-cloud-mcp 通过加载本机 Bambu Studio 自带的网络插件（官方登录态 +
  官方签名）走通云上传 + 起打，且无需开启开发者模式、Handy 照常可用。本工具只做编排。
"""
from __future__ import annotations

import atexit
import os
import shutil
import threading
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


# 常驻下游引擎进程：preflight_print 返回的 preview_id 只存在于那个引擎进程的内存里，
# 如果每次调用都新起一个进程，bambu_preflight_print 之后单独的 bambu_print 就会丢 preview_id
# （引擎会报找不到 preview_id / 必须同一进程连着做）。所以这里复用同一个 stdio 会话。
_SESSION_LOCK = threading.RLock()
_SESSION: StdioMcpTool | None = None
_SESSION_KEY: tuple | None = None


@atexit.register
def close_engine() -> None:
    """关闭常驻引擎会话（服务退出 / 测试清理用）。"""
    global _SESSION, _SESSION_KEY
    with _SESSION_LOCK:
        if _SESSION is not None:
            try:
                _SESSION.__exit__(None, None, None)
            except Exception:  # noqa: BLE001
                pass
        _SESSION = None
        _SESSION_KEY = None


class Engine:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.ecfg = cfg.get("engine") or {}
        self.timeout = float(self.ecfg.get("timeout_s") or 240)

    def _session_key(self, cmd: list[str], edir: Path, env: dict) -> tuple:
        return (tuple(cmd), str(edir),
                str(env.get("BAMBU_STUDIO_BIN") or ""), str(env.get("BAMBU_STUDIO_RESOURCES") or ""),
                tuple(sorted((str(k), str(v)) for k, v in ((self.ecfg.get("env") or {})).items())))

    def _get_session(self, timeout: float | None = None) -> StdioMcpTool:
        """取常驻引擎会话（没有/已退出/配置变了就重新拉起）。调用方须持有 _SESSION_LOCK。"""
        global _SESSION, _SESSION_KEY
        cmd, edir, env = self._require()
        key = self._session_key(cmd, edir, env)
        if _SESSION is not None and _SESSION_KEY == key and _SESSION.alive:
            return _SESSION
        if _SESSION is not None:
            close_engine()
        try:
            stderr_log = _config.log_dir() / "engine-stderr.log"
        except OSError:
            stderr_log = None
        tool = StdioMcpTool(cmd, cwd=str(edir), env=env,
                            stderr_log=stderr_log,
                            connect_timeout=min(60.0, timeout or 60.0))
        tool.__enter__()
        _SESSION, _SESSION_KEY = tool, key
        return tool

    def _require(self) -> tuple[list[str], Path, dict]:
        st = engine_status(self.cfg)
        if not st["available"]:
            raise EngineError(f"云引擎不可用：{st['reason']}")
        edir = Path(st["dir"])
        cmd = [st["node"], st["entry"]]
        return cmd, edir, _engine_env(self.cfg)

    def list_tools(self) -> list[dict]:
        with _SESSION_LOCK:
            try:
                return self._get_session(60).list_tools(timeout=60)
            except (EngineUnavailable, EngineTimeout) as exc:
                close_engine()
                raise EngineError(f"引擎调用失败：{exc}") from exc
            except RuntimeError as exc:
                raise EngineError(str(exc)) from exc

    def call(self, name: str, arguments: dict | None = None, timeout: float | None = None) -> dict:
        """调用引擎工具。复用同一个常驻引擎进程，让 preflight→print 的 preview_id 留在同一进程里。"""
        to = float(timeout or self.timeout)
        with _SESSION_LOCK:
            try:
                return self._get_session(to).call_tool(name, arguments or {}, timeout=to)
            except (EngineUnavailable, EngineTimeout) as exc:
                close_engine()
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
