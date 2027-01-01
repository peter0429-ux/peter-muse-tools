"""常驻引擎的异常路径。所有子进程都是本地 Python 测试桩。"""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from bambu_muse import cloud, protocol


class EngineLifecycleTests(unittest.TestCase):
    def test_invalid_result_is_not_a_success(self):
        code = """
import json, sys
for line in sys.stdin:
    req = json.loads(line)
    if 'id' in req:
        result = {} if req['method'] == 'initialize' else None
        print(json.dumps({'id': req['id'], 'result': result}), flush=True)
"""
        with protocol.StdioMcpTool([sys.executable, "-c", code], connect_timeout=5) as tool:
            with self.assertRaisesRegex(protocol.EngineUnavailable, "result"):
                tool.call_tool("print_file", {}, timeout=5)

    def test_initialize_failure_reaps_child_and_readers(self):
        # 两个测试桩都会继续等输入，必须由客户端主动关管道、回收子进程。
        for response, error in [(None, protocol.EngineTimeout),
                                ({"id": 1, "error": {"message": "busy"}}, RuntimeError)]:
            with self.subTest(response=response):
                code = "import sys; sys.stdin.readline(); "
                if response:
                    code += f"print({json.dumps(response)!r}, flush=True); "
                code += "sys.stdin.read()"
                tool = protocol.StdioMcpTool([sys.executable, "-c", code],
                                             connect_timeout=5 if response else 0.1)
                self.addCleanup(tool._session.close)
                with self.assertRaises(error):
                    with tool:
                        self.fail("初始化失败不应进入会话")
                self.assertFalse(tool.alive)
                self.assertFalse(tool._session._t_out.is_alive())
                self.assertFalse(tool._session._t_err.is_alive())

    def test_server_request_cannot_replace_reply(self):
        # 服务端和客户端的请求编号可能重合。通知与服务端请求都不能当成响应。
        code = """
import json, sys
req = json.loads(sys.stdin.readline())
print(json.dumps({"id": req["id"], "method": "ping"}))
print(json.dumps({"method": "notifications/message"}))
print(json.dumps({"id": req["id"], "result": {"serverInfo": {"name": "ok"}}}), flush=True)
sys.stdin.read()
"""
        with protocol.StdioMcpTool([sys.executable, "-c", code], connect_timeout=5) as tool:
            self.assertEqual(tool.server_info, {"name": "ok"})

    def test_broken_pipe_discards_session_without_retry(self):
        with tempfile.TemporaryDirectory() as home, mock.patch.dict(os.environ, {"BAMBU_MUSE_HOME": home}):
            engine = cloud.Engine({"engine": {"node": sys.executable, "dir": str(Path(__file__).resolve().parent),
                                               "entry": "fake_engine.py"}})
            try:
                engine.list_tools()
                session = cloud._SESSION
                stream = session._session.proc.stdin
                with mock.patch.object(stream, "write", side_effect=BrokenPipeError) as write:
                    with self.assertRaises(cloud.EngineError):
                        engine.call("print_file", {"file": "test.3mf", "preview_id": "fake"})
                    write.assert_called_once()
                self.assertIsNone(cloud._SESSION)
                self.assertFalse(session.alive)
                self.assertTrue(engine.list_tools())
            finally:
                cloud.close_engine()

    def test_log_full_does_not_stop_stderr_reader(self):
        broken = mock.Mock()
        broken.flush.side_effect = OSError("disk full")
        code = "import sys; print('first', file=sys.stderr); print('last', file=sys.stderr)"
        with tempfile.TemporaryDirectory() as home, mock.patch.object(protocol, "open", return_value=broken, create=True):
            session = protocol._StdioSession([sys.executable, "-c", code], stderr_log=Path(home) / "log")
            try:
                session.proc.wait(timeout=5)
                session._t_err.join(timeout=5)
                self.assertIn("last", session.stderr_tail())
                broken.close.assert_called_once()
            finally:
                session.close()
