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
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from types import SimpleNamespace  # noqa: E402

from bambu_muse import card, cloud, config as C, mcpserver, protocol, review, slicer, sync, wiki, workflow  # noqa: E402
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
        cfg["wiki"]["enabled"] = False          # 单测不联网
        cfg["printer_sync"]["enabled"] = False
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
        self.assertTrue({"bambu_slice", "bambu_print", "bambu_status", "bambu_doctor", "bambu_engine_call",
                         "bambu_wiki_search", "bambu_wiki_read"} <= names)
        self.assertEqual(len(names), 17)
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
            {"id": "2", "tray_type": "PETG", "tray_sub_brands": "PETG HF", "tray_color": "FFFFFFFF", "remain": 5},
            {"id": "3", "tray_type": "", "tray_color": "00000000", "remain": -1}]},
    ]},
    "device": {"nozzle": {"info": [{"id": 0, "diameter": 0.4}, {"id": 1, "diameter": 0.4}]}},
}


def make_sync_profiles(root: Path) -> Path:
    bbl = root / "profiles" / "BBL"
    for kind in ("machine", "process", "filament"):
        (bbl / kind).mkdir(parents=True, exist_ok=True)

    def fil(name, ftype):
        fn = name.replace(" ", "_").replace("@", "at").replace(".", "_") + ".json"
        (bbl / "filament" / fn).write_text(
            json.dumps({"name": name, "type": "filament", "instantiation": True, "filament_type": [ftype]}, ensure_ascii=False),
            encoding="utf-8")

    fil("Bambu PLA Basic @BBL X2D 0.4 nozzle", "PLA")
    fil("Bambu PETG Basic @BBL X2D 0.4 nozzle", "PETG")
    fil("Bambu PETG Basic @BBL X2D 0.2 nozzle", "PETG")
    fil("Generic PETG @BBL X2D 0.4 nozzle", "PETG")
    fil("Bambu PETG Basic @BBL A1", "PETG")
    fil("Bambu PLA Basic @BBL A1", "PLA")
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
        {"id": "2", "tray_type": "PETG", "tray_sub_brands": "PETG HF", "tray_color": "000000FF", "remain": 55}]}]},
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

    def test_auto_switch_filament_preset_from_ams_material(self):
        snap = sync.parse_status(PETG_ONLY_STATUS)
        slice_mock = mock.Mock(side_effect=lambda *a, **kw: self._fake_job("slice-auto-1"))
        ok_rev = {"ok": True, "errors": [], "warnings": [], "checks": [], "stats": {}}
        with mock.patch.object(workflow.sync, "fetch_snapshot", return_value=snap), \
                mock.patch.object(workflow.S, "slice_model", slice_mock), \
                mock.patch.object(workflow.review, "inspect", return_value=ok_rev), \
                self._patches()["load_env"], self._patches()["extract_preview"], self._patches()["advice"]:
            job = workflow.slice_with_review(self.cfg, model_path=self.model, auto_fix=True)
        self.assertEqual(slice_mock.call_args.kwargs["filaments"], ["Bambu PETG Basic @BBL X2D 0.4 nozzle"])
        rep = job["report"]
        self.assertEqual(rep["changes"][0]["kind"], "filament_auto_switch")
        self.assertEqual(rep["changes"][0]["from"], "Bambu PLA Basic @BBL X2D 0.4 nozzle")
        self.assertEqual(rep["changes"][0]["to"], "Bambu PETG Basic @BBL X2D 0.4 nozzle")
        self.assertEqual(rep["ams_mapping"], {"1": 6})
        self.assertEqual(rep["status"], "ok")
        self.assertTrue((self.root / "jobs" / "slice-auto-1" / "card.html").is_file())
        self.assertTrue((self.root / "jobs" / "slice-auto-1" / "job.json").is_file())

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
