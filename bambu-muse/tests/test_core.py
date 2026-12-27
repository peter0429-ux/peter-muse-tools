"""bambu-muse 自带测试（不需要真打印机 / 真 Studio / 真网络）。

运行：python -m unittest discover -s tests -v
"""
import base64
import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from bambu_muse import cloud, config as C, mcpserver, protocol  # noqa: E402
from bambu_muse.presets import PresetError, PresetLibrary, pick  # noqa: E402

FAKE_ENGINE = str(Path(__file__).resolve().parent / "fake_engine.py")


def make_profiles(root: Path) -> Path:
    bbl = root / "profiles" / "BBL"
    for kind in ("machine", "process", "filament"):
        (bbl / kind).mkdir(parents=True)
    w = lambda kind, name, obj: (bbl / kind / name).write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")  # noqa: E731
    w("machine", "base.json", {"name": "base", "type": "machine", "instantiation": False,
                                "nozzle_diameter": ["0.2"], "printer_model": "X"})
    w("machine", "tmpl.json", {"name": "X 0.4 nozzle template start", "instantiation": False,
                                "machine_start_gcode": "G28\nM104 S200"})
    w("machine", "leaf.json", {"name": "X 0.4 nozzle", "type": "machine", "inherits": "base",
                                "include": ["X 0.4 nozzle template start"], "instantiation": True,
                                "nozzle_diameter": ["0.4"], "printer_model": "X"})
    w("process", "fdm_process_single_0.20.json", {"name": "fdm_process_single_0.20", "instantiation": False,
                                                   "layer_height": "0.2", "wall_loops": "2"})
    w("process", "std.json", {"name": "0.20mm Standard @BBL X", "inherits": "fdm_process_single_0.20",
                               "instantiation": True, "wall_loops": "3"})
    w("filament", "pla_base.json", {"name": "PLA @base", "instantiation": False, "filament_type": ["PLA"],
                                     "nozzle_temperature": ["210", "210"]})
    w("filament", "pla_x.json", {"name": "PLA @BBL X", "inherits": "PLA @base", "instantiation": True,
                                  "nozzle_temperature": ["220", "220"]})
    return bbl


class PresetTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.lib = PresetLibrary(make_profiles(Path(self.tmp.name)))

    def tearDown(self):
        self.tmp.cleanup()

    def test_flatten_machine(self):
        m = self.lib.resolve("machine", "X 0.4 nozzle")
        self.assertEqual(m["nozzle_diameter"], ["0.4"])
        self.assertEqual(m["printer_model"], "X")
        self.assertIn("G28", m["machine_start_gcode"])
        self.assertNotIn("inherits", m)

    def test_flatten_process_and_filament(self):
        p = self.lib.resolve("process", "0.20mm Standard @BBL X")
        self.assertEqual(p["layer_height"], "0.2")
        self.assertEqual(p["wall_loops"], "3")
        f = self.lib.resolve("filament", "PLA @BBL X")
        self.assertEqual(f["filament_type"], ["PLA"])
        self.assertEqual(f["nozzle_temperature"], ["220", "220"])

    def test_list_hides_bases_and_templates(self):
        self.assertEqual(self.lib.list("machine"), ["X 0.4 nozzle"])
        self.assertEqual(self.lib.list("process"), ["0.20mm Standard @BBL X"])
        self.assertEqual(self.lib.list("filament"), ["PLA @BBL X"])
        self.assertEqual(self.lib.list("process", "0.20"), ["0.20mm Standard @BBL X"])

    def test_missing_raises_with_suggestion(self):
        with self.assertRaises(PresetError) as ctx:
            self.lib.resolve("process", "0.28 standard")
        self.assertIn("0.20mm Standard @BBL X", str(ctx.exception))

    def test_pick_case_insensitive(self):
        self.assertEqual(pick(["A", "b"], "B"), "b")
        self.assertIsNone(pick(["A"], "c"))


class ProtocolEngineTests(unittest.TestCase):
    def test_stdio_protocol(self):
        with protocol.StdioMcpTool([sys.executable, FAKE_ENGINE]) as t:
            tools = t.list_tools()
            self.assertEqual({x["name"] for x in tools}, {"get_status", "preflight_print", "print_file", "pause_print", "camera_snapshot"})
            res = t.call_tool("get_status", {"printer": "x2d"})
            self.assertEqual(res["structuredContent"]["state"], "IDLE")

    def test_engine_facade(self):
        cfg = C.load_config(ROOT / "tests" / "_nonexistent.json") if False else None
        with tempfile.TemporaryDirectory() as home:
            os.environ["BAMBU_MUSE_HOME"] = home
            try:
                cfg = C.load_config()
                cfg["engine"].update({"dir": str(Path(FAKE_ENGINE).parent), "entry": "fake_engine.py", "node": sys.executable})
                eng = cloud.Engine(cfg)
                tools = eng.list_tools()
                self.assertTrue(any(t["name"] == "print_file" for t in tools))
                raw = eng.call("print_file", {"preview_id": "p1"})
                n = cloud.normalize_call(raw)
                self.assertTrue(n["ok"])
                self.assertEqual(n["structured"]["print_outcome"], "started")
            finally:
                os.environ.pop("BAMBU_MUSE_HOME", None)


class McpHttpTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.home = tempfile.TemporaryDirectory()
        os.environ["BAMBU_MUSE_HOME"] = cls.home.name
        cfg = C.load_config()
        cfg["studio"]["bin"] = str(Path(cls.home.name) / "no-such-bambu-studio")
        cfg["engine"].update({"dir": str(Path(FAKE_ENGINE).parent), "entry": "fake_engine.py", "node": sys.executable})
        C.config_path().write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
        cls.cfg = cfg
        cls.token = cfg["server"]["token"]
        cls.srv = mcpserver.make_server(cfg, "127.0.0.1", 0, quiet=True)
        cls.base = f"http://127.0.0.1:{cls.srv.server_address[1]}"
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()
        os.environ.pop("BAMBU_MUSE_HOME", None)
        cls.home.cleanup()

    def post(self, method, params=None, rid=1, token=None, notify=False):
        body = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            body["params"] = params
        if not notify:
            body["id"] = rid
        headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
        if token is not None:
            headers["Authorization"] = "Bearer " + token
        req = urllib.request.Request(self.base + "/mcp", data=json.dumps(body).encode(), method="POST", headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                raw = r.read().decode()
                return r.status, (json.loads(raw) if raw else None)
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode()

    def call(self, name, args=None, token=None):
        code, resp = self.post("tools/call", {"name": name, "arguments": args or {}}, rid=9,
                               token=self.token if token is None else token)
        self.assertEqual(code, 200)
        res = resp["result"]
        text = "".join(c.get("text", "") for c in res.get("content", []) if c.get("type") == "text")
        return res.get("isError"), text, res

    def test_auth_and_health(self):
        with urllib.request.urlopen(self.base + "/healthz", timeout=10) as r:
            self.assertEqual(r.status, 200)
        self.assertEqual(self.post("tools/list", {})[0], 401)
        self.assertEqual(self.post("tools/list", {}, token="wrong")[0], 401)
        self.assertEqual(self.post("tools/list", {}, token=self.token)[0], 200)

    def test_initialize_and_list(self):
        code, resp = self.post("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                              "clientInfo": {"name": "t", "version": "1"}}, token=self.token)
        self.assertEqual(code, 200)
        self.assertEqual(resp["result"]["protocolVersion"], "2025-06-18")
        self.assertEqual(resp["result"]["serverInfo"]["name"], "bambu-muse")
        code, resp = self.post("tools/list", {}, token=self.token)
        names = {t["name"] for t in resp["result"]["tools"]}
        self.assertTrue({"bambu_slice", "bambu_print", "bambu_status", "bambu_doctor", "bambu_engine_call"} <= names)
        self.assertEqual(self.post("notifications/initialized", {}, token=self.token, notify=True)[0], 202)

    def test_doctor_reports_missing_studio(self):
        err, text, _ = self.call("bambu_doctor")
        self.assertFalse(err)
        rep = json.loads(text)
        self.assertFalse(rep["ok"])
        self.assertTrue(any(c["name"] == "studio" and not c["ok"] for c in rep["checks"]))

    def test_engine_passthrough_and_confirm_guards(self):
        err, text, _ = self.call("bambu_status", {"printer": "x2d"})
        self.assertFalse(err)
        self.assertIn("IDLE", text)

        err, text, _ = self.call("bambu_print", {"preview_id": "p1"})
        self.assertTrue(err)
        self.assertIn("confirm=true", text)

        err, text, res = self.call("bambu_print", {"preview_id": "p1", "confirm": True})
        self.assertFalse(err)
        self.assertEqual(json.loads(text)["structured"]["print_outcome"], "started")
        self.assertEqual(json.loads(text)["structured"]["echo"]["preview_id"], "p1")

        err, text, _ = self.call("bambu_engine_call", {"tool": "print_file", "arguments": {"preview_id": "p1"}})
        self.assertTrue(err)
        err, text, _ = self.call("bambu_engine_call", {"tool": "print_file", "arguments": {"preview_id": "p1"}, "confirm": True})
        self.assertFalse(err)

        # 带图片的内容原样透传
        err, text, res = self.call("bambu_engine_call", {"tool": "camera_snapshot", "arguments": {}})
        self.assertFalse(err)
        self.assertTrue(any(c.get("type") == "image" for c in res["content"]))
        self.assertEqual(res["content"][0]["text"], "snapshot")

    def test_upload_model(self):
        raw = b"solid x\nendsolid x\n"
        payload = base64.b64encode(raw).decode()
        err, text, _ = self.call("bambu_upload_model", {"filename": "cube.stl", "content_base64": payload})
        self.assertFalse(err)
        info = json.loads(text)
        self.assertTrue(Path(info["path"]).is_file())
        self.assertEqual(info["bytes"], len(raw))
        err, text, _ = self.call("bambu_upload_model", {"filename": "evil.exe", "content_base64": payload})
        self.assertTrue(err)


if __name__ == "__main__":
    unittest.main()
