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
import zipfile
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from types import SimpleNamespace  # noqa: E402

from bambu_muse import card, cloud, config as C, mcpserver, preview as previews, protocol, review, slicer, sync, wiki, workflow  # noqa: E402
from bambu_muse.presets import PresetError, PresetLibrary, pick  # noqa: E402

FAKE_ENGINE = str(Path(__file__).resolve().parent / "fake_engine.py")


def _preview_from(n, text=None):
    """从引擎/工具的 preflight 结果里取 preview_id（测试辅助）。"""
    import re
    st = (n or {}).get("structured") if isinstance(n, dict) else None
    if isinstance(st, dict):
        for k in ("preview_id", "previewId"):
            if st.get(k):
                return str(st[k])
        echo = st.get("echo") if isinstance(st.get("echo"), dict) else {}
        if echo.get("preview_id"):
            return str(echo["preview_id"])
    m = re.search(r'"preview_id"\s*:\s*"([^"]+)"', str((n or {}).get("text") if isinstance(n, dict) else n) + " " + str(text or ""))
    return m.group(1) if m else ""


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


class UserPresetTests(unittest.TestCase):
    """v0.6.1：用户自建预设目录（Studio user/<uid>/filament）也进预设库，列表/反查都能用。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.bbl = make_sync_profiles(self.root)
        self.user = self.root / "user" / "123456"
        for k in ("machine", "process", "filament"):
            (self.user / k).mkdir(parents=True)
        (self.user / "filament" / "dajian.json").write_text(json.dumps({
            "name": "大简 PETG HF @Bambu Lab X2D 0.4 nozzle", "from": "User",
            "inherits": "Bambu PETG HF @BBL X2D 0.4 nozzle",
            "filament_id": "GFDJ01", "filament_vendor": ["大简"],
            "nozzle_temperature_range_low": ["220"], "nozzle_temperature_range_high": ["270"],
        }, ensure_ascii=False), encoding="utf-8")
        (self.user / "filament" / "naked.json").write_text(json.dumps({
            "name": "大简 PLA 哑光", "from": "User", "instantiation": True,
            "filament_type": ["PLA"], "filament_id": "GFDJ02", "filament_vendor": ["大简"],
        }, ensure_ascii=False), encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def test_library_indexes_user_presets_and_inherits_system(self):
        lib = PresetLibrary(self.bbl, user_dirs=[self.user])
        self.assertEqual(lib.origin("filament", "Bambu PETG HF @BBL X2D 0.4 nozzle"), "system")
        self.assertEqual(lib.origin("filament", "大简 PETG HF @Bambu Lab X2D 0.4 nozzle"), "user")
        self.assertIn("大简 PETG HF @Bambu Lab X2D 0.4 nozzle", lib.list("filament"))
        self.assertEqual(lib.list("filament", "大简"), ["大简 PETG HF @Bambu Lab X2D 0.4 nozzle", "大简 PLA 哑光"])
        cfg = lib.resolve("filament", "大简 PETG HF @Bambu Lab X2D 0.4 nozzle")
        self.assertEqual(cfg["filament_type"], ["PETG"])          # 继承自系统预设
        self.assertEqual(cfg["filament_id"], "GFDJ01")
        self.assertEqual(cfg["nozzle_temperature_range_low"], ["220"])
        # 不传 user_dirs 时只有系统预设（保持旧行为）
        lib0 = PresetLibrary(self.bbl)
        self.assertNotIn("大简 PETG HF @Bambu Lab X2D 0.4 nozzle", lib0.list("filament"))

    def test_find_user_preset_dirs_extra(self):
        from bambu_muse.presets import find_user_preset_dirs
        dirs = find_user_preset_dirs(str(self.user))
        self.assertIn(self.user.resolve(), [d.resolve() for d in dirs])
        self.assertNotIn((self.root / "nope").resolve(),
                         [d.resolve() for d in find_user_preset_dirs(str(self.root / "nope"))])

    def test_mcp_list_presets_includes_user_presets(self):
        lib = PresetLibrary(self.bbl, user_dirs=[self.user])
        studio = SimpleNamespace(cmd=["studio"], profiles_dir=self.bbl)
        cfg = {"printers": {"x2d": {"model": "X2D"}}}
        with mock.patch.object(mcpserver, "_env", return_value=(studio, lib)):
            out = mcpserver.t_list_presets(cfg, {"kind": "filament", "printer": "x2d"})
        self.assertIn("大简 PETG HF @Bambu Lab X2D 0.4 nozzle", out["presets"])
        # 没带机型后缀的用户预设也要在 user_presets 里看得到
        self.assertIn("大简 PLA 哑光", out["user_presets"])
        self.assertEqual(out["user_count"], 2)
        self.assertEqual(out["user_dirs"], [str(self.user)])
        with mock.patch.object(mcpserver, "_env", return_value=(studio, lib)):
            out2 = mcpserver.t_list_presets(cfg, {"kind": "filament", "query": "大简"})
        self.assertEqual(out2["count"], 2)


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
                cloud.close_engine()
                eng = cloud.Engine(cfg)
                tools = eng.list_tools()
                self.assertTrue(any(t["name"] == "print_file" for t in tools))
                # preview_id 只在同一个引擎进程内有效：preflight 拿到的 id 才能给 print_file 用
                pre = cloud.normalize_call(eng.call("preflight_print", {"file": "x.gcode.3mf"}))
                self.assertTrue(pre["ok"])
                pv = _preview_from(pre)
                self.assertTrue(pv)
                raw = eng.call("print_file", {"preview_id": pv, "file": "x.gcode.3mf"})
                n = cloud.normalize_call(raw)
                self.assertTrue(n["ok"])
                self.assertEqual(n["structured"]["print_outcome"], "started")
                # 不存在的 preview_id 会被引擎拒绝
                bad = cloud.normalize_call(eng.call("print_file", {"preview_id": "no-such-preview"}))
                self.assertFalse(bad["ok"])
                # 常驻会话：多次调用复用同一个引擎进程（pid 不变）
                p1 = eng.call("get_status", {"format": "json"})["structuredContent"]["pid"]
                p2 = eng.call("get_status", {"format": "json"})["structuredContent"]["pid"]
                self.assertEqual(p1, p2)
            finally:
                cloud.close_engine()
                os.environ.pop("BAMBU_MUSE_HOME", None)


class McpHttpTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.home = tempfile.TemporaryDirectory()
        os.environ["BAMBU_MUSE_HOME"] = cls.home.name
        cfg = C.load_config()
        cfg["studio"]["bin"] = str(Path(cls.home.name) / "no-such-bambu-studio")
        cfg["engine"].update({"dir": str(Path(FAKE_ENGINE).parent), "entry": "fake_engine.py", "node": sys.executable})
        cfg["wiki"]["enabled"] = False          # 单测不联网
        cfg["printer_sync"]["enabled"] = False
        cfg["jobs_dir"] = str(Path(cls.home.name) / "jobs")
        C.config_path().write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
        cls.cfg = cfg
        cls.token = cfg["server"]["token"]
        cls.srv = mcpserver.make_server(cfg, "127.0.0.1", 0, quiet=True)
        cls.base = f"http://127.0.0.1:{cls.srv.server_address[1]}"
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cloud.close_engine()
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
        # Windows 上 urllib 复用本地 HTTP/1.1 连接时偶发 WinError 10053；测试逐请求独立连接。
        headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream",
                   "Connection": "close"}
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
        self.assertTrue({"bambu_slice", "bambu_print", "bambu_status", "bambu_doctor", "bambu_engine_call",
                         "bambu_wiki_search", "bambu_wiki_read", "bambu_makerworld_search",
                         "bambu_makerworld_info", "bambu_makerworld_download"} <= names)
        self.assertEqual(len(names), 20)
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

        # 先用 preflight 拿 preview_id（同一常驻引擎进程内有效）
        err, text, res = self.call("bambu_preflight_print", {"file": "x.gcode.3mf"})
        self.assertFalse(err)
        pv = _preview_from(res.get("structuredContent"), text)
        self.assertTrue(pv)

        err, text, _ = self.call("bambu_print", {"preview_id": pv})
        self.assertTrue(err)
        self.assertIn("confirm=true", text)

        err, text, res = self.call("bambu_print", {"preview_id": pv, "file": "x.gcode.3mf", "confirm": True})
        self.assertFalse(err)
        self.assertEqual(json.loads(text)["structured"]["print_outcome"], "started")
        self.assertEqual(json.loads(text)["structured"]["echo"]["preview_id"], pv)

        # preview_id 已被消费 / 不存在 → 引擎报错，工具给出友好提示
        err, text, _ = self.call("bambu_print", {"preview_id": pv, "file": "x.gcode.3mf", "confirm": True})
        self.assertTrue(err)
        self.assertIn("bambu_preflight_print", text)

        # 缺少 preview_id 且没给 job_id/arguments → 明确报错
        err, text, _ = self.call("bambu_print", {"confirm": True})
        self.assertTrue(err)
        self.assertIn("preview_id", text)

        # bambu_engine_call 透传：同样要先 preflight（print_file 是危险工具，需要 confirm）
        err, text, res = self.call("bambu_preflight_print", {"file": "y.gcode.3mf"})
        self.assertFalse(err)
        pv2 = _preview_from(res.get("structuredContent"), text)
        self.assertTrue(pv2)
        err, text, _ = self.call("bambu_engine_call", {"tool": "print_file", "arguments": {"preview_id": pv2, "file": "y.gcode.3mf"}})
        self.assertTrue(err)
        self.assertIn("confirm=true", text)
        err, text, _ = self.call("bambu_engine_call", {"tool": "print_file", "arguments": {"preview_id": pv2, "file": "y.gcode.3mf"}, "confirm": True})
        self.assertFalse(err)
        self.assertEqual(json.loads(text)["structured"]["print_outcome"], "started")

        # 带图片的内容原样透传
        err, text, res = self.call("bambu_engine_call", {"tool": "camera_snapshot", "arguments": {}})
        self.assertFalse(err)
        self.assertTrue(any(c.get("type") == "image" for c in res["content"]))
        self.assertEqual(res["content"][0]["text"], "snapshot")

    def test_status_spools_and_external_preflight_mapping(self):
        # 1) bambu_status 解析出 AMS + 外挂料盘（vir_slot）
        status = {
            "gcode_state": "IDLE",
            "ams": {"ams": [{"id": "0", "tray": [
                {"id": "0", "tray_type": "PLA", "tray_color": "00AE42FF", "remain": 87, "tray_info_idx": "GFA00"},
                {"id": "1", "tray_type": "", "tray_color": "00000000"}]}]},
            "vir_slot": [{"id": "254", "tray_type": "PETG", "tray_sub_brands": "PETG HF", "tray_color": "000000FF",
                          "nozzle_temp_min": 220, "nozzle_temp_max": 270, "tray_info_idx": "GFG02"}],
            "device": {"nozzle": {"info": [{"id": 0, "diameter": 0.4}, {"id": 1, "diameter": 0.4}]}},
        }
        with mock.patch.dict(os.environ, {"FAKE_ENGINE_STATUS_JSON": json.dumps(status)}):
            # 常驻引擎进程在启动时继承环境变量：切换假状态前先重启会话
            cloud.close_engine()
            try:
                err, text, res = self.call("bambu_status", {"printer": "x2d"})
            finally:
                cloud.close_engine()
        self.assertFalse(err)
        out = res["structuredContent"]
        sp = out["spools"]
        self.assertEqual(sp["state"], "IDLE")
        self.assertEqual([(t["slot"], t["label"], t["material"]) for t in sp["ams"]], [(0, "A1", "PLA")])
        self.assertEqual([(e["slot"], e["label"], e["material"], e["subtype"]) for e in sp["external"]],
                         [(254, "外挂料盘（左）", "PETG", "PETG HF")])
        self.assertEqual((sp["external"][0]["temp_min"], sp["external"][0]["temp_max"]), (220, 270))
        self.assertEqual(sp["ams"][0]["filament_id"], "GFA00")
        self.assertEqual(sp["external"][0]["filament_id"], "GFG02")
        self.assertEqual([t["slot"] for t in sp["loaded"]], [0, 254])

        # 2) 外挂料盘的 job 调 preflight：自动带 ams_mapping（引擎 ams_slot 不接受 254）
        jdir = Path(self.cfg["jobs_dir"]) / "job-ext"
        jdir.mkdir(parents=True, exist_ok=True)
        (jdir / "m.gcode.3mf").write_bytes(b"fake slice")
        (jdir / "job.json").write_text(json.dumps({
            "job_id": "job-ext", "status": "sliced", "printer": "x2d",
            "artifacts": {"gcode_3mf": "m.gcode.3mf"},
            "settings": {"filament_presets": ["Bambu PETG Basic @BBL X2D 0.4 nozzle"]},
            "report": {"ams_mapping": {"1": 254}},
        }), encoding="utf-8")
        err, text, res = self.call("bambu_preflight_print", {"job_id": "job-ext"})
        self.assertFalse(err)
        body = json.loads(text)
        echo = body["structured"]["echo"]
        self.assertEqual(echo.get("ams_mapping"), {"1": 254})
        self.assertNotIn("ams_slot", echo)
        # preview_id 记到 job.json，后续 bambu_print 只传 job_id 也能复用
        job_ext = json.loads((jdir / "job.json").read_text(encoding="utf-8"))
        self.assertEqual(job_ext["print"]["preflight"]["preview_id"], body["preview_id"])
        self.assertEqual(job_ext["print"]["preflight"]["ams_mapping"], {"1": 254})
        pv_ext = body["preview_id"]

        # 显式 preview_id + job_id：仍必须自动补上 print_file 必填的 file（v0.6.3 回归）
        err, text, res = self.call("bambu_preflight_print", {"job_id": "job-ext"})
        self.assertFalse(err)
        pv_explicit = json.loads(text)["preview_id"]
        err, text, _ = self.call("bambu_print", {
            "job_id": "job-ext", "preview_id": pv_explicit,
            "ams_mapping": {"1": 254}, "confirm": True,
        })
        self.assertFalse(err, text)
        echo = json.loads(text)["structured"]["echo"]
        self.assertEqual(echo["file"], str(jdir / "m.gcode.3mf"))
        self.assertEqual(echo["preview_id"], pv_explicit)
        self.assertEqual(echo["ams_mapping"], {"1": 254})

        # 3) 普通 AMS 单槽 job 仍走 ams_slot
        jdir2 = Path(self.cfg["jobs_dir"]) / "job-ams"
        jdir2.mkdir(parents=True, exist_ok=True)
        (jdir2 / "m.gcode.3mf").write_bytes(b"fake slice")
        (jdir2 / "job.json").write_text(json.dumps({
            "job_id": "job-ams", "status": "sliced", "printer": "x2d",
            "artifacts": {"gcode_3mf": "m.gcode.3mf"},
            "settings": {"filament_presets": ["Bambu PLA Basic @BBL X2D 0.4 nozzle"]},
            "report": {"ams_mapping": {"1": 0}},
        }), encoding="utf-8")
        err, text, res = self.call("bambu_preflight_print", {"job_id": "job-ams"})
        self.assertFalse(err)
        body = json.loads(text)
        echo = body["structured"]["echo"]
        self.assertEqual(echo.get("ams_slot"), 0)
        self.assertNotIn("ams_mapping", echo)

        # 4) bambu_print 只给 job_id：复用该任务上次 preflight 的 preview_id 与槽位映射
        err, text, _ = self.call("bambu_preflight_print", {"job_id": "job-ext"})
        self.assertFalse(err)
        pv_ext = json.loads(text)["preview_id"]
        err, text, _ = self.call("bambu_print", {"job_id": "job-ext"})
        self.assertTrue(err)
        self.assertIn("confirm=true", text)
        err, text, _ = self.call("bambu_print", {"job_id": "job-ext", "confirm": True})
        self.assertFalse(err)
        b = json.loads(text)
        self.assertEqual(b["structured"]["print_outcome"], "started")
        self.assertEqual(b["structured"]["echo"]["preview_id"], pv_ext)
        self.assertEqual(b["structured"]["echo"]["ams_mapping"], {"1": 254})
        self.assertEqual(b["structured"]["echo"]["file"], str(jdir / "m.gcode.3mf"))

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



# --------------------------------------------------------------------------- #
# 0.2.0 新增：打印机同步、切片审查、检查卡、Wiki
# --------------------------------------------------------------------------- #

SAMPLE_STATUS = {
    "gcode_state": "IDLE",
    "ams": {"ams": [
        {"id": "0", "tray": [
            {"id": "0", "tray_type": "PLA", "tray_sub_brands": "PLA Basic", "tray_color": "00AE42FF", "remain": 87},
            {"id": "1", "tray_type": "", "tray_color": "00000000", "remain": -1}]},
        {"id": "1", "tray": [
            {"id": "2", "tray_type": "PETG", "tray_sub_brands": "PETG HF", "tray_color": "FFFFFFFF", "remain": 5,
             "nozzle_temp_min": 230, "nozzle_temp_max": 260},
            {"id": "3", "tray_type": "", "tray_color": "00000000", "remain": -1}]},
    ]},
    "device": {"nozzle": {"info": [{"id": 0, "diameter": 0.4}, {"id": 1, "diameter": 0.4}]}},
}


EXTERNAL_PETG_STATUS = {
    "gcode_state": "IDLE",
    "ams": {"ams": [{"id": "0", "tray": [{"id": "0", "tray_type": "", "tray_color": "00000000", "remain": -1}]}]},
    "vir_slot": [{"id": "254", "tray_type": "PETG", "tray_sub_brands": "PETG HF", "tray_color": "000000FF",
                  "nozzle_temp_min": 230, "nozzle_temp_max": 260}],
    "device": {"nozzle": {"info": [{"id": 0, "diameter": 0.4}, {"id": 1, "diameter": 0.4}]}},
}


def make_sync_profiles(root: Path) -> Path:
    bbl = root / "profiles" / "BBL"
    for kind in ("machine", "process", "filament"):
        (bbl / kind).mkdir(parents=True, exist_ok=True)

    def fil(name, ftype, low=None, high=None, fid=None):
        fn = name.replace(" ", "_").replace("@", "at").replace(".", "_") + ".json"
        data = {"name": name, "type": "filament", "instantiation": True, "filament_type": [ftype]}
        if low is not None:
            data["nozzle_temperature_range_low"] = [str(low)]
        if high is not None:
            data["nozzle_temperature_range_high"] = [str(high)]
        if fid is not None:
            data["filament_id"] = fid
        (bbl / "filament" / fn).write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    fil("Bambu PLA Basic @BBL X2D 0.4 nozzle", "PLA", fid="GFA00")
    fil("Bambu PETG Basic @BBL X2D 0.4 nozzle", "PETG", fid="GFG00")
    fil("Bambu PETG Basic @BBL X2D 0.2 nozzle", "PETG", fid="GFG00")
    fil("Bambu PETG HF @BBL X2D 0.4 nozzle", "PETG", 230, 260, fid="GFG02")
    fil("Generic PETG @BBL X2D 0.4 nozzle", "PETG", fid="GFG99")
    fil("Aliz PETG HF @Bambu Lab X2D 0.4 nozzle", "PETG", 220, 270, fid="GFG02")   # 用户自建预设（@Bambu Lab 后缀）
    fil("Bambu PETG Basic @BBL A1", "PETG", fid="GFG00")
    fil("Bambu PLA Basic @BBL A1", "PLA", fid="GFA00")
    return bbl


class SyncTests(unittest.TestCase):
    def test_parse_status(self):
        snap = sync.parse_status(SAMPLE_STATUS, printer_key="x2d", engine_printer="x2d")
        self.assertTrue(snap["ok"])
        self.assertEqual(snap["state_text"], "空闲")
        self.assertEqual(snap["nozzles"], [0.4, 0.4])
        loaded = [(t["slot"], t["label"], t["material"], t["color"], t["remain"]) for t in snap["trays"] if t["loaded"]]
        self.assertEqual(loaded, [(0, "A1", "PLA", "#00AE42", 87), (6, "B3", "PETG", "#FFFFFF", 5)])

    def test_compare_ok_autoselects_slot(self):
        snap = sync.parse_status(SAMPLE_STATUS)
        comp = sync.compare(snap, fil_names=["Bambu PLA Basic @BBL X2D 0.4 nozzle"],
                            fil_cfgs=[{"filament_type": ["PLA"]}], machine_cfg={"nozzle_diameter": ["0.4", "0.4"]})
        self.assertTrue(comp["ok"])
        self.assertEqual(comp["ams_mapping"], {"1": 0})
        ck = comp["filament_checks"][0]
        self.assertEqual(ck["slot_label"], "A1")
        self.assertTrue(ck["material_match"])
        self.assertIsNone(ck["color_match"])       # 通用预设没有默认色 → 不比较
        self.assertTrue(comp["nozzle"]["match"])

    def test_compare_missing_material_blocks(self):
        snap = sync.parse_status(SAMPLE_STATUS)
        comp = sync.compare(snap, fil_names=["ABS preset"], fil_cfgs=[{"filament_type": ["ABS"]}],
                            machine_cfg={"nozzle_diameter": ["0.4", "0.4"]})
        self.assertFalse(comp["ok"])
        self.assertEqual(comp["mismatches"][0]["kind"], "filament_missing")
        self.assertEqual(comp["ams_mapping"], {})

    def test_compare_explicit_slot_empty_or_wrong(self):
        snap = sync.parse_status(SAMPLE_STATUS)
        comp = sync.compare(snap, fil_names=["PLA"], fil_cfgs=[{"filament_type": ["PLA"]}], ams_slot=1)
        self.assertEqual(comp["mismatches"][0]["kind"], "explicit_slot_empty")
        comp = sync.compare(snap, fil_names=["PLA"], fil_cfgs=[{"filament_type": ["PLA"]}], ams_slot=6)
        self.assertEqual(comp["mismatches"][0]["kind"], "material_mismatch")

    def test_compare_color_diff_and_low_filament_are_warnings(self):
        snap = sync.parse_status(SAMPLE_STATUS)
        comp = sync.compare(snap, fil_names=["PETG"], fil_cfgs=[{"filament_type": ["PETG"], "filament_colour": ["#000000"]}],
                            machine_cfg={"nozzle_diameter": ["0.4", "0.4"]})
        self.assertTrue(comp["ok"])
        self.assertEqual(comp["ams_mapping"], {"1": 6})
        kinds = {w["kind"] for w in comp["warnings"]}
        self.assertIn("color_diff", kinds)
        self.assertIn("low_filament", kinds)
        self.assertFalse(comp["filament_checks"][0]["color_match"])

    def test_compare_nozzle_mismatch(self):
        snap = sync.parse_status(SAMPLE_STATUS)
        comp = sync.compare(snap, fil_names=["PLA"], fil_cfgs=[{"filament_type": ["PLA"]}],
                            machine_cfg={"nozzle_diameter": ["0.2"]})
        self.assertFalse(comp["ok"])
        self.assertIn("nozzle_mismatch", {m["kind"] for m in comp["mismatches"]})

    def test_compare_unavailable_is_skipped_not_failure(self):
        comp = sync.compare({"ok": False, "reason": "离线"}, fil_names=["PLA"],
                            fil_cfgs=[{"filament_type": ["PLA"]}], machine_cfg={"nozzle_diameter": ["0.4"]})
        self.assertFalse(comp["ok"])
        self.assertTrue(comp["skipped"])
        self.assertEqual(comp["mismatches"], [])

    def test_find_preset_for_material(self):
        with tempfile.TemporaryDirectory() as tmp:
            lib = PresetLibrary(make_sync_profiles(Path(tmp)))
            pconf = {"model": "X2D", "filament_preset": "Bambu PLA Basic @BBL X2D 0.4 nozzle"}
            self.assertEqual(sync.find_preset_for_material(lib, pconf, "PETG"),
                             "Bambu PETG Basic @BBL X2D 0.4 nozzle")
            self.assertEqual(sync.find_preset_for_material(lib, pconf, "PLA"),
                             "Bambu PLA Basic @BBL X2D 0.4 nozzle")
            self.assertIsNone(sync.find_preset_for_material(lib, pconf, "TPU"))
            a1 = {"model": "A1", "filament_preset": "Bambu PLA Basic @BBL A1"}
            self.assertEqual(sync.find_preset_for_material(lib, a1, "PETG"), "Bambu PETG Basic @BBL A1")

    def test_find_preset_by_material_and_filament_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            lib = PresetLibrary(make_sync_profiles(Path(tmp)))
            pconf = {"model": "X2D", "filament_preset": "Bambu PLA Basic @BBL X2D 0.4 nozzle"}
            # 温度不参与选预设：PETG HF 子类型下官方 PETG HF（带 Bambu 加权）优先于自建/第三方预设
            spool = {"material": "PETG", "subtype": "PETG HF", "temp_min": 220, "temp_max": 270}
            self.assertEqual(sync.find_preset_for_material(lib, pconf, "PETG", spools=[spool]),
                             "Bambu PETG HF @BBL X2D 0.4 nozzle")
            spool2 = {"material": "PETG", "subtype": "PETG HF", "temp_min": 230, "temp_max": 260}
            self.assertEqual(sync.find_preset_for_material(lib, pconf, "PETG", spools=[spool2]),
                             "Bambu PETG HF @BBL X2D 0.4 nozzle")
            # 槽位上报 filament_id=GFG02（Bambu PETG HF）→ 优先 filament_id 一致的预设
            spool3 = dict(spool2, filament_id="GFG02")
            self.assertEqual(sync.find_preset_for_material(lib, pconf, "PETG", spools=[spool3]),
                             "Bambu PETG HF @BBL X2D 0.4 nozzle")
            # 槽位上报 Generic PETG（GFG99）→ 优先 Generic PETG 预设
            spool4 = {"material": "PETG", "temp_min": 230, "temp_max": 260, "filament_id": "GFG99"}
            self.assertEqual(sync.find_preset_for_material(lib, pconf, "PETG", spools=[spool4]),
                             "Generic PETG @BBL X2D 0.4 nozzle")
            # 槽位 230–270℃（大简实测值）不影响选择，仍是官方 PETG HF（不会再因温度把 Aliz 顶上来）
            spool5 = {"material": "PETG", "subtype": "PETG HF", "temp_min": 230, "temp_max": 270}
            self.assertEqual(sync.find_preset_for_material(lib, pconf, "PETG", spools=[spool5]),
                             "Bambu PETG HF @BBL X2D 0.4 nozzle")

    def test_temp_range_is_not_checked(self):
        """温度范围不再参与核对：打印机 230–260℃、预设 220–270℃（或反过来）都不拦、不警告。"""
        snap = sync.parse_status(SAMPLE_STATUS)
        aliz = {"filament_type": ["PETG"], "nozzle_temperature_range_low": ["220"],
                "nozzle_temperature_range_high": ["270"], "filament_colour": ["#FFFFFF"]}
        comp = sync.compare(snap, fil_names=["Aliz PETG HF @Bambu Lab X2D 0.4 nozzle"], fil_cfgs=[aliz],
                            machine_cfg={"nozzle_diameter": ["0.4", "0.4"]})
        self.assertTrue(comp["ok"])
        self.assertEqual(comp["mismatches"], [])
        self.assertFalse({"temp_range_diff", "temp_range_mismatch"} & {w["kind"] for w in comp["warnings"]})
        ck = comp["filament_checks"][0]
        self.assertEqual((ck["printer_temp"], ck["preset_temp"]), ([230, 260], [220, 270]))
        self.assertNotIn("temp_match", ck)
        # 大简实测：槽位 220–270℃、预设 230–270℃ → 通过
        raw = json.loads(json.dumps(SAMPLE_STATUS))
        raw["ams"]["ams"][1]["tray"][0].update({"nozzle_temp_min": 220, "nozzle_temp_max": 270})
        snap2 = sync.parse_status(raw)
        dajian = dict(aliz, nozzle_temperature_range_low=["230"], nozzle_temperature_range_high=["270"])
        comp2 = sync.compare(snap2, fil_names=["大简 PETG HF @Bambu Lab X2D 0.4 nozzle"], fil_cfgs=[dajian],
                             machine_cfg={"nozzle_diameter": ["0.4", "0.4"]})
        self.assertTrue(comp2["ok"])
        self.assertEqual(comp2["mismatches"], [])

    def test_parse_filament_id_from_ams_and_external(self):
        raw = {
            "gcode_state": "IDLE",
            "ams": {"ams": [{"id": "0", "tray": [
                {"id": "0", "tray_type": "PLA", "tray_sub_brands": "PLA Basic", "tray_color": "00AE42FF",
                 "tray_info_idx": "GFA00", "remain": 80},
                {"id": "1", "tray_type": "PLA", "tray_info_idx": "", "tray_color": "00000000"}]}]},
            "vir_slot": [{"id": "254", "tray_type": "PETG", "tray_sub_brands": "PETG HF",
                          "tray_color": "000000FF", "tray_info_idx": "gfg02"}],
        }
        snap = sync.parse_status(raw, model="X2D")
        self.assertEqual(snap["trays"][0]["filament_id"], "GFA00")
        self.assertIsNone(snap["trays"][1]["filament_id"])
        self.assertEqual(snap["external"][0]["filament_id"], "GFG02")

        a1 = {"gcode_state": "IDLE", "vt_tray": {"tray_type": "PETG", "tray_color": "FFFFFFFF",
                                                  "filament_id": "GFG99"}}
        snap = sync.parse_status(a1, model="A1")
        self.assertEqual(snap["external"][0]["filament_id"], "GFG99")

    def test_compare_filament_id_mismatch_blocks_and_match_passes(self):
        raw = {
            "gcode_state": "IDLE",
            "ams": {"ams": [{"id": "0", "tray": [
                {"id": "0", "tray_type": "PLA", "tray_sub_brands": "PLA Basic", "tray_color": "00AE42FF",
                 "tray_info_idx": "GFA00", "nozzle_temp_min": 190, "nozzle_temp_max": 230}]}]},
            "device": {"nozzle": {"info": [{"id": 0, "diameter": 0.4}, {"id": 1, "diameter": 0.4}]}},
        }
        snap = sync.parse_status(raw, model="X2D")
        ok_cfg = {"filament_type": ["PLA"], "filament_id": "GFA00",
                  "nozzle_temperature_range_low": ["190"], "nozzle_temperature_range_high": ["230"]}
        comp = sync.compare(snap, fil_names=["Bambu PLA Basic @BBL X2D 0.4 nozzle"], fil_cfgs=[ok_cfg],
                            machine_cfg={"nozzle_diameter": ["0.4", "0.4"]})
        self.assertTrue(comp["ok"])
        ck = comp["filament_checks"][0]
        self.assertEqual((ck["expected_filament_id"], ck["actual_filament_id"], ck["filament_id_match"]),
                         ("GFA00", "GFA00", True))
        # 预设是另一个型号 → 品牌/型号不符，拦截
        bad_cfg = dict(ok_cfg, filament_id="GFG02")
        comp = sync.compare(snap, fil_names=["Bambu PETG HF @BBL X2D 0.4 nozzle"], fil_cfgs=[bad_cfg],
                            machine_cfg={"nozzle_diameter": ["0.4", "0.4"]})
        self.assertFalse(comp["ok"])
        mm = next(m for m in comp["mismatches"] if m["kind"] == "filament_id_mismatch")
        self.assertIn("GFA00", mm["detail"])
        self.assertIn("GFG02", mm["detail"])
        self.assertEqual(comp["filament_checks"][0]["filament_id_match"], False)
        # 预设是本机自建编号（非 GF 标准号）→ 不可比，不误拦
        custom = dict(ok_cfg, filament_id="P1234567")
        comp = sync.compare(snap, fil_names=["My PLA"], fil_cfgs=[custom],
                            machine_cfg={"nozzle_diameter": ["0.4", "0.4"]})
        self.assertTrue(comp["ok"])
        self.assertIsNone(comp["filament_checks"][0]["filament_id_match"])
        # 槽位没上报 filament_id（例如外挂料盘没填品牌）→ 跳过型号项
        raw2 = json.loads(json.dumps(raw))
        del raw2["ams"]["ams"][0]["tray"][0]["tray_info_idx"]
        snap2 = sync.parse_status(raw2, model="X2D")
        comp = sync.compare(snap2, fil_names=["Bambu PLA Basic @BBL X2D 0.4 nozzle"], fil_cfgs=[ok_cfg],
                            machine_cfg={"nozzle_diameter": ["0.4", "0.4"]})
        self.assertTrue(comp["ok"])
        self.assertIsNone(comp["filament_checks"][0]["filament_id_match"])

    def test_preset_resolution_keeps_inherited_filament_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            bbl = make_sync_profiles(Path(tmp))
            d = bbl / "filament"
            (d / "petg_base.json").write_text(json.dumps({
                "name": "PETG HF @base", "type": "filament", "instantiation": False,
                "filament_type": ["PETG"], "filament_id": "GFG02",
                "nozzle_temperature_range_low": ["230"], "nozzle_temperature_range_high": ["260"],
            }), encoding="utf-8")
            (d / "aliz_child.json").write_text(json.dumps({
                "name": "Aliz PETG HF @Bambu Lab X2D 0.4 nozzle", "type": "filament", "instantiation": True,
                "inherits": "PETG HF @base", "setting_id": "P0001",
            }), encoding="utf-8")
            lib = PresetLibrary(bbl)
            cfg = lib.resolve("filament", "Aliz PETG HF @Bambu Lab X2D 0.4 nozzle")
            self.assertEqual(cfg.get("filament_id"), "GFG02")

    # ---- 0.3.0 外挂料盘（slot 254/255） ----
    def test_parse_external_from_vir_slot_and_vt_tray(self):
        raw = {
            "gcode_state": "IDLE",
            "ams": {"ams": [{"id": "0", "tray": [{"id": "0", "tray_type": "", "tray_color": "00000000"}]}]},
            "vir_slot": [
                {"id": "254", "tray_type": "TPU", "tray_sub_brands": "TPU 95A HF", "tray_color": "FFFFFFFF"},
                {"id": "255", "tray_type": "", "tray_color": "00000000"},
            ],
            "device": {"nozzle": {"info": [{"id": 0, "diameter": 0.4}, {"id": 1, "diameter": 0.4}]}},
        }
        snap = sync.parse_status(raw, model="X2D")
        self.assertEqual([(e["slot"], e["label"], e["material"], e["loaded"]) for e in snap["external"]],
                         [(254, "外挂料盘（左）", "TPU", True), (255, "外挂料盘（右）", "", False)])
        self.assertEqual(snap["external"][0]["subtype"], "TPU 95A HF")
        self.assertEqual(snap["external"][0]["source"], "vir_slot")
        self.assertTrue(sync.is_external(254) and sync.is_external(255) and not sync.is_external(0))

        # A1/P1 系列只有 vt_tray（没有 id）→ 单喷嘴机型记为 254「外挂料盘」；没 AMS 也能判在线
        a1 = {"gcode_state": "IDLE", "vt_tray": {"tray_type": "PETG", "tray_sub_brands": "PETG HF",
                                                  "tray_color": "000000FF"}}
        snap = sync.parse_status(a1, model="A1")
        self.assertTrue(snap["ok"])
        self.assertEqual(len(snap["external"]), 1)
        e = snap["external"][0]
        self.assertEqual((e["slot"], e["label"], e["material"], e["color"], e["source"]),
                         (254, "外挂料盘", "PETG", "#000000", "vt_tray"))
        self.assertEqual(sync.slot_label(254), "外挂料盘")
        self.assertEqual(sync.slot_label(255), "外挂料盘（右）")

    def test_compare_autoselects_external_spool(self):
        snap = sync.parse_status(EXTERNAL_PETG_STATUS, model="X2D")
        comp = sync.compare(snap, fil_names=["Bambu PETG Basic @BBL X2D 0.4 nozzle"],
                            fil_cfgs=[{"filament_type": ["PETG"]}], machine_cfg={"nozzle_diameter": ["0.4", "0.4"]})
        self.assertTrue(comp["ok"])
        self.assertEqual(comp["ams_mapping"], {"1": 254})
        ck = comp["filament_checks"][0]
        self.assertEqual((ck["slot"], ck["slot_label"], ck["is_external"]), (254, "外挂料盘（左）", True))

        # 切片要 PLA、打印机只有外挂 PETG → 不一致并列出外挂料盘
        comp = sync.compare(snap, fil_names=["PLA"], fil_cfgs=[{"filament_type": ["PLA"]}])
        self.assertEqual(comp["mismatches"][0]["kind"], "filament_missing")
        self.assertIn("外挂料盘（左） PETG", comp["mismatches"][0]["detail"])
        self.assertEqual(comp["mismatches"][0]["candidates"], ["PETG"])

    def test_compare_prefers_ams_on_tie_and_color_can_pick_external(self):
        raw = {
            "gcode_state": "IDLE",
            "ams": {"ams": [{"id": "0", "tray": [{"id": "0", "tray_type": "PLA", "tray_color": "00AE42FF", "remain": 80}]}]},
            "vir_slot": [{"id": "254", "tray_type": "PLA", "tray_color": "FFFFFFFF"}],
        }
        snap = sync.parse_status(raw, model="X2D")
        comp = sync.compare(snap, fil_names=["Bambu PLA Basic @BBL X2D 0.4 nozzle"], fil_cfgs=[{"filament_type": ["PLA"]}])
        self.assertTrue(comp["ok"])
        self.assertEqual(comp["ams_mapping"], {"1": 0})      # 同分优先 AMS
        # 预设带白色 → 颜色更接近外挂料盘（白）→ 选 254，并注明候选
        comp = sync.compare(snap, fil_names=["Bambu PLA Basic @BBL X2D 0.4 nozzle"],
                            fil_cfgs=[{"filament_type": ["PLA"], "filament_colour": ["#FFFFFF"]}])
        self.assertTrue(comp["ok"])
        self.assertEqual(comp["ams_mapping"], {"1": 254})
        self.assertIn("多个槽位同材料", comp["filament_checks"][0]["note"])

    def test_compare_explicit_external_slot(self):
        snap = sync.parse_status(EXTERNAL_PETG_STATUS, model="X2D")
        # 指定右外挂（空）→ 拒绝
        comp = sync.compare(snap, fil_names=["PETG"], fil_cfgs=[{"filament_type": ["PETG"]}], ams_slot=255)
        self.assertEqual(comp["mismatches"][0]["kind"], "explicit_slot_empty")
        self.assertIn("外挂料盘", comp["mismatches"][0]["title"])
        # 指定外挂但材料不符 → 拒绝
        comp = sync.compare(snap, fil_names=["PLA"], fil_cfgs=[{"filament_type": ["PLA"]}], ams_slot=254)
        self.assertEqual(comp["mismatches"][0]["kind"], "material_mismatch")
        # 明确指定 254 且材料一致 → 通过
        comp = sync.compare(snap, fil_names=["PETG"], fil_cfgs=[{"filament_type": ["PETG"]}], ams_mapping={"1": 254})
        self.assertTrue(comp["ok"])
        self.assertEqual(comp["ams_mapping"], {"1": 254})

    def test_compare_external_off_ignores_external_for_auto(self):
        snap = sync.parse_status(EXTERNAL_PETG_STATUS, model="X2D")
        comp = sync.compare(snap, fil_names=["PETG"], fil_cfgs=[{"filament_type": ["PETG"]}], use_external=False)
        self.assertFalse(comp["ok"])
        self.assertEqual(comp["mismatches"][0]["kind"], "filament_missing")
        self.assertIn("external_spool=off", comp["mismatches"][0]["detail"])
        # 显式指定 254 不受 off 影响
        comp = sync.compare(snap, fil_names=["PETG"], fil_cfgs=[{"filament_type": ["PETG"]}],
                            ams_slot=254, use_external=False)
        self.assertTrue(comp["ok"])

    # ---- 0.6.1 外挂余量 0 当未知 / 喷嘴左右中文标签 / 品牌反查 ----
    def test_external_remain_zero_is_unknown_no_warning(self):
        raw = json.loads(json.dumps(EXTERNAL_PETG_STATUS))
        raw["vir_slot"][0]["remain"] = 0
        snap = sync.parse_status(raw, model="X2D")
        self.assertIsNone(snap["external"][0]["remain"])
        comp = sync.compare(snap, fil_names=["Bambu PETG HF @BBL X2D 0.4 nozzle"],
                            fil_cfgs=[{"filament_type": ["PETG"]}],
                            machine_cfg={"nozzle_diameter": ["0.4", "0.4"]})
        self.assertTrue(comp["ok"])
        self.assertNotIn("low_filament", {w["kind"] for w in comp["warnings"]})
        # AMS 的 0% 仍当“空了”提醒
        snap2 = sync.parse_status(SAMPLE_STATUS)
        next(t for t in snap2["trays"] if t["slot"] == 6)["remain"] = 0      # B3 PETG
        comp2 = sync.compare(snap2, fil_names=["Bambu PETG HF @BBL X2D 0.4 nozzle"],
                             fil_cfgs=[{"filament_type": ["PETG"]}],
                             machine_cfg={"nozzle_diameter": ["0.4", "0.4"]})
        w = next(w for w in comp2["warnings"] if w["kind"] == "low_filament")
        self.assertIn("0%", w["title"])

    def test_nozzle_units_side_label_and_engine_text_correction(self):
        raw = {"gcode_state": "IDLE", "device": {"nozzle": {"info": [
            {"id": 0, "diameter": 0.4, "type": "HS01"},      # physical id 0 = 右辅助喷嘴（标准）
            {"id": 1, "diameter": 0.4, "type": "HH01"}]}}}   # physical id 1 = 左主喷嘴（高流量）
        snap = sync.parse_status(raw, model="X2D")
        self.assertEqual([(u["side"], u["side_label"], u["flow"]) for u in snap["nozzle_units"]],
                         [("left", "左主喷嘴", "high_flow"), ("right", "右辅助喷嘴", "standard")])
        self.assertEqual(snap["nozzle_summary"], "左主喷嘴 0.4mm 高流量 · 右辅助喷嘴 0.4mm 标准")
        engine_md = ("**Nozzles:**\n- Right extruder: 0.4 mm hardened steel, standard flow\n"
                     "- Left extruder: 0.4 mm hardened steel, high flow\n\n**Extruders:**\n- x")
        fixed = sync.correct_engine_nozzle_text(engine_md, snap)
        self.assertNotIn("Right extruder", fixed)
        self.assertIn("左主喷嘴（extruder 1）: 0.4 mm, 高流量", fixed)
        self.assertIn("右辅助喷嘴（extruder 2）: 0.4 mm, 标准", fixed)
        self.assertIn("**Extruders:**", fixed)
        self.assertEqual(sync.correct_engine_nozzle_text('{"gcode_state": "IDLE"}', snap),
                         '{"gcode_state": "IDLE"}')

    def test_resolve_filament_brand_and_attach(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bbl = make_sync_profiles(root)
            u = root / "user" / "1" / "filament"
            u.mkdir(parents=True)
            (u / "dj.json").write_text(json.dumps({
                "name": "大简 PETG HF @Bambu Lab X2D 0.4 nozzle", "from": "User",
                "inherits": "Bambu PETG HF @BBL X2D 0.4 nozzle",
                "filament_id": "GFDJ01", "filament_vendor": ["大简"]}, ensure_ascii=False), encoding="utf-8")
            lib = PresetLibrary(bbl, user_dirs=[root / "user" / "1"])
            r = sync.resolve_filament_brand(lib, "GFDJ01", model="X2D", material="PETG", subtype="PETG HF")
            self.assertTrue(r["ok"])
            self.assertEqual(r["brand"], "大简")
            self.assertEqual(r["preset"], "大简 PETG HF @Bambu Lab X2D 0.4 nozzle")
            self.assertEqual(r["source"], "user")
            r2 = sync.resolve_filament_brand(lib, "GFXX99", model="X2D")
            self.assertFalse(r2["ok"])
            self.assertIn("GFXX99", r2["reason"])
            r3 = sync.resolve_filament_brand(lib, None)
            self.assertFalse(r3["ok"])
            self.assertIn("tray_info_idx", r3["reason"])
            # attach_brands 写到槽位上
            raw = json.loads(json.dumps(EXTERNAL_PETG_STATUS))
            raw["vir_slot"][0]["tray_info_idx"] = "GFDJ01"
            snap = sync.parse_status(raw, model="X2D")
            sync.attach_brands(snap, lib, model="X2D")
            e = snap["external"][0]
            self.assertEqual((e["brand"], e["brand_source"], e["brand_ok"]), ("大简", "user", True))
            self.assertEqual(e["brand_preset"], "大简 PETG HF @Bambu Lab X2D 0.4 nozzle")
            # 254 能对上大简；255 查不到品牌 → 有说明
            raw2 = json.loads(json.dumps(EXTERNAL_PETG_STATUS))
            raw2["vir_slot"] = [
                {"id": "254", "tray_type": "PETG", "tray_sub_brands": "PETG HF", "tray_info_idx": "GFDJ01"},
                {"id": "255", "tray_type": "PLA", "tray_sub_brands": "PLA Basic", "tray_info_idx": "GFZZ99"}]
            snap2 = sync.parse_status(raw2, model="X2D")
            sync.attach_brands(snap2, lib, model="X2D")
            by_slot = {e["slot"]: e for e in snap2["external"]}
            self.assertEqual(by_slot[254]["brand"], "大简")
            self.assertIsNone(by_slot[255]["brand"])
            self.assertIn("GFZZ99", by_slot[255]["brand_note"])
            self.assertFalse(by_slot[255]["brand_ok"])

    # ---- 0.6.0 双喷嘴流量类型 / 挤出机对齐（05FE_803C） ----
    def test_normalize_flow_and_nozzle_units(self):
        self.assertEqual(sync.normalize_flow("High Flow"), "high_flow")
        self.assertEqual(sync.normalize_flow("high_flow"), "high_flow")
        self.assertEqual(sync.normalize_flow("Standard"), "standard")
        self.assertEqual(sync.normalize_flow("高流量"), "high_flow")
        self.assertEqual(sync.normalize_flow("TPU High Flow"), "tpu_high_flow")
        self.assertEqual(sync.normalize_flow("HS01"), "standard")
        self.assertEqual(sync.normalize_flow("HH01"), "high_flow")
        self.assertEqual(sync.normalize_flow("HU01"), "tpu_high_flow")
        self.assertEqual(sync.normalize_flow("HH00-0.4"), "high_flow")
        self.assertIsNone(sync.normalize_flow("hardened_steel"))
        self.assertEqual(sync.flow_label("HH01"), "高流量")

        raw = {
            "gcode_state": "IDLE",
            "device": {"nozzle": {"info": [
                {"id": 0, "diameter": 0.4, "type": "HH01"},
                {"id": 1, "diameter": 0.4, "type": "HS01"},
            ]}},
        }
        snap = sync.parse_status(raw, model="X2D")
        units = snap["nozzle_units"]
        self.assertEqual([(u["extruder"], u["side"], u["diameter"], u["flow"], u["raw_id"],
                           u["physical_id"]) for u in units],
                         [(1, "left", 0.4, "standard", "1", 1),
                          (2, "right", 0.4, "high_flow", "0", 0)])
        # 只有 flow_type 字段也能解析
        raw2 = {"gcode_state": "IDLE", "device": {"nozzle": {"info": [
            {"id": 2, "diameter": 0.4, "flow_type": "High Flow"}]}}}
        snap2 = sync.parse_status(raw2, model="H2D")
        self.assertEqual(snap2["nozzle_units"][0]["flow"], "high_flow")
        # 没有流量字段 → flow=None，不误报
        snap3 = sync.parse_status(SAMPLE_STATUS)
        self.assertEqual([u["flow"] for u in snap3["nozzle_units"]], [None, None])

    def test_slot_extruder_mapping(self):
        ams_cfg = {"extruder_ams_count": ["0#1|1#0", "2#1"]}
        self.assertEqual(sync.ams_unit_extruder_map(ams_cfg), {0: 1, 2: 2})
        self.assertEqual(sync.slot_extruder(0, ams_cfg), 1)
        self.assertEqual(sync.slot_extruder(8, ams_cfg), 2)
        self.assertEqual(sync.slot_extruder(254), 1)
        self.assertEqual(sync.slot_extruder(255), 2)
        self.assertEqual(sync.slot_extruder(255, None, dual=False), 1)
        # master_extruder_id 以列表形式给出时也认
        self.assertEqual(sync._machine_filament_map({"master_extruder_id": ["2"]}, 2), [2, 2])
        self.assertEqual(sync._machine_filament_map({"master_extruder_id": "2", "filament_map": ["1"]}, 1), [1])

    def test_compare_nozzle_flow_mismatch_and_alignment(self):
        raw = {
            "gcode_state": "IDLE",
            "ams": {"ams": [{"id": "0", "tray": [
                {"id": "0", "tray_type": "PETG", "tray_sub_brands": "PETG HF", "tray_color": "000000FF",
                 "remain": 50}]}]},
            "vir_slot": [{"id": "254", "tray_type": "", "tray_color": "00000000"}],
            "device": {"nozzle": {"info": [
                {"id": 0, "diameter": 0.4, "type": "HH01"},
                {"id": 1, "diameter": 0.4, "type": "HS01"}]}},
        }
        snap = sync.parse_status(raw, model="X2D")
        machine_cfg = {"nozzle_diameter": ["0.4", "0.4"],
                       "nozzle_volume_type": ["Standard", "Standard"], "filament_map": [1]}
        fil_names = ["Bambu PETG HF @BBL X2D 0.4 nozzle"]
        fil_cfgs = [{"filament_type": ["PETG"]}]
        comp = sync.compare(snap, fil_names=fil_names, fil_cfgs=fil_cfgs, machine_cfg=machine_cfg)
        self.assertFalse(comp["ok"])
        self.assertIn("nozzle_flow_mismatch", {m["kind"] for m in comp["mismatches"]})
        self.assertNotIn("extruder_mismatch", {m["kind"] for m in comp["mismatches"]})
        self.assertFalse(comp["nozzle"]["flow"]["match"])
        flow_mm = next(m for m in comp["mismatches"] if m["kind"] == "nozzle_flow_mismatch")
        self.assertIn("05FE_803C", flow_mm["title"])

        plan = sync.plan_machine_alignment(snap, machine_cfg, comp["ams_mapping"], filament_count=1)
        self.assertEqual(plan["overrides"]["nozzle_volume_type"], ["Standard", "High Flow"])
        self.assertEqual(plan["overrides"]["default_nozzle_volume_type"], ["Standard", "High Flow"])
        self.assertNotIn("filament_map", plan["overrides"])
        self.assertEqual(plan["flows"], ["standard", "high_flow"])
        aligned = dict(machine_cfg, **plan["overrides"])
        comp2 = sync.compare(snap, fil_names=fil_names, fil_cfgs=fil_cfgs, machine_cfg=aligned)
        self.assertTrue(comp2["ok"])
        self.assertTrue(comp2["nozzle"]["flow"]["match"])
        # 机型配置已与打印机一致 → 不产生 overrides
        plan2 = sync.plan_machine_alignment(snap, aligned, comp["ams_mapping"], filament_count=1)
        self.assertEqual(plan2["overrides"], {})

    def test_extruder_mismatch_and_filament_map_alignment(self):
        raw = {
            "gcode_state": "IDLE",
            "ams": {"ams": []},
            "vir_slot": [{"id": "255", "tray_type": "PETG", "tray_sub_brands": "PETG HF",
                          "tray_color": "000000FF", "nozzle_temp_min": 230, "nozzle_temp_max": 260}],
            "device": {"nozzle": {"info": [
                {"id": 0, "diameter": 0.4, "type": "HS01"},
                {"id": 1, "diameter": 0.4, "type": "HH01"}]}},
        }
        snap = sync.parse_status(raw, model="X2D")
        machine_cfg = {"nozzle_diameter": ["0.4", "0.4"], "nozzle_volume_type": ["Standard", "Standard"]}
        fil_names = ["Bambu PETG HF @BBL X2D 0.4 nozzle"]
        fil_cfgs = [{"filament_type": ["PETG"]}]
        comp = sync.compare(snap, fil_names=fil_names, fil_cfgs=fil_cfgs, machine_cfg=machine_cfg)
        kinds = {m["kind"] for m in comp["mismatches"]}
        self.assertIn("extruder_mismatch", kinds)
        self.assertIn("nozzle_flow_mismatch", kinds)
        self.assertEqual(comp["ams_mapping"], {"1": 255})
        self.assertEqual(comp["filament_checks"][0]["extruder"], 2)
        self.assertEqual(comp["filament_checks"][0]["nozzle_side"], "right")
        ex_mm = next(m for m in comp["mismatches"] if m["kind"] == "extruder_mismatch")
        self.assertIn("右喷嘴", ex_mm["title"])

        plan = sync.plan_machine_alignment(snap, machine_cfg, comp["ams_mapping"], 1)
        self.assertEqual(plan["overrides"], {"nozzle_volume_type": ["High Flow", "Standard"],
                                             "default_nozzle_volume_type": ["High Flow", "Standard"],
                                             "filament_map": ["2"], "filament_map_mode": "Manual"})
        self.assertEqual(plan["extruders"][0]["extruder"], 2)
        self.assertEqual(plan["extruders"][0]["side"], "right")
        aligned = dict(machine_cfg, **plan["overrides"])
        comp2 = sync.compare(snap, fil_names=fil_names, fil_cfgs=fil_cfgs, machine_cfg=aligned)
        self.assertTrue(comp2["ok"])

    def test_nozzle_summary_text(self):
        raw = {
            "gcode_state": "IDLE",
            "device": {"nozzle": {"info": [
                {"id": 0, "diameter": 0.4, "type": "HH01"},
                {"id": 1, "diameter": 0.4, "type": "HS01"}]}},
        }
        snap = sync.parse_status(raw, model="X2D")
        self.assertEqual(card._nozzle_summary({"nozzle_units": snap["nozzle_units"]}),
                         "左主 0.4mm 标准 · 右辅 0.4mm 高流量")
        self.assertEqual(card._nozzle_summary({"nozzles": [0.4, 0.4]}), "0.4 + 0.4 mm")


def make_workflow_profiles(root: Path) -> Path:
    bbl = make_sync_profiles(root)
    (bbl / "machine" / "x2d.json").write_text(json.dumps({
        "name": "Bambu Lab X2D 0.4 nozzle", "type": "machine", "instantiation": True,
        "nozzle_diameter": ["0.4", "0.4"], "printable_area": ["0x0", "256x0", "256x256", "0x256"],
        "printable_height": "261", "printer_model": "Bambu Lab X2D"}, ensure_ascii=False), encoding="utf-8")
    (bbl / "process" / "x2d.json").write_text(json.dumps({
        "name": "0.20mm Standard @BBL X2D", "type": "process", "instantiation": True,
        "layer_height": "0.2", "enable_support": "0"}, ensure_ascii=False), encoding="utf-8")
    return bbl


PETG_ONLY_STATUS = {
    "gcode_state": "IDLE",
    "ams": {"ams": [{"id": "1", "tray": [
        {"id": "2", "tray_type": "PETG", "tray_sub_brands": "PETG HF", "tray_color": "000000FF", "remain": 55,
         "nozzle_temp_min": 230, "nozzle_temp_max": 260}]}]},
    "device": {"nozzle": {"info": [{"id": 0, "diameter": 0.4}, {"id": 1, "diameter": 0.4}]}},
}


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.old_home = os.environ.get("BAMBU_MUSE_HOME")
        os.environ["BAMBU_MUSE_HOME"] = str(self.root / "home")
        self.cfg = C.load_config()
        self.cfg["jobs_dir"] = str(self.root / "jobs")
        self.bbl = make_workflow_profiles(self.root)
        self.lib = PresetLibrary(self.bbl)
        self.model = self.root / "m.stl"
        self.model.write_text("solid t\nendsolid t\n", encoding="utf-8")

    def tearDown(self):
        if self.old_home is None:
            os.environ.pop("BAMBU_MUSE_HOME", None)
        else:
            os.environ["BAMBU_MUSE_HOME"] = self.old_home
        self.tmp.cleanup()

    def _fake_job(self, job_id):
        return {"job_id": job_id, "kind": "slice", "status": "sliced", "printer": "x2d",
                "input": {"name": "m.stl"}, "settings": {"process_preset": "0.20mm Standard @BBL X2D", "plate": 1,
                                                          "filament_presets": []},
                "artifacts": {"gcode_3mf": "m.gcode.3mf"},
                "stats": {"predicted_time_s": 100, "weight_g": 5.0,
                          "filaments": [{"slot": 1, "used_g": 5.0, "type": "PETG", "color": "#000000"}]}}

    def _patches(self, **kw):
        base = dict(
            load_env=mock.patch.object(workflow.S, "load_env",
                                       return_value=(SimpleNamespace(cmd=["studio"], profiles_dir=self.bbl), self.lib)),
            extract_preview=mock.patch.object(workflow.review, "extract_preview", return_value=self.root / "preview.png"),
            advice=mock.patch.object(workflow.wiki, "advice",
                                     return_value={"ok": True, "action": "slice", "checked_at": "now", "queries": [],
                                                   "pages": [], "tips": []}),
        )
        base.update(kw)
        return base

    def test_sync_mismatch_blocks_slicing(self):
        snap = sync.parse_status(PETG_ONLY_STATUS)
        slice_mock = mock.Mock()
        with mock.patch.object(workflow.sync, "fetch_snapshot", return_value=snap), \
                mock.patch.object(workflow.S, "slice_model", slice_mock), \
                mock.patch.object(workflow.review, "inspect") as insp, \
                self._patches()["load_env"], self._patches()["extract_preview"], self._patches()["advice"]:
            with self.assertRaises(slicer.SliceError) as ctx:
                workflow.slice_with_review(self.cfg, model_path=self.model, auto_fix=False)
        self.assertIn("同步核对未通过", str(ctx.exception))
        slice_mock.assert_not_called()
        insp.assert_not_called()

    def test_temp_range_diff_does_not_block_slicing(self):
        """温度范围只作展示、不再拦截：打印机 230–260℃ 而预设 Aliz 220–270℃，照常切片。"""
        snap = sync.parse_status(PETG_ONLY_STATUS)
        slice_mock = mock.Mock(side_effect=lambda *a, **kw: self._fake_job("slice-temp-1"))
        ok_rev = {"ok": True, "errors": [], "warnings": [], "checks": [], "stats": {}}
        with mock.patch.object(workflow.sync, "fetch_snapshot", return_value=snap), \
                mock.patch.object(workflow.S, "slice_model", slice_mock), \
                mock.patch.object(workflow.review, "inspect", return_value=ok_rev), \
                self._patches()["load_env"], self._patches()["extract_preview"], self._patches()["advice"]:
            job = workflow.slice_with_review(self.cfg, model_path=self.model, auto_fix=False,
                                             filaments=["Aliz PETG HF @Bambu Lab X2D 0.4 nozzle"])
        slice_mock.assert_called_once()
        ck = job["report"]["sync"]["filament_checks"][0]
        self.assertEqual((ck["printer_temp"], ck["preset_temp"]), ([230, 260], [220, 270]))

    def test_filament_id_mismatch_blocks_slicing(self):
        """槽位上报 filament_id=GFG99（Generic PETG），显式指定 GFG02 预设 → 型号不符，拦截。"""
        status = json.loads(json.dumps(PETG_ONLY_STATUS))
        tray = status["ams"]["ams"][0]["tray"][0]
        tray.update({"tray_info_idx": "GFG99", "nozzle_temp_min": 230, "nozzle_temp_max": 260})
        snap = sync.parse_status(status)
        slice_mock = mock.Mock()
        with mock.patch.object(workflow.sync, "fetch_snapshot", return_value=snap), \
                mock.patch.object(workflow.S, "slice_model", slice_mock), \
                self._patches()["load_env"]:
            with self.assertRaises(slicer.SliceError) as ctx:
                workflow.slice_with_review(self.cfg, model_path=self.model, auto_fix=False,
                                           filaments=["Bambu PETG HF @BBL X2D 0.4 nozzle"])
        msg = str(ctx.exception)
        self.assertIn("GFG99", msg)
        self.assertIn("GFG02", msg)
        slice_mock.assert_not_called()

    def test_auto_switch_default_pla_to_user_preset_by_filament_id(self):
        """默认 PLA 碰上外挂 PETG（tray_info_idx=大简预设的 GFDJ01）→ 自动换成“大简 PETG HF”，不拦切片。"""
        status = json.loads(json.dumps(EXTERNAL_PETG_STATUS))
        status["vir_slot"][0].update({"tray_info_idx": "GFDJ01", "remain": 0,
                                      "nozzle_temp_min": 220, "nozzle_temp_max": 270})
        snap = sync.parse_status(status, model="X2D")
        u = self.root / "user" / "1" / "filament"
        u.mkdir(parents=True)
        (u / "dj.json").write_text(json.dumps({
            "name": "大简 PETG HF @Bambu Lab X2D 0.4 nozzle", "from": "User",
            "inherits": "Bambu PETG HF @BBL X2D 0.4 nozzle",
            "filament_id": "GFDJ01", "filament_vendor": ["大简"]}, ensure_ascii=False), encoding="utf-8")
        lib = PresetLibrary(self.bbl, user_dirs=[self.root / "user" / "1"])
        slice_mock = mock.Mock(side_effect=lambda *a, **kw: self._fake_job("slice-dj-1"))
        ok_rev = {"ok": True, "errors": [], "warnings": [], "checks": [], "stats": {}}
        with mock.patch.object(workflow.sync, "fetch_snapshot", return_value=snap), \
                mock.patch.object(workflow.S, "slice_model", slice_mock), \
                mock.patch.object(workflow.review, "inspect", return_value=ok_rev), \
                mock.patch.object(workflow.S, "load_env",
                                  return_value=(SimpleNamespace(cmd=["studio"], profiles_dir=self.bbl), lib)), \
                self._patches()["extract_preview"], self._patches()["advice"]:
            job = workflow.slice_with_review(self.cfg, model_path=self.model, auto_fix=True)
        self.assertEqual(slice_mock.call_args.kwargs["filaments"], ["大简 PETG HF @Bambu Lab X2D 0.4 nozzle"])
        rep = job["report"]
        ch = rep["changes"][0]
        self.assertEqual(ch["kind"], "filament_auto_switch")
        self.assertEqual(ch["to"], "大简 PETG HF @Bambu Lab X2D 0.4 nozzle")
        self.assertIn("大简 PETG HF", ch["why"])
        self.assertEqual(rep["ams_mapping"], {"1": 254})
        self.assertEqual(rep["status"], "ok")     # 外挂 remain=0 不再误报余量警告
        ext = rep["sync"]["external"][0]
        self.assertEqual((ext["brand"], ext["brand_source"], ext["brand_ok"]), ("大简", "user", True))
        self.assertEqual(rep["sync"]["filament_checks"][0]["actual_brand"], "大简")
        html_text = (self.root / "jobs" / "slice-dj-1" / "card.html").read_text(encoding="utf-8")
        self.assertIn("大简 PETG HF", html_text)
        self.assertNotIn("余量 0%", html_text)
        md = workflow.result_view(self.cfg, job)["summary_markdown"]
        self.assertIn("大简 PETG HF", md)

    def test_auto_switch_explicit_external_slot_material_mismatch(self):
        """默认 PLA + 明确 --ams-slot 254 + 外挂大简 PETG HF → 保持 254，自动换预设后切片。"""
        status = json.loads(json.dumps(EXTERNAL_PETG_STATUS))
        status["vir_slot"][0].update({"tray_info_idx": "GFDJ01", "remain": 0,
                                      "nozzle_temp_min": 220, "nozzle_temp_max": 270})
        snap = sync.parse_status(status, model="X2D")
        u = self.root / "user" / "1" / "filament"
        u.mkdir(parents=True)
        (u / "dj.json").write_text(json.dumps({
            "name": "大简 PETG HF @Bambu Lab X2D 0.4 nozzle", "from": "User",
            "inherits": "Bambu PETG HF @BBL X2D 0.4 nozzle",
            "filament_id": "GFDJ01", "filament_vendor": ["大简"]}, ensure_ascii=False), encoding="utf-8")
        lib = PresetLibrary(self.bbl, user_dirs=[self.root / "user" / "1"])
        slice_mock = mock.Mock(side_effect=lambda *a, **kw: self._fake_job("slice-explicit-ext"))
        ok_rev = {"ok": True, "errors": [], "warnings": [], "checks": [], "stats": {}}
        with mock.patch.object(workflow.sync, "fetch_snapshot", return_value=snap), \
                mock.patch.object(workflow.S, "slice_model", slice_mock), \
                mock.patch.object(workflow.review, "inspect", return_value=ok_rev), \
                mock.patch.object(workflow.S, "load_env",
                                  return_value=(SimpleNamespace(cmd=["studio"], profiles_dir=self.bbl), lib)), \
                self._patches()["extract_preview"], self._patches()["advice"]:
            job = workflow.slice_with_review(self.cfg, model_path=self.model, auto_fix=True, ams_slot=254)
        self.assertEqual(slice_mock.call_args.kwargs["filaments"], ["大简 PETG HF @Bambu Lab X2D 0.4 nozzle"])
        rep = job["report"]
        ch = rep["changes"][0]
        self.assertEqual(ch["trigger"], "material_mismatch")
        self.assertEqual(ch["slot"], 254)
        self.assertIn("保持槽位 254 不变", ch["why"])
        self.assertEqual(rep["ams_mapping"], {"1": 254})
        self.assertEqual(rep["sync"]["filament_checks"][0]["actual_brand"], "大简")
        self.assertEqual(rep["status"], "ok")

    def test_auto_switch_explicit_ams_slot_material_mismatch(self):
        """显式指定 AMS 6，材料不符时也只按槽位 6 换预设，不改槽位。"""
        snap = sync.parse_status(PETG_ONLY_STATUS)
        slice_mock = mock.Mock(side_effect=lambda *a, **kw: self._fake_job("slice-explicit-ams"))
        ok_rev = {"ok": True, "errors": [], "warnings": [], "checks": [], "stats": {}}
        with mock.patch.object(workflow.sync, "fetch_snapshot", return_value=snap), \
                mock.patch.object(workflow.S, "slice_model", slice_mock), \
                mock.patch.object(workflow.review, "inspect", return_value=ok_rev), \
                self._patches()["load_env"], self._patches()["extract_preview"], self._patches()["advice"]:
            job = workflow.slice_with_review(self.cfg, model_path=self.model, auto_fix=True, ams_slot=6)
        self.assertEqual(slice_mock.call_args.kwargs["filaments"], ["Bambu PETG HF @BBL X2D 0.4 nozzle"])
        self.assertEqual(job["report"]["ams_mapping"], {"1": 6})
        self.assertEqual(job["report"]["changes"][0]["slot"], 6)

    def test_auto_switch_explicit_slot_with_real_product_id_warns_unverified(self):
        """现场 P050E559 这类非 GF 产品编号：按材料/子类型继续切，但明确警告型号未严格核对。"""
        status = json.loads(json.dumps(EXTERNAL_PETG_STATUS))
        status["vir_slot"][0].update({"tray_info_idx": "P050E559", "remain": 0,
                                      "nozzle_temp_min": 220, "nozzle_temp_max": 270})
        snap = sync.parse_status(status, model="X2D")
        u = self.root / "user" / "1" / "filament"
        u.mkdir(parents=True)
        (u / "dj.json").write_text(json.dumps({
            "name": "大简 PETG HF @Bambu Lab X2D 0.4 nozzle", "from": "User",
            "inherits": "Bambu PETG HF @BBL X2D 0.4 nozzle",
            "filament_id": "GFDJ01", "filament_vendor": ["大简"]}, ensure_ascii=False), encoding="utf-8")
        lib = PresetLibrary(self.bbl, user_dirs=[self.root / "user" / "1"])
        slice_mock = mock.Mock(side_effect=lambda *a, **kw: self._fake_job("slice-real-id"))
        ok_rev = {"ok": True, "errors": [], "warnings": [], "checks": [], "stats": {}}
        with mock.patch.object(workflow.sync, "fetch_snapshot", return_value=snap), \
                mock.patch.object(workflow.S, "slice_model", slice_mock), \
                mock.patch.object(workflow.review, "inspect", return_value=ok_rev), \
                mock.patch.object(workflow.S, "load_env",
                                  return_value=(SimpleNamespace(cmd=["studio"], profiles_dir=self.bbl), lib)), \
                self._patches()["extract_preview"], self._patches()["advice"]:
            job = workflow.slice_with_review(self.cfg, model_path=self.model, auto_fix=True, ams_slot=254)
        self.assertEqual(slice_mock.call_args.kwargs["filaments"], ["大简 PETG HF @Bambu Lab X2D 0.4 nozzle"])
        rep = job["report"]
        self.assertEqual(rep["ams_mapping"], {"1": 254})
        self.assertEqual(rep["status"], "warning")
        warns = {w.get("id"): w for w in rep["review"]["warnings"]}
        self.assertIn("P050E559", warns["filament_id_unverified"]["detail"])
        self.assertIsNone(rep["sync"]["filament_checks"][0]["filament_id_match"])

    def test_auto_fix_disabled_blocks_explicit_slot_material_mismatch(self):
        snap = sync.parse_status(EXTERNAL_PETG_STATUS, model="X2D")
        slice_mock = mock.Mock()
        with mock.patch.object(workflow.sync, "fetch_snapshot", return_value=snap), \
                mock.patch.object(workflow.S, "slice_model", slice_mock), \
                self._patches()["load_env"]:
            with self.assertRaises(slicer.SliceError) as ctx:
                workflow.slice_with_review(self.cfg, model_path=self.model, auto_fix=False, ams_slot=254)
        self.assertIn("材料与指定的外挂料盘不一致", str(ctx.exception))
        slice_mock.assert_not_called()

    def test_auto_fix_handles_filament_id_mismatch(self):
        """材料一致但品牌/型号不一致（给了 GFG02 预设，槽位上报 GFG99=Generic PETG）→ auto_fix 换成 Generic PETG。"""
        status = json.loads(json.dumps(PETG_ONLY_STATUS))
        status["ams"]["ams"][0]["tray"][0].update({"tray_info_idx": "GFG99"})
        snap = sync.parse_status(status, model="X2D")
        slice_mock = mock.Mock(side_effect=lambda *a, **kw: self._fake_job("slice-fid-1"))
        ok_rev = {"ok": True, "errors": [], "warnings": [], "checks": [], "stats": {}}
        with mock.patch.object(workflow.sync, "fetch_snapshot", return_value=snap), \
                mock.patch.object(workflow.S, "slice_model", slice_mock), \
                mock.patch.object(workflow.review, "inspect", return_value=ok_rev), \
                self._patches()["load_env"], self._patches()["extract_preview"], self._patches()["advice"]:
            job = workflow.slice_with_review(self.cfg, model_path=self.model, auto_fix=True,
                                             filaments=["Bambu PETG HF @BBL X2D 0.4 nozzle"])
        self.assertEqual(slice_mock.call_args.kwargs["filaments"], ["Generic PETG @BBL X2D 0.4 nozzle"])
        rep = job["report"]
        ch = rep["changes"][0]
        self.assertEqual(ch["kind"], "filament_auto_switch")
        self.assertIn("型号", ch["title"])
        self.assertIn("GFG99", ch["why"])
        self.assertEqual(rep["status"], "ok")

    def test_filament_id_without_preset_falls_back_with_warning(self):
        """槽位上报 GFZZ99 本机没有对应预设 → 按材料选 PETG 预设继续切片，并给“型号无法核对”警告，不再直接拦。"""
        status = json.loads(json.dumps(PETG_ONLY_STATUS))
        status["ams"]["ams"][0]["tray"][0].update({"tray_info_idx": "GFZZ99"})
        snap = sync.parse_status(status, model="X2D")
        slice_mock = mock.Mock(side_effect=lambda *a, **kw: self._fake_job("slice-fid-2"))
        ok_rev = {"ok": True, "errors": [], "warnings": [], "checks": [], "stats": {}}
        with mock.patch.object(workflow.sync, "fetch_snapshot", return_value=snap), \
                mock.patch.object(workflow.S, "slice_model", slice_mock), \
                mock.patch.object(workflow.review, "inspect", return_value=ok_rev), \
                self._patches()["load_env"], self._patches()["extract_preview"], self._patches()["advice"]:
            job = workflow.slice_with_review(self.cfg, model_path=self.model, auto_fix=True)
        slice_mock.assert_called_once()
        rep = job["report"]
        warns = {w.get("id"): w for w in rep["review"]["warnings"]}
        self.assertIn("filament_id_unverified", warns)
        self.assertIn("GFZZ99", warns["filament_id_unverified"]["detail"])
        self.assertIsNone(rep["sync"]["filament_checks"][0]["filament_id_match"])
        self.assertEqual(rep["status"], "warning")

    def test_auto_align_nozzle_flow_and_report_overrides(self):
        """左喷嘴高流量、右喷嘴标准 + 外挂料盘在左：auto_fix 自动写 nozzle_volume_type 并记录 nozzle_align。"""
        status = json.loads(json.dumps(EXTERNAL_PETG_STATUS))
        status["device"] = {"nozzle": {"info": [
            {"id": 0, "diameter": 0.4, "type": "HS01"},   # physical id 0=右，标准
            {"id": 1, "diameter": 0.4, "type": "HH01"}]}}  # physical id 1=左，高流量
        snap = sync.parse_status(status, model="X2D")
        slice_mock = mock.Mock(side_effect=lambda *a, **kw: self._fake_job("slice-align-1"))
        ok_rev = {"ok": True, "errors": [], "warnings": [], "checks": [], "stats": {}}
        with mock.patch.object(workflow.sync, "fetch_snapshot", return_value=snap), \
                mock.patch.object(workflow.S, "slice_model", slice_mock), \
                mock.patch.object(workflow.review, "inspect", return_value=ok_rev), \
                self._patches()["load_env"], self._patches()["extract_preview"], self._patches()["advice"]:
            job = workflow.slice_with_review(self.cfg, model_path=self.model, auto_fix=True)
        mo = slice_mock.call_args.kwargs["machine_overrides"]
        self.assertEqual(mo["nozzle_volume_type"], ["High Flow", "Standard"])
        self.assertEqual(mo["default_nozzle_volume_type"], ["High Flow", "Standard"])
        rep = job["report"]
        kinds = [c["kind"] for c in rep["changes"]]
        self.assertIn("nozzle_align", kinds)
        align = next(c for c in rep["changes"] if c["kind"] == "nozzle_align")
        self.assertIn("左喷嘴高流量", align["to"])
        self.assertIn("右喷嘴标准", align["to"])
        self.assertEqual(rep["machine_overrides"]["nozzle_volume_type"], ["High Flow", "Standard"])
        self.assertEqual(rep["sync"]["machine_overrides"]["nozzle_volume_type"], ["High Flow", "Standard"])
        self.assertEqual(rep["status"], "ok")
        html_text = (self.root / "jobs" / "slice-align-1" / "card.html").read_text(encoding="utf-8")
        self.assertIn("左主 0.4mm 高流量", html_text)
        self.assertIn("右辅 0.4mm 标准", html_text)
        md = workflow.result_view(self.cfg, job)["summary_markdown"]
        self.assertIn("左主 0.4mm 高流量", md)

    def test_auto_align_filament_map_for_right_external_spool(self):
        """外挂料盘在 255（右喷嘴），机型配置默认耗材给左喷嘴 → 自动写 filament_map=[2]。"""
        status = {
            "gcode_state": "IDLE",
            "ams": {"ams": [{"id": "0", "tray": [{"id": "0", "tray_type": "", "tray_color": "00000000"}]}]},
            "vir_slot": [{"id": "255", "tray_type": "PETG", "tray_sub_brands": "PETG HF",
                          "tray_color": "000000FF", "nozzle_temp_min": 230, "nozzle_temp_max": 260}],
            "device": {"nozzle": {"info": [
                {"id": 0, "diameter": 0.4, "type": "HS01"},
                {"id": 1, "diameter": 0.4, "type": "HH01"}]}},
        }
        snap = sync.parse_status(status, model="X2D")
        slice_mock = mock.Mock(side_effect=lambda *a, **kw: self._fake_job("slice-align-2"))
        ok_rev = {"ok": True, "errors": [], "warnings": [], "checks": [], "stats": {}}
        with mock.patch.object(workflow.sync, "fetch_snapshot", return_value=snap), \
                mock.patch.object(workflow.S, "slice_model", slice_mock), \
                mock.patch.object(workflow.review, "inspect", return_value=ok_rev), \
                self._patches()["load_env"], self._patches()["extract_preview"], self._patches()["advice"]:
            job = workflow.slice_with_review(self.cfg, model_path=self.model, auto_fix=True)
        mo = slice_mock.call_args.kwargs["machine_overrides"]
        self.assertEqual(mo["filament_map"], ["2"])
        self.assertEqual(mo["filament_map_mode"], "Manual")
        self.assertEqual(mo["nozzle_volume_type"], ["High Flow", "Standard"])
        rep = job["report"]
        self.assertEqual(rep["ams_mapping"], {"1": 255})
        self.assertEqual(rep["machine_overrides"]["filament_map"], ["2"])
        align = next(c for c in rep["changes"] if c["kind"] == "nozzle_align")
        self.assertIn("耗材 1→右喷嘴", align["to"])
        self.assertEqual(rep["status"], "ok")

    def test_auto_fix_disabled_blocks_on_nozzle_flow_mismatch(self):
        status = json.loads(json.dumps(EXTERNAL_PETG_STATUS))
        status["device"] = {"nozzle": {"info": [
            {"id": 0, "diameter": 0.4, "type": "HH01"},
            {"id": 1, "diameter": 0.4, "type": "HS01"}]}}
        snap = sync.parse_status(status, model="X2D")
        slice_mock = mock.Mock()
        with mock.patch.object(workflow.sync, "fetch_snapshot", return_value=snap), \
                mock.patch.object(workflow.S, "slice_model", slice_mock), \
                self._patches()["load_env"]:
            with self.assertRaises(slicer.SliceError) as ctx:
                workflow.slice_with_review(self.cfg, model_path=self.model, auto_fix=False,
                                           filaments=["Bambu PETG HF @BBL X2D 0.4 nozzle"])
        msg = str(ctx.exception)
        self.assertIn("05FE_803C", msg)
        self.assertIn("nozzle_volume_type", msg)
        slice_mock.assert_not_called()

    def test_auto_switch_prefers_matching_filament_id(self):
        """槽位上报 GFG99（Generic PETG）→ 自动换预设时选 filament_id 一致的 Generic PETG。"""
        status = json.loads(json.dumps(PETG_ONLY_STATUS))
        status["ams"]["ams"][0]["tray"][0].update({"tray_info_idx": "GFG99"})
        snap = sync.parse_status(status)
        slice_mock = mock.Mock(side_effect=lambda *a, **kw: self._fake_job("slice-fid-1"))
        ok_rev = {"ok": True, "errors": [], "warnings": [], "checks": [], "stats": {}}
        with mock.patch.object(workflow.sync, "fetch_snapshot", return_value=snap), \
                mock.patch.object(workflow.S, "slice_model", slice_mock), \
                mock.patch.object(workflow.review, "inspect", return_value=ok_rev), \
                self._patches()["load_env"], self._patches()["extract_preview"], self._patches()["advice"]:
            job = workflow.slice_with_review(self.cfg, model_path=self.model, auto_fix=True)
        self.assertEqual(slice_mock.call_args.kwargs["filaments"], ["Generic PETG @BBL X2D 0.4 nozzle"])
        ck = job["report"]["sync"]["filament_checks"][0]
        self.assertEqual((ck["expected_filament_id"], ck["actual_filament_id"], ck["filament_id_match"]),
                         ("GFG99", "GFG99", True))

    def test_auto_switch_filament_preset_from_ams_material(self):
        snap = sync.parse_status(PETG_ONLY_STATUS)
        slice_mock = mock.Mock(side_effect=lambda *a, **kw: self._fake_job("slice-auto-1"))
        ok_rev = {"ok": True, "errors": [], "warnings": [], "checks": [], "stats": {}}
        with mock.patch.object(workflow.sync, "fetch_snapshot", return_value=snap), \
                mock.patch.object(workflow.S, "slice_model", slice_mock), \
                mock.patch.object(workflow.review, "inspect", return_value=ok_rev), \
                self._patches()["load_env"], self._patches()["extract_preview"], self._patches()["advice"]:
            job = workflow.slice_with_review(self.cfg, model_path=self.model, auto_fix=True)
        self.assertEqual(slice_mock.call_args.kwargs["filaments"], ["Bambu PETG HF @BBL X2D 0.4 nozzle"])
        rep = job["report"]
        self.assertEqual(rep["changes"][0]["kind"], "filament_auto_switch")
        self.assertEqual(rep["changes"][0]["from"], "Bambu PLA Basic @BBL X2D 0.4 nozzle")
        self.assertEqual(rep["changes"][0]["to"], "Bambu PETG HF @BBL X2D 0.4 nozzle")
        self.assertEqual(rep["ams_mapping"], {"1": 6})
        self.assertEqual(rep["status"], "ok")
        self.assertTrue((self.root / "jobs" / "slice-auto-1" / "card.html").is_file())
        self.assertTrue((self.root / "jobs" / "slice-auto-1" / "job.json").is_file())

    def test_auto_switch_to_external_spool(self):
        """AMS 是空的，只剩外挂料盘装了 PETG HF：自动换 PETG 预设并映射到 254，卡片里写明外挂料盘。"""
        snap = sync.parse_status(EXTERNAL_PETG_STATUS, model="X2D")
        slice_mock = mock.Mock(side_effect=lambda *a, **kw: self._fake_job("slice-ext-1"))
        ok_rev = {"ok": True, "errors": [], "warnings": [], "checks": [], "stats": {}}
        with mock.patch.object(workflow.sync, "fetch_snapshot", return_value=snap), \
                mock.patch.object(workflow.S, "slice_model", slice_mock), \
                mock.patch.object(workflow.review, "inspect", return_value=ok_rev), \
                self._patches()["load_env"], self._patches()["extract_preview"], self._patches()["advice"]:
            job = workflow.slice_with_review(self.cfg, model_path=self.model, auto_fix=True)
        self.assertEqual(slice_mock.call_args.kwargs["filaments"], ["Bambu PETG HF @BBL X2D 0.4 nozzle"])
        rep = job["report"]
        ch = rep["changes"][0]
        self.assertEqual(ch["kind"], "filament_auto_switch")
        self.assertIn("外挂料盘（左）", ch["why"])
        self.assertIn("230–260℃", ch["why"])
        self.assertEqual(rep["ams_mapping"], {"1": 254})
        self.assertEqual(rep["sync"]["external"][0]["slot"], 254)
        self.assertEqual(rep["sync"]["filament_checks"][0]["slot_label"], "外挂料盘（左）")
        self.assertEqual(rep["status"], "ok")
        html_text = (self.root / "jobs" / "slice-ext-1" / "card.html").read_text(encoding="utf-8")
        self.assertIn("外挂料盘（左）", html_text)
        self.assertIn("chip ext", html_text)
        self.assertIn("ext-tag", html_text)
        self.assertIn("耗材与匹配", html_text)
        self.assertIn("外挂料盘", html_text)
        view = workflow.result_view(self.cfg, job)
        self.assertIn("ams_mapping={'1': 254}", view["next"])
        self.assertIn("bambu_preflight_print(job_id=..., ams_mapping={'1': 254})", view["next"])
        self.assertIn("外挂料盘", view["summary_markdown"])
        self.assertIn("槽位映射：耗材 1 → 外挂料盘（左）（PETG HF · 230–260℃）（slot 254）", view["summary_markdown"])

    def test_auto_switch_external_petg_uses_official_preset(self):
        """外挂料盘是 PETG HF 220–270℃：自动换成官方 PETG HF 预设（温度不再影响选择），并写进卡片。"""
        status = json.loads(json.dumps(EXTERNAL_PETG_STATUS))
        status["vir_slot"][0].update({"nozzle_temp_min": 220, "nozzle_temp_max": 270})
        snap = sync.parse_status(status, model="X2D")
        slice_mock = mock.Mock(side_effect=lambda *a, **kw: self._fake_job("slice-ext-custom"))
        ok_rev = {"ok": True, "errors": [], "warnings": [], "checks": [], "stats": {}}
        with mock.patch.object(workflow.sync, "fetch_snapshot", return_value=snap), \
                mock.patch.object(workflow.S, "slice_model", slice_mock), \
                mock.patch.object(workflow.review, "inspect", return_value=ok_rev), \
                self._patches()["load_env"], self._patches()["extract_preview"], self._patches()["advice"]:
            job = workflow.slice_with_review(self.cfg, model_path=self.model, auto_fix=True)
        self.assertEqual(slice_mock.call_args.kwargs["filaments"],
                         ["Bambu PETG HF @BBL X2D 0.4 nozzle"])
        rep = job["report"]
        self.assertEqual(rep["changes"][0]["to"], "Bambu PETG HF @BBL X2D 0.4 nozzle")
        self.assertIn("220–270℃", rep["changes"][0]["why"])
        self.assertEqual(rep["sync"]["external"][0]["temp_min"], 220)
        self.assertEqual(rep["sync"]["external"][0]["temp_max"], 270)
        ck = rep["sync"]["filament_checks"][0]
        self.assertEqual(ck["printer_temp"], [220, 270])
        self.assertEqual(ck["preset_temp"], [230, 260])
        self.assertNotIn("temp_match", ck)
        html_text = (self.root / "jobs" / "slice-ext-custom" / "card.html").read_text(encoding="utf-8")
        self.assertIn("220–270℃", html_text)
        self.assertIn("打印机参数：220–270℃", html_text)
        md = workflow.result_view(self.cfg, job)["summary_markdown"]
        self.assertIn("PETG HF · 220–270℃", md)

    def test_external_off_config_only_uses_ams(self):
        snap = sync.parse_status(EXTERNAL_PETG_STATUS, model="X2D")
        self.cfg["printers"]["x2d"]["external_spool"] = "off"
        with mock.patch.object(workflow.sync, "fetch_snapshot", return_value=snap), \
                mock.patch.object(workflow.S, "slice_model", mock.Mock()) as slice_mock, \
                self._patches()["load_env"]:
            with self.assertRaises(slicer.SliceError) as ctx:
                workflow.slice_with_review(self.cfg, model_path=self.model, auto_fix=False)
        self.assertIn("external_spool=off", str(ctx.exception))
        slice_mock.assert_not_called()

    def test_invalid_explicit_slot_rejected(self):
        for kw in ({"ams_slot": 99}, {"ams_mapping": {"1": 20}}):
            with self.assertRaises(slicer.SliceError) as ctx:
                workflow.slice_with_review(self.cfg, model_path=self.model, **kw)
            self.assertIn("254", str(ctx.exception))

    def test_preview_fallback_when_slicer_has_no_thumbnail(self):
        """切片 3mf 没缩略图（Linux 无头常见）：自动软件渲染 preview.png，不再报「没有取到预览图」。"""
        self.model.write_text(_ascii_stl(_box_tris(0, 0, 0, 20, 20, 20)), encoding="utf-8")
        snap = sync.parse_status(SAMPLE_STATUS)
        ok_rev = {"ok": True, "errors": [], "warnings": [], "checks": [{"id": "bounds", "label": "范围", "ok": True, "detail": "ok"}], "stats": {}}

        def fake_slice(*a, **kw):
            jd = self.root / "jobs" / "slice-nopv-1" / "input"
            jd.mkdir(parents=True, exist_ok=True)
            (jd / "m.stl").write_bytes(self.model.read_bytes())
            return self._fake_job("slice-nopv-1")

        patches = self._patches()
        with mock.patch.object(workflow.sync, "fetch_snapshot", return_value=snap), \
                mock.patch.object(workflow.S, "slice_model", side_effect=fake_slice), \
                mock.patch.object(workflow.review, "inspect", return_value=ok_rev), \
                mock.patch.object(workflow.review, "extract_preview", return_value=None), \
                patches["load_env"], patches["advice"]:
            job = workflow.slice_with_review(self.cfg, model_path=self.model, auto_fix=False)
        rep = job["report"]
        self.assertEqual(rep["preview"], {"file": "preview.png", "source": "render"})
        png = (self.root / "jobs" / "slice-nopv-1" / "preview.png").read_bytes()
        self.assertTrue(png.startswith(b"\x89PNG\r\n\x1a\n"))
        self.assertNotIn("no_preview", {w.get("id") for w in rep["review"]["warnings"]})
        html_text = (self.root / "jobs" / "slice-nopv-1" / "card.html").read_text(encoding="utf-8")
        self.assertIn("软件渲染预览", html_text)
        self.assertIn("data:image/png;base64,", html_text)

    def test_outside_bed_triggers_arrange_reslice(self):
        snap = sync.parse_status(SAMPLE_STATUS)
        base_rev = {"ok": True, "errors": [], "warnings": [], "checks": [], "stats": {}}
        bad_rev = {"ok": False, "errors": [{"id": "outside_bed", "title": "越界", "detail": "x", "auto_fix": "arrange"}],
                   "warnings": [], "checks": [], "stats": {}}
        slice_mock = mock.Mock(side_effect=lambda *a, **kw: self._fake_job("slice-r-" + str(slice_mock.call_count)))
        with mock.patch.object(workflow.sync, "fetch_snapshot", return_value=snap), \
                mock.patch.object(workflow.S, "slice_model", slice_mock), \
                mock.patch.object(workflow.review, "inspect", side_effect=[bad_rev, base_rev]), \
                self._patches()["load_env"], self._patches()["extract_preview"], self._patches()["advice"]:
            job = workflow.slice_with_review(self.cfg, model_path=self.model, arrange=False, auto_fix=True)
        self.assertEqual(slice_mock.call_count, 2)
        self.assertFalse(slice_mock.call_args_list[0].kwargs["arrange"])
        self.assertTrue(slice_mock.call_args_list[1].kwargs["arrange"])
        self.assertEqual(job["job_id"], "slice-r-2")
        self.assertEqual(job["report"]["changes"][-1]["kind"], "reslice_arrange")
        self.assertEqual(len(job["attempts"]), 2)
        self.assertEqual(job["report"]["status"], "ok")


def _box_tris(x0, y0, z0, x1, y1, z1):
    v = [(x0, y0, z0), (x1, y0, z0), (x1, y1, z0), (x0, y1, z0),
         (x0, y0, z1), (x1, y0, z1), (x1, y1, z1), (x0, y1, z1)]
    faces = [(0, 3, 2, 1), (4, 5, 6, 7), (0, 1, 5, 4), (1, 2, 6, 5), (2, 3, 7, 6), (3, 0, 4, 7)]
    tris = []
    for a, b, c, d in faces:
        tris.append((v[a], v[b], v[c]))
        tris.append((v[a], v[c], v[d]))
    return tris


def _ascii_stl(tris) -> str:
    out = ["solid t"]
    for a, b, c in tris:
        out += ["facet normal 0 0 0", " outer loop",
                f"  vertex {a[0]} {a[1]} {a[2]}", f"  vertex {b[0]} {b[1]} {b[2]}", f"  vertex {c[0]} {c[1]} {c[2]}",
                " endloop", "endfacet"]
    out.append("endsolid t")
    return "\n".join(out) + "\n"


PNG_MAGIC = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16


class SlicerArtifactTests(unittest.TestCase):
    """v0.6.4：核对最终 3MF，而不是只信 job.json / overrides。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.path = self.root / "m.gcode.3mf"
        self.machine = {"nozzle_volume_type": ["Standard", "High Flow"],
                        "default_nozzle_volume_type": ["Standard", "High Flow"],
                        "filament_map": ["2"], "filament_map_mode": "Manual"}

    def tearDown(self):
        self.tmp.cleanup()

    def _write_3mf(self, project=None, model_settings=None, include_project=True):
        if project is None:
            project = {"nozzle_volume_type": ["Standard", "High Flow"],
                       "default_nozzle_volume_type": ["Standard", "High Flow"],
                       "filament_map": ["2"], "filament_map_mode": "Manual"}
        if model_settings is None:
            model_settings = ('<config><plate index="1">'
                              '<metadata key="filament_map_mode" value="Auto For Flush"/>'
                              '<metadata key="filament_maps" value="1"/>'
                              '</plate><plate index="2">'
                              '<metadata key="filament_map_mode" value="Auto For Flush"/>'
                              '<metadata key="filament_maps" value="1"/>'
                              '</plate></config>')
        with zipfile.ZipFile(self.path, "w", zipfile.ZIP_DEFLATED) as zf:
            if include_project:
                zf.writestr("Metadata/project_settings.config", json.dumps(project))
            zf.writestr("Metadata/model_settings.config", model_settings)
            zf.writestr("Metadata/plate_1.gcode", "G1 X1 Y1 E1\n")

    def test_patch_plate_maps_and_audit_final_3mf(self):
        self._write_3mf()
        slicer._patch_plate_filament_maps(self.path, ["2"])
        audit = slicer._audit_nozzle_config(self.path, self.machine)
        self.assertTrue(audit["ok"], audit)
        self.assertEqual(audit["nozzle_volume_type"], ["Standard", "High Flow"])
        self.assertEqual(audit["filament_map"], ["2"])
        self.assertEqual(audit["filament_map_mode"], "Manual")
        with zipfile.ZipFile(self.path) as zf:
            root = ET.fromstring(zf.read("Metadata/model_settings.config"))
            plates = root.findall("plate")
            self.assertEqual(len(plates), 2)
            for plate in plates:
                self.assertEqual(plate.find("metadata[@key='filament_map_mode']").attrib["value"], "Manual")
                self.assertEqual(plate.find("metadata[@key='filament_maps']").attrib["value"], "2")
            self.assertEqual(zf.read("Metadata/plate_1.gcode"), b"G1 X1 Y1 E1\n")

    def test_audit_detects_exported_nozzle_or_map_mismatch(self):
        self._write_3mf(project={"nozzle_volume_type": ["High Flow", "Standard"],
                                 "default_nozzle_volume_type": ["High Flow", "Standard"],
                                 "filament_map": ["1"], "filament_map_mode": "Manual"})
        audit = slicer._audit_nozzle_config(self.path, self.machine)
        self.assertFalse(audit["ok"])
        self.assertTrue(any("nozzle_volume_type" in p for p in audit["problems"]))
        self.assertTrue(any("filament_map 导出" in p for p in audit["problems"]))

    def test_audit_rejects_missing_project_config(self):
        self._write_3mf(include_project=False)
        audit = slicer._audit_nozzle_config(self.path, self.machine)
        self.assertFalse(audit["ok"])
        self.assertTrue(any("无法读取 3MF" in p for p in audit["problems"]))


class ReviewTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.machine = {"printable_area": ["0x0", "256x0", "256x256", "0x256 "], "printable_height": "261"}

    def tearDown(self):
        self.tmp.cleanup()

    def test_printable_limits(self):
        lim = review.printable_limits(self.machine)
        self.assertEqual((lim["x_max"], lim["y_max"], lim["z_max"]), (256.0, 256.0, 261.0))
        self.assertIsNone(review.printable_limits(None))

    def test_overhang_area(self):
        bed = self.root / "bed.stl"
        bed.write_text(_ascii_stl(_box_tris(0, 0, 0, 10, 20, 20)), encoding="utf-8")
        self.assertEqual(review.overhang_stats(bed)["area_mm2"], 0.0)   # 底面贴床，不算悬垂
        floating = self.root / "float.stl"
        floating.write_text(_ascii_stl(_box_tris(0, 0, 10, 10, 10, 20)), encoding="utf-8")
        oh = review.overhang_stats(floating)
        self.assertEqual(oh["area_mm2"], 100.0)
        self.assertEqual(oh["faces"], 2)

    def _make_job_dir(self, bbox):
        jd = self.root / "job"
        jd.mkdir(exist_ok=True)
        with zipfile.ZipFile(jd / "m.gcode.3mf", "w") as zf:
            zf.writestr("Metadata/plate_1.gcode", "G1 X1 Y1 E1\n")
            zf.writestr("Metadata/plate_1.png", PNG_MAGIC)
        (jd / "result.json").write_text(json.dumps({"return_code": 0, "sliced_plates": [{
            "id": 1, "objects": [{"name": "m.stl", "bbox": bbox}], "warning_message": "Test warning"}]}), encoding="utf-8")
        job = {"job_id": "t", "settings": {"plate": 1}, "artifacts": {"gcode_3mf": "m.gcode.3mf"},
               "stats": {"predicted_time_s": 100, "weight_g": 5.0, "filaments": [{"slot": 1, "used_g": 5.0}]}}
        return jd, job

    def test_inspect_flags_outside_bed_and_extracts_preview(self):
        jd, job = self._make_job_dir({"x": 250, "y": 10, "width": 20, "depth": 20, "height": 10})
        stl = self.root / "m.stl"
        stl.write_text(_ascii_stl(_box_tris(0, 0, 0, 20, 20, 10)), encoding="utf-8")
        rev = review.inspect(job, jd, machine_cfg=self.machine, process_cfg={"enable_support": "0"}, model_path=stl)
        self.assertFalse(rev["ok"])
        ids = {e["id"]: e for e in rev["errors"]}
        self.assertIn("outside_bed", ids)
        self.assertEqual(ids["outside_bed"]["auto_fix"], "arrange")
        self.assertIn("slicer_warning", {w["id"] for w in rev["warnings"]})
        self.assertEqual(rev["stats"]["overhang_mm2"], 0.0)
        pv = review.extract_preview(jd / "m.gcode.3mf", 1, jd)
        self.assertIsNotNone(pv)
        self.assertTrue(pv.read_bytes().startswith(b"\x89PNG"))

    def test_inspect_ok_and_overhang_warning(self):
        jd, job = self._make_job_dir({"x": 10, "y": 10, "width": 20, "depth": 20, "height": 10})
        stl = self.root / "m.stl"
        stl.write_text(_ascii_stl(_box_tris(0, 0, 10, 10, 10, 20)), encoding="utf-8")
        rev = review.inspect(job, jd, machine_cfg=self.machine, process_cfg={"enable_support": "0"}, model_path=stl)
        self.assertTrue(rev["ok"])
        self.assertIn("overhang_no_support", {w["id"] for w in rev["warnings"]})
        rev2 = review.inspect(job, jd, machine_cfg=self.machine, process_cfg={"enable_support": "1"}, model_path=stl)
        self.assertNotIn("overhang_no_support", {w["id"] for w in rev2["warnings"]})


