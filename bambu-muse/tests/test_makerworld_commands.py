"""检查 MakerWorld 的两个入口及下载后衔接，全程使用模拟服务。"""
import io
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

from bambu_muse import __main__ as cli, makerworld as mw, mcpserver as server


URL = "https://makerworld.com/en/models/42-desk-box"
MODEL = {"title": "桌面收纳盒", "design_id": 42, "author": "Tester", "license": "BY", "url": URL}
SEARCH = {"ok": True, "region": "global", "query": "收纳盒", "total": 1, "results": [MODEL]}
INFO = {**MODEL, "ok": True, "region": "global", "selected_instance_id": None,
        "profiles": [{"instance_id": 71, "title": "快速", "printers": ["A1", "P1S"], "default": True,
                      "weight_g": 28, "time_s": 1350, "plate_count": 1, "need_ams": False, "nozzle_mm": 0.4},
                     {"instance_id": 72, "title": "双色", "need_ams": True, "printers": []}]}
CHOICE = {**INFO, "ok": False, "needs_selection": True, "reason": "请先选择打印配置。"}
PATH = "/sample/desk-box.3mf"
DOWNLOADED = {**MODEL, "ok": True, "instance_id": 71, "model_path": PATH, "bytes": 100, "sha256": "f" * 64,
              "slice_args": {"model_path": PATH, "arrange": False}}


class MakerWorldCommandTests(unittest.TestCase):
    def setUp(self):
        self.cfg = {"engine": {"enabled": False}}
        log = patch.object(server, "_log_line")
        log.start()
        self.addCleanup(log.stop)

    def call(self, name, **args):
        return server.handle_jsonrpc(self.cfg, {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                               "params": {"name": name, "arguments": args}})["result"]

    def command(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with patch.object(cli, "_cfg", return_value=self.cfg), redirect_stdout(out), redirect_stderr(err):
            code = cli.main(["makerworld", *argv])
        return code, out.getvalue(), err.getvalue()

    def test_tool_schemas(self):
        tools = server.handle_jsonrpc(self.cfg, {"id": 1, "method": "tools/list"})["result"]["tools"]
        schemas = {t["name"]: t["inputSchema"] for t in tools}
        for name, required in (("search", "query"), ("info", "model"), ("download", "model")):
            schema = schemas["bambu_makerworld_" + name]
            self.assertEqual(schema["required"], [required])
            self.assertEqual(schema["properties"]["region"]["enum"], ["cn", "global"])
        self.assertEqual(schemas["bambu_makerworld_download"]["properties"]["instance_id"]["minimum"], 1)

    def test_search_to_info(self):
        with patch.object(mw, "search", return_value=SEARCH) as search, patch.object(mw, "info", return_value=INFO) as info:
            result = self.call("bambu_makerworld_search", query="收纳盒", region="global", limit=5, offset=10)
            search.assert_called_once_with(self.cfg, "收纳盒", region="global", limit=5, offset=10)
            url = result["structuredContent"]["results"][0]["url"]
            details = self.call("bambu_makerworld_info", model=url)
            info.assert_called_once_with(self.cfg, URL, region=None)
            self.assertEqual(details["structuredContent"], INFO)
            self.assertEqual(json.loads(details["content"][0]["text"]), INFO)

    def test_unselected_profiles_are_structured_not_a_completed_download(self):
        with patch.object(mw, "download", return_value=CHOICE) as download:
            result = self.call("bambu_makerworld_download", model="42", region="global")
        download.assert_called_once_with(self.cfg, "42", region="global", instance_id=None)
        self.assertFalse(result["isError"])
        self.assertEqual(result["structuredContent"], CHOICE)
        self.assertNotIn("model_path", result["structuredContent"])

    def test_download_only_and_separate_slice(self):
        with (patch.object(mw, "download", return_value=DOWNLOADED) as download,
              patch.object(server.W, "slice_with_review") as sliced,
              patch.object(server.W, "result_view", return_value={"job_id": "job"}),
              patch.object(server, "_engine_call") as engine):
            result = self.call("bambu_makerworld_download", model=URL, instance_id=71)
            download.assert_called_once_with(self.cfg, URL, region=None, instance_id=71)
            self.assertFalse(result["isError"])
            sliced.assert_not_called()
            view = self.call("bambu_slice", **result["structuredContent"]["slice_args"], plate=0, ams_slot=0)
            self.assertEqual(view["structuredContent"]["job_id"], "job")
            self.assertEqual(sliced.call_args.kwargs["model_path"], PATH)
            self.assertFalse(sliced.call_args.kwargs["arrange"])
            self.assertEqual(sliced.call_args.kwargs["plate"], 0)
            self.assertEqual(sliced.call_args.kwargs["ams_slot"], 0)
            engine.assert_not_called()

    def test_makerworld_error(self):
        with patch.object(mw, "download", side_effect=mw.MakerWorldError("需要登录")):
            result = self.call("bambu_makerworld_download", model=URL)
            self.assertTrue(result["isError"])
            self.assertIn("需要登录", result["content"][0]["text"])
            self.assertNotIn("内部错误", result["content"][0]["text"])
            code, out, err = self.command("download", URL)
            self.assertEqual((code, out), (1, ""))
            self.assertIn("需要登录", err)
            code, out, err = self.command("download", URL, "--json")
            self.assertEqual((code, json.loads(out), err), (1, {"ok": False, "reason": "需要登录"}, ""))

    def test_cli_search_paging_and_url_info(self):
        with patch.object(mw, "search", return_value=SEARCH) as search, patch.object(mw, "info", return_value=INFO) as info:
            code, out, err = self.command("search", "收纳盒", "--region", "global", "--limit", "3", "--offset", "10")
            self.assertEqual((code, err), (0, ""))
            self.assertIn(URL, out)
            search.assert_called_once_with(self.cfg, "收纳盒", region="global", limit=3, offset=10)
            code, out, err = self.command("info", URL, "--json")
            self.assertEqual((code, json.loads(out), err), (0, INFO, ""))
            info.assert_called_once_with(self.cfg, URL, region=None)

    def test_cli_needs_selection(self):
        with patch.object(mw, "download", return_value=CHOICE):
            code, out, err = self.command("download", URL)
            self.assertEqual((code, err), (2, ""))
            for item in ("[71]", "[72]", "A1", "P1S", "0.4 mm 喷嘴", "28 g", "22 分 30 秒", "需要 AMS", "--instance-id"):
                self.assertIn(item, out)
            self.assertNotIn("已下载", out)
            code, out, err = self.command("download", URL, "--json")
            self.assertEqual((code, json.loads(out), err), (2, CHOICE, ""))

    def test_cli_selected_download(self):
        with patch.object(mw, "download", return_value=DOWNLOADED) as download:
            code, out, err = self.command("download", "42", "--region", "global", "--instance-id", "71")
            self.assertEqual((code, err), (0, ""))
            download.assert_called_once_with(self.cfg, "42", region="global", instance_id=71)
            self.assertIn(PATH, out)
            self.assertIn(DOWNLOADED["sha256"], out)
