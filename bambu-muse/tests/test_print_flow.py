"""预检和起打约束。只使用本地任务目录和模拟引擎。"""
import hashlib
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from bambu_muse import cloud, jobs, mcpserver as server, sync


class PrintFlowTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = patch.dict(os.environ, {"BAMBU_MUSE_HOME": tmp.name})
        env.start()
        self.addCleanup(env.stop)
        self.addCleanup(cloud.close_engine)
        self.cfg = {"jobs_dir": tmp.name, "printers": {"x2d": {"engine_id": "machine-1", "model": "X2D"}},
                    "default_printer": "x2d", "wiki": {"enabled": False},
                    "engine": {"node": sys.executable, "entry": "fake_engine.py",
                               "dir": str(Path(__file__).resolve().parent)}}
        self.path = jobs.job_dir(self.cfg, "test") / "model.gcode.3mf"
        self.path.write_bytes(b"sample")
        self.job = {"job_id": "test", "printer": "x2d", "status": "sliced", "settings": {"plate": 2},
                    "artifacts": {"gcode_3mf": self.path.name,
                                  "gcode_3mf_sha256": hashlib.sha256(b"sample").hexdigest()},
                    "report": {"status": "warning", "ams_mapping": {"1": 255}}}
        jobs.save(self.cfg, self.job)

    def preflight(self, **opts):
        return server.t_preflight(self.cfg, {"job_id": "test", **opts})

    def submit(self, **opts):
        return server.t_print(self.cfg, {"job_id": "test", "confirm": True, **opts})

    def test_explicit_preview_reuses_exact_preflight_settings(self):
        pre = self.preflight(printer="x2d")
        expected = {"file": str(self.path), "plate": 2, "printer": "machine-1", "ams_mapping": {"1": 255}}
        self.assertEqual(pre["structured"]["echo"], expected)
        result = self.submit(preview_id=pre["preview_id"])
        self.assertEqual(result["structured"]["echo"], expected | {"preview_id": pre["preview_id"]})
        self.assertEqual(pre["structured"]["pid"], result["structured"]["pid"])
        self.assertIsNone(jobs.load(self.cfg, "test")["print"]["preflight"])

    def test_zero_slot_and_job_only(self):
        self.job["report"]["ams_mapping"] = {"1": 0}
        jobs.save(self.cfg, self.job)
        self.preflight()
        echo = self.submit()["structured"]["echo"]
        self.assertEqual(echo["ams_slot"], 0)
        self.assertNotIn("ams_mapping", echo)

    def test_all_plates_job_requires_an_actual_plate_and_binds_it(self):
        self.job["settings"]["plate"] = 0
        self.job["artifacts"]["plate_gcode_entries"] = ["Metadata/plate_2.gcode", "Metadata/plate_10.gcode"]
        jobs.save(self.cfg, self.job)
        with patch.object(server, "_engine_call") as send:
            for options in ({}, {"plate": 0}, {"plate": 1}, {"plate": 3}):
                with self.subTest(options=options), self.assertRaises(server.ToolError):
                    self.preflight(**options)
            send.assert_not_called()
        self.preflight(plate=10)
        with self.assertRaises(server.ToolError):
            self.submit(plate=2)
        self.assertEqual(self.submit()["structured"]["echo"]["plate"], 10)

    def test_reconfigured_printer_requires_new_preflight(self):
        self.preflight()
        self.cfg["printers"]["x2d"]["engine_id"] = "machine-2"
        with patch.object(server, "_engine_call") as send:
            with self.assertRaisesRegex(server.ToolError, "printer"):
                self.submit()
            send.assert_not_called()

    def test_missing_legacy_file_without_hash_rejected_locally(self):
        del self.job["artifacts"]["gcode_3mf_sha256"]
        self.job["artifacts"]["gcode_3mf"] = "absent.3mf"
        jobs.save(self.cfg, self.job)
        with patch.object(server, "_engine_call") as send:
            for step in (self.preflight, self.submit):
                with self.assertRaisesRegex(server.ToolError, "文件不存在"):
                    step()
            send.assert_not_called()

    def test_nested_id_and_multicolor_mapping(self):
        self.job["report"]["ams_mapping"] = {"1": 0, "2": 254}
        jobs.save(self.cfg, self.job)
        pre = self.preflight()
        echo = self.submit(arguments={"preview_id": pre["preview_id"], "extra_option": True})["structured"]["echo"]
        self.assertEqual(echo["ams_mapping"], {"1": 0, "2": 254})
        self.assertTrue(echo["extra_option"])

    def test_newer_preview_cannot_be_replaced_or_used_implicitly_for_an_old_id(self):
        old = self.preflight()["preview_id"]
        latest = self.preflight()["preview_id"]
        with patch.object(server, "_engine_call") as send:
            for opts in ({"preview_id": old}, {"arguments": {"preview_id": old}},
                         {"preview_id": latest, "arguments": {"preview_id": old}}):
                with self.subTest(opts=opts), self.assertRaisesRegex(server.ToolError, "preview_id"):
                    self.submit(**opts)
            send.assert_not_called()
        self.assertEqual(self.submit()["structured"]["echo"]["preview_id"], latest)

    def test_conflicts_rejected_without_consuming_the_preview(self):
        self.preflight()
        with patch.object(server, "_engine_call") as send:
            for bad in ({"printer": "other"}, {"ams_slot": 0}, {"ams_mapping": {"1": 254}}, {"plate": 1},
                        {"file": "other.gcode.3mf"}, {"confirm": 1}, {"confirm": False}):
                with self.subTest(bad=bad), self.assertRaises(server.ToolError):
                    self.submit(**bad)
                if "confirm" not in bad:
                    with self.assertRaises(server.ToolError):
                        self.submit(arguments=bad)
            send.assert_not_called()
        self.assertTrue(self.submit()["ok"])

    def test_failed_or_incomplete_preflight_revokes_older_id(self):
        cases = [{"ok": True, "text": "no preview"}, {"ok": True, "structured": {"preview_id": "  "}},
                 {"ok": False, "structured": {"preview_id": "invalid"}},
                 {"ok": True, "text": '{"ok":false,"preview_id":"invalid"}'},
                 {"ok": True, "structured": {"success": False, "preview_id": "invalid"}}]
        for result in cases:
            old = self.preflight()["preview_id"]
            with self.subTest(result=result), patch.object(server, "_engine_call", return_value=result) as send:
                with self.assertRaisesRegex(server.ToolError, "preview_id"):
                    self.preflight()
                with self.assertRaises(server.ToolError):
                    self.submit()
                with self.assertRaises(server.ToolError):
                    self.submit(preview_id=old)
                send.assert_called_once()

    def test_preflight_timeout_invalidates_cache(self):
        self.preflight()
        with patch.object(server, "_engine_call", side_effect=server.ToolError("超时")) as send:
            with self.assertRaisesRegex(server.ToolError, "超时"):
                self.preflight()
            with self.assertRaisesRegex(server.ToolError, "preview_id"):
                self.submit()
            send.assert_called_once()

    def test_invalid_new_preflight_cannot_fall_back_to_earlier_selection(self):
        old = self.preflight()["preview_id"]
        with patch.object(server, "_engine_call") as send:
            with self.assertRaises(server.ToolError):
                self.preflight(plate=0)
            with self.assertRaises(server.ToolError):
                self.submit(preview_id=old)
            send.assert_not_called()

    def test_empty_print_receipt_is_unconfirmed(self):
        self.preflight()
        with patch.object(cloud.Engine, "call", return_value={}):
            result = self.submit()
        self.assertTrue(result["isError"])
        self.assertFalse(result["ok"])
        self.assertIn("bambu_status", result["text"])

    def test_timeout_and_unknown_never_replay(self):
        for response in (server.ToolError("超时"), {"ok": True, "structured": {"print_outcome": "unknown"}}):
            pv = self.preflight()["preview_id"]
            with patch.object(server, "_engine_call", side_effect=[response]) as send:
                if isinstance(response, Exception):
                    with self.assertRaisesRegex(server.ToolError, "bambu_status"):
                        self.submit()
                else:
                    self.assertEqual(self.submit()["structured"]["print_outcome"], "unknown")
                with self.assertRaisesRegex(server.ToolError, "bambu_status"):
                    self.submit(preview_id=pv)
                send.assert_called_once()

    def test_only_one_concurrent_submission_reaches_engine(self):
        pv = self.preflight()["preview_id"]

        def request(i):
            try:
                self.submit(**({"preview_id": pv} if i % 2 else {}))
                return True
            except server.ToolError:
                return False

        with (patch.object(server, "_engine_call", return_value={"ok": True, "structured": {"print_outcome": "submitted"}}) as send,
              ThreadPoolExecutor(max_workers=6) as pool):
            self.assertEqual(sum(pool.map(request, range(12))), 1)
            send.assert_called_once()

    def test_bad_or_conflicting_preflight_options_do_not_reach_engine(self):
        with patch.object(server, "_engine_call") as send:
            for opts in ({"ams_slot": 255}, {"ams_slot": 0, "ams_mapping": {"1": 0}}, {"plate": 0},
                         {"ams_mapping": {"1": 1.5}}, {"arguments": {"file": "other.3mf"}},
                         {"printer": "other"}, {"plate": 3}, {"ams_mapping": {"1": 254}},
                         {"preview_id": "prior"}):
                with self.subTest(opts=opts), self.assertRaises(server.ToolError):
                    self.preflight(**opts)
            send.assert_not_called()

    def test_wrong_artifact_and_unfinished_or_failed_review_block_both_steps(self):
        with patch.object(server, "_engine_call") as send:
            for change in ({"status": "reviewing"}, {"report": {"status": "error"}},
                           {"report": {"review": {"errors": ["empty"]}}},
                           {"settings": {"nozzle_audit": {"ok": False}}}):
                jobs.save(self.cfg, self.job | change)
                for step in (self.preflight, self.submit):
                    with self.subTest(change=change), self.assertRaises(server.ToolError):
                        step()
            send.assert_not_called()
        jobs.save(self.cfg, self.job)
        self.preflight()
        self.path.write_bytes(b"edited")
        with patch.object(server, "_engine_call") as send:
            for step in (self.preflight, self.submit):
                with self.assertRaisesRegex(server.ToolError, "已被修改"):
                    step()
            send.assert_not_called()

    def test_preview_formats_and_failed_embedded_json(self):
        for result in ({"structured": {"previewId": "pv-1"}}, {"structured": {"echo": {"preview_id": "pv-1"}}},
                       {"text": 'ok: {"previewId":"pv-1"}'}, {"text": 'preview_id=pv-1'}):
            self.assertEqual(server._extract_preview_id(result), "pv-1")
        for result in ({"structured": {"preview_id": "null"}}, {"structured": {"previewId": "x", "error": "no"}},
                       {"text": 'failed: {"success":false,"preview_id":"old"}'}, {"text": 'preview_id: null'},
                       {"text": "preview_id: old\npreview_id: new"},
                       {"text": "preview_id: old", "structured": {"preview_id": "new"}}):
            self.assertFalse(server._extract_preview_id(result))

    def test_mcp_errors_keep_print_outcome(self):
        for state in ("unknown", "rejected", "not_sent"):
            self.preflight()
            raw = {"isError": state == "unknown", "structuredContent": {"success": False, "print_outcome": state}}
            with patch.object(cloud.Engine, "call", return_value=raw):
                result = server.handle_jsonrpc(self.cfg, {"id": 1, "method": "tools/call", "params": {
                    "name": "bambu_print", "arguments": {"job_id": "test", "confirm": True}}})["result"]
            self.assertTrue(result["isError"])
            body = result["structuredContent"]
            self.assertFalse(body["ok"])
            self.assertEqual(body["structured"]["print_outcome"], state)
            if state == "unknown":
                self.assertIn("bambu_status", result["content"][0]["text"])

    def test_mixed_media_preflight_retains_id(self):
        raw = {"content": [{"type": "image", "data": "AA==", "mimeType": "image/png"}],
               "structuredContent": {"previewId": "mixed"}}
        with patch.object(cloud.Engine, "call", return_value=raw):
            result = server._content_payload(self.preflight())
        self.assertEqual(result["structuredContent"]["preview_id"], "mixed")
        self.assertEqual(result["content"][0]["type"], "image")

    def test_legacy_cache_cannot_redirect_printer(self):
        self.job["print"] = {"preflight": {"preview_id": "old", "file": str(self.path), "ams_mapping": {"1": 255}}}
        jobs.save(self.cfg, self.job)
        with patch.object(server, "_engine_call") as send:
            with self.assertRaises(server.ToolError):
                self.submit(printer="other", plate=3)
            send.assert_not_called()

    def test_status_reads_structured_content_once_using_engine_id(self):
        raw = {"structuredContent": {"print": {"gcode_state": "IDLE", "vir_slot": [
            {"id": "255", "tray_type": "PLA"}]}}}
        with (patch.object(cloud.Engine, "call", return_value=raw) as call,
              patch.object(server, "_env", side_effect=server.ToolError("No Studio"))):
            out = server.t_status(self.cfg, {"printer": "x2d"})
            call.assert_called_once_with("get_status", {"format": "json", "printer": "machine-1"})
            snap = sync.fetch_snapshot(self.cfg, "x2d")
        self.assertEqual(out["spools"]["external"][0]["slot"], 255)
        self.assertEqual(out["spools"]["state"], snap["state"])