class PreviewTests(unittest.TestCase):
    def test_render_stl_preview_png(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            stl = root / "cube.stl"
            stl.write_text(_ascii_stl(_box_tris(0, 0, 0, 20, 20, 20)), encoding="utf-8")
            out = previews.render_preview(stl, root, color="#39C5BB")
            self.assertIsNotNone(out)
            raw = out.read_bytes()
            self.assertTrue(raw.startswith(b"\x89PNG\r\n\x1a\n"))
            w, h = int.from_bytes(raw[16:20], "big"), int.from_bytes(raw[20:24], "big")
            self.assertEqual((w, h), (512, 512))
            self.assertGreater(len(raw), 2000)

    def test_fallback_preview_sources(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            stl = root / "cube.stl"
            stl.write_text(_ascii_stl(_box_tris(0, 0, 0, 10, 10, 10)), encoding="utf-8")
            p, src = previews.fallback_preview(stl, root / "a")
            self.assertIsNotNone(p)
            self.assertEqual(src, "render")
            # 输入 3mf 自带缩略图时优先直接用
            m3 = root / "proj.3mf"
            with zipfile.ZipFile(m3, "w") as zf:
                zf.writestr("Metadata/plate_1.png", PNG_MAGIC)
            p2, src2 = previews.fallback_preview(m3, root / "b")
            self.assertIsNotNone(p2)
            self.assertEqual(src2, "model_3mf")
            # 3mf 几何也能自己渲染（无缩略图时）
            m3b = root / "geom.3mf"
            with zipfile.ZipFile(m3b, "w") as zf:
                zf.writestr("3D/Objects/object_1.model",
                            '<?xml version="1.0"?><model xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02">'
                            '<resources><object id="1"><mesh><vertices>'
                            '<vertex x="0" y="0" z="0"/><vertex x="10" y="0" z="0"/>'
                            '<vertex x="10" y="10" z="0"/><vertex x="0" y="0" z="10"/>'
                            '</vertices><triangles><triangle v1="0" v2="1" v3="2"/>'
                            '<triangle v1="0" v2="1" v3="3"/><triangle v1="1" v2="2" v3="3"/>'
                            '<triangle v1="2" v2="0" v3="3"/></triangles></mesh></object></resources></model>')
            p3, src3 = previews.fallback_preview(m3b, root / "c")
            self.assertIsNotNone(p3)
            self.assertEqual(src3, "render")


class CardTests(unittest.TestCase):
    def test_build_card_escapes_and_embeds_preview(self):
        with tempfile.TemporaryDirectory() as tmp:
            jd = Path(tmp)
            (jd / "preview.png").write_bytes(PNG_MAGIC)
            job = {
                "job_id": "slice-test-1",
                "input": {"name": '<script>alert(1)</script>.stl'},
                "printer": "x2d",
                "settings": {"process_preset": "0.20mm Standard @BBL X2D", "plate": 1,
                             "filament_presets": ["Bambu PLA Basic @BBL X2D 0.4 nozzle"]},
                "stats": {"predicted_time_s": 831, "weight_g": 3.66,
                          "filaments": [{"slot": 1, "used_g": 3.66, "type": "PLA", "color": "#00AE42"}]},
                "report": {
                    "status": "warning", "headline": "有 1 条提醒，请检查后确认", "generated_at": "2026-12-31 18:00:00",
                    "printer": {"key": "x2d", "label": "拓竹 X2D（双喷嘴）", "model": "X2D"},
                    "sync": {"skipped": True, "reason": "打印机离线", "trays": []},
                    "changes": [{"title": "耗材 1 预设已按打印机 AMS 实际材料切换",
                                 "from": "Bambu PLA Basic @BBL X2D 0.4 nozzle",
                                 "to": "Bambu PETG Basic @BBL X2D 0.4 nozzle", "why": "AMS 上装的是 PETG"}],
                    "review": {"ok": True, "errors": [],
                               "warnings": [{"id": "overhang_no_support", "title": "检测到悬垂面但没开支撑", "detail": "约 100 mm²"}],
                               "checks": [{"id": "bounds", "label": "可打印范围", "ok": True, "detail": "全部在范围内"}]},
                    "wiki": {"ok": True, "checked_at": "2026-12-31 18:00:01", "queries": ["X2D 首次打印"],
                             "pages": [{"title": "X2D 首次打印", "url": "https://wiki.bambulab.com/zh/x2d/manual/first-print",
                                        "snippet": "先检查打印板"}],
                             "tips": ["打印前先检查打印板"]},
                },
            }
            meta = card.build_card({}, job, jd, process_cfg={"layer_height": "0.2"},
                                   machine_cfg={"nozzle_diameter": ["0.4", "0.4"]})
            html_text = (jd / "card.html").read_text(encoding="utf-8")
            self.assertEqual(meta["status"], "warning")
            self.assertIn("13 分 51 秒", html_text)
            self.assertIn("data:image/png;base64,", html_text)
            self.assertIn("自动修正", html_text)
            self.assertIn("耗材 1 预设已按打印机 AMS 实际材料切换", html_text)
            self.assertIn("检测到悬垂面但没开支撑", html_text)
            self.assertIn("https://wiki.bambulab.com/zh/x2d/manual/first-print", html_text)
            self.assertIn('<details class="fold"><summary>', html_text)
            self.assertNotIn('<details class="fold" open', html_text)   # 明细默认折叠
            self.assertIn("耗材与匹配", html_text)
            self.assertIn("打印机同步", html_text)
            self.assertIn("检查明细", html_text)
            self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;.stl", html_text)
            self.assertNotIn("<script>alert(1)</script>", html_text)
            md = card.summary_markdown(job)
            self.assertIn("自动修正", md)
            self.assertIn("X2D 首次打印", md)


class WikiTests(unittest.TestCase):
    SAMPLE_HTML = (
        '<html><head><title>X2D 首次打印 | Bambu Lab Wiki</title>'
        '<meta name="description" content="X2D 第一次打印的步骤"></head><body>'
        '<page title="X2D 首次打印" updated-at="2026-12-07T07:50:08.012Z">'
        '<template slot="contents"><div>'
        '<h2 id="a" class="toc-header"><a class="toc-anchor">¶</a> 打印前</h2>'
        '<p>先清洁打印板。</p><ul><li>检查 AMS 耗材</li><li> </li></ul>'
        '<script>var x = 1;</script></div></template></page></body></html>'
    )

    def test_extract_article(self):
        art = wiki.extract_article(self.SAMPLE_HTML)
        self.assertEqual(art["title"], "X2D 首次打印")
        self.assertEqual(art["description"], "X2D 第一次打印的步骤")
        self.assertTrue(art["updated_at"].startswith("2026-12-07"))
        self.assertIn("## 打印前", art["text"])
        self.assertIn("先清洁打印板", art["text"])
        self.assertIn("- 检查 AMS 耗材", art["text"])
        self.assertNotIn("¶", art["text"])
        self.assertNotIn("var x", art["text"])
        self.assertFalse(any(ln.strip() == "-" for ln in art["text"].splitlines()))

    def test_normalize_url_limits_host(self):
        self.assertEqual(wiki.normalize_url("x2d/manual/first-print", "zh"),
                         "https://wiki.bambulab.com/zh/x2d/manual/first-print")
        self.assertEqual(wiki.normalize_url("https://wiki.bambulab.com/en/x1/manual/intro-x1?x=1", "zh"),
                         "https://wiki.bambulab.com/en/x1/manual/intro-x1?x=1")
        with self.assertRaises(ValueError):
            wiki.normalize_url("https://evil.example.com/zh/x", "zh")

    def test_advice_disabled_and_exception_are_graceful(self):
        r = wiki.advice({"wiki": {"enabled": False}}, "slice", model="X2D", material="PLA")
        self.assertFalse(r["ok"])
        self.assertIn("enabled=false", r["reason"])
        with mock.patch.object(wiki, "search", side_effect=RuntimeError("boom")):
            r = wiki.advice({"wiki": {"enabled": True, "lang": "zh"}}, "slice", model="X2D", material="PLA")
        self.assertFalse(r["ok"])
        self.assertIn("boom", r["reason"])

    def test_advice_with_mocked_search_and_page(self):
        hit = {"ok": True, "total": 1, "results": [{
            "title": "X2D 首次打印", "path": "x2d/manual/first-print", "locale": "zh",
            "url": "https://wiki.bambulab.com/zh/x2d/manual/first-print", "description": "首次打印"}]}
        page = {"ok": True, "title": "X2D 首次打印", "updated_at": "2026-12-07",
                "text": "## 打印前\n- 打印前请用热水清洁打印板，X2D 首层更稳\n- 建议确认 AMS 耗材与切片一致 X2D\n- 其他内容 PLA"}
        with mock.patch.object(wiki, "search", return_value=hit), mock.patch.object(wiki, "read_page", return_value=page):
            r = wiki.advice({"wiki": {"enabled": True, "lang": "zh", "max_pages": 2}}, "slice", model="X2D", material="PLA")
        self.assertTrue(r["ok"])
        self.assertEqual(r["queries"], ["X2D 首次打印"])
        self.assertEqual(len(r["pages"]), 2)          # 机型页 + PLA 耗材指南页
        self.assertEqual(r["pages"][0]["url"], "https://wiki.bambulab.com/zh/x2d/manual/first-print")
        self.assertEqual(r["pages"][1]["url"], "https://wiki.bambulab.com/zh/filament/pla")
        self.assertTrue(any("清洁打印板" in t for t in r["tips"]))

    def test_mcp_wiki_tools_respond_gracefully_when_disabled(self):
        with tempfile.TemporaryDirectory() as home:
            cfg = {"server": {"host": "127.0.0.1", "port": 0, "token": "t"},
                   "wiki": {"enabled": False}, "printers": {}, "printer_sync": {"enabled": False},
                   "jobs_dir": str(Path(home) / "jobs")}
            srv = mcpserver.make_server(cfg, "127.0.0.1", 0, quiet=True)
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            try:
                base = f"http://127.0.0.1:{srv.server_address[1]}/mcp"

                def call(name, args):
                    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}}
                    req = urllib.request.Request(base, data=json.dumps(body).encode(), method="POST", headers={
                        "Content-Type": "application/json", "Authorization": "Bearer t"})
                    with urllib.request.urlopen(req, timeout=20) as r:
                        res = json.loads(r.read().decode())["result"]
                    return res.get("isError"), json.loads(res["content"][0]["text"])

                err, res = call("bambu_wiki_search", {"query": "PLA"})
                self.assertFalse(err)
                self.assertFalse(res["ok"])
                self.assertIn("enabled=false", res["reason"])
                err, res = call("bambu_wiki_read", {"path_or_url": "x2d/manual/first-print"})
                self.assertFalse(err)
                self.assertFalse(res["ok"])
            finally:
                srv.shutdown()
                srv.server_close()


if __name__ == "__main__":
    unittest.main()
