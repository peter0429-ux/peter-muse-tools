"""极简 MCP stdio 客户端：拉起下游 MCP 服务（bambu-cloud-mcp），按行 JSON-RPC 通信。

MCP 的 stdio 传输是“一行一个 JSON 消息”（换行分隔，不是 LSP 的 Content-Length 头）。
"""
from __future__ import annotations

import json
import queue
import subprocess
import threading
import time
from contextlib import suppress
from pathlib import Path

from . import __version__


class EngineUnavailable(RuntimeError):
    pass


class EngineTimeout(RuntimeError):
    pass


class _StdioSession:
    def __init__(self, cmd: list[str], cwd: str | None = None, env: dict | None = None,
                 stderr_log: Path | None = None):
        self.cmd = cmd
        self._stderr_log = stderr_log
        self._q: "queue.Queue[dict | None]" = queue.Queue()
        self._next_id = 0
        self._err_tail: list[str] = []
        try:
            self.proc = subprocess.Popen(
                cmd, cwd=cwd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace", bufsize=1)
        except OSError as exc:
            raise EngineUnavailable(f"无法启动下游进程：{exc}") from exc
        self._t_out = threading.Thread(target=self._pump_stdout, daemon=True)
        self._t_err = threading.Thread(target=self._pump_stderr, daemon=True)
        self._t_out.start()
        self._t_err.start()

    def _pump_stdout(self) -> None:
        try:
            for line in self.proc.stdout:  # type: ignore[union-attr]
                line = line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    continue
                # 常驻时也持续消费通知，避免在空闲期积压。服务端请求的 id 可与我方重复。
                if isinstance(msg, dict) and "id" in msg and "method" not in msg:
                    self._q.put(msg)
        finally:
            self._q.put(None)
            self.proc.stdout.close()

    def _pump_stderr(self) -> None:
        fh = None
        if self._stderr_log:
            try:
                self._stderr_log.parent.mkdir(parents=True, exist_ok=True)
                fh = open(self._stderr_log, "a", encoding="utf-8")
            except OSError:
                fh = None
        try:
            for line in self.proc.stderr:  # type: ignore[union-attr]
                self._err_tail.append(line.rstrip()[:400])
                del self._err_tail[:-20]
                if fh:
                    try:
                        fh.write(line)
                        fh.flush()
                    except OSError:
                        # 日志盘满后仍须读完 stderr，防止子进程写满管道而卡死。
                        with suppress(OSError):
                            fh.close()
                        fh = None
        finally:
            self.proc.stderr.close()
            if fh:
                with suppress(OSError):
                    fh.close()

    def _send(self, obj: dict) -> None:
        if self.proc.poll() is not None:
            raise EngineUnavailable(f"下游进程已退出（code {self.proc.returncode}）：{self.stderr_tail()}")
        assert self.proc.stdin is not None
        line = json.dumps(obj, ensure_ascii=False) + "\n"
        try:
            self.proc.stdin.write(line)
            self.proc.stdin.flush()
        except (OSError, ValueError) as exc:
            raise EngineUnavailable(f"写入下游进程失败：{exc}") from exc

    def request(self, method: str, params: dict | None = None, timeout: float = 60) -> dict:
        self._next_id += 1
        rid = self._next_id
        self._send({"jsonrpc": "2.0", "id": rid, "method": method, "params": params or {}})
        deadline = time.monotonic() + timeout
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                raise EngineTimeout(f"等待下游响应超时（{method}，{timeout}s）")
            try:
                msg = self._q.get(timeout=left)
            except queue.Empty:
                raise EngineTimeout(f"等待下游响应超时（{method}，{timeout}s）") from None
            if msg is None:
                raise EngineUnavailable(f"下游进程提前退出：{self.stderr_tail()}")
            if msg.get("id") == rid:
                if "error" in msg:
                    err = msg["error"]
                    detail = err.get("message") if isinstance(err, dict) else err
                    raise RuntimeError(f"下游返回错误（{method}）：{detail or err}")
                # initialize、tools/list 和 tools/call 均需返回对象，缺少 result 不能视作成功。
                if not isinstance(msg.get("result"), dict):
                    raise EngineUnavailable(f"下游响应格式错误（{method}）：缺少有效的 result 对象")
                return msg["result"]

    def notify(self, method: str, params: dict | None = None) -> None:
        self._send({"jsonrpc": "2.0", "method": method, "params": params or {}})

    def stderr_tail(self) -> str:
        return " | ".join(self._err_tail[-4:])

    def close(self) -> None:
        try:
            if self.proc.stdin:
                self.proc.stdin.close()
        except Exception:  # noqa: BLE001
            pass
        try:
            self.proc.wait(timeout=2)
        except Exception:  # noqa: BLE001
            try:
                self.proc.kill()
                self.proc.wait(timeout=2)
            except Exception:  # noqa: BLE001
                pass
        # 由读取线程关闭各自的流。孙进程若继承了管道，主线程也不会无限等待读锁。
        for reader in (self._t_out, self._t_err):
            reader.join(timeout=1)


class StdioMcpTool:
    """初始化一次，可串行调用多个方法，退出时回收子进程。"""

    PROTOCOL = "2025-06-18"

    def __init__(self, cmd: list[str], cwd: str | None = None, env: dict | None = None,
                 stderr_log: Path | None = None, connect_timeout: float = 30):
        self._session = _StdioSession(cmd, cwd=cwd, env=env, stderr_log=stderr_log)
        self._connect_timeout = connect_timeout

    def __enter__(self) -> "StdioMcpTool":
        try:
            res = self._session.request("initialize", {
                "protocolVersion": self.PROTOCOL,
                "capabilities": {},
                "clientInfo": {"name": "bambu-muse", "version": __version__},
            }, timeout=self._connect_timeout)
            self.server_info = res.get("serverInfo") or {}
            self._session.notify("notifications/initialized", {})
            return self
        except BaseException:
            # __enter__ 失败时不会调用 __exit__，此时会话也还没有交给 cloud 缓存。
            self._session.close()
            raise

    def __exit__(self, *exc) -> None:
        self._session.close()

    @property
    def alive(self) -> bool:
        """下游子进程是否还活着（长连接复用前检查）。"""
        return self._session.proc.poll() is None

    def list_tools(self, timeout: float = 30) -> list[dict]:
        res = self._session.request("tools/list", {}, timeout=timeout)
        return res.get("tools") or []

    def call_tool(self, name: str, arguments: dict, timeout: float = 180) -> dict:
        return self._session.request("tools/call", {"name": name, "arguments": arguments or {}}, timeout=timeout)
