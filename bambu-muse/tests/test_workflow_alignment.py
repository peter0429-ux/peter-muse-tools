"""离线回归测试，使用真实状态解析、核对和选料逻辑。"""
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from zipfile import ZipFile

from bambu_muse import jobs, mcpserver, slicer, sync, workflow


PLA = "Bambu PLA Basic @BBL X2D"
PETG = "Bambu PETG HF @BBL X2D"
MODEL = Path(__file__).resolve().parents[1] / "samples" / "cube_20mm.stl"


class AlignmentTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.printer = {"model": "X2D", "machine_preset": "machine", "process_preset": "standard",
                        "filament_preset": PLA}
        self.cfg = {"jobs_dir": tmp.name, "printers": {"x2d": self.printer}}
        self.machine = {"nozzle_diameter": ["0.4", "0.4"]}
        presets = {"machine": {"machine": self.machine}, "process": {"standard": {}},
                   "filament": {PLA: {"filament_type": ["PLA"]}, PETG: {"filament_type": ["PETG"]}}}
        self.lib = SimpleNamespace(list=lambda kind: list(presets[kind]),
                                   resolve=lambda kind, name: presets[kind][name])
        self.raw = {"gcode_state": "IDLE",
                    "ams": {"ams": [{"id": "0", "tray": [{"id": "0", "tray_type": "PETG"}]}]},
                    "vir_slot": [{"id": "254", "tray_type": "PLA"}, {"id": "255", "tray_type": "PETG"}],
                    "device": {"nozzle": {"info": [{"id": 0, "diameter": 0.4, "type": "HS01"},
                                                   {"id": 1, "diameter": 0.4, "type": "HS01"}]}}}

    def _slice(self, **options):
        snap = sync.parse_status(self.raw, model=self.printer["model"])

        def fake_slice(cfg, **kwargs):
            self.args = kwargs
            self.assertTrue(kwargs["review_pending"])
            return jobs.save(cfg, {"job_id": "test", "status": "reviewing", "printer": "x2d",
                                   "settings": {"filament_presets": kwargs["filaments"]},
                                   "artifacts": {"gcode_3mf": "test.gcode.3mf"}})

        def inspect(job, folder, **kwargs):
            self.assertEqual(jobs.load(self.cfg, job["job_id"])["status"], "reviewing")
            self.review_cfg = kwargs["machine_cfg"]
            return {"ok": True, "errors": [], "warnings": []}

        with (patch.object(slicer, "load_env", return_value=(None, self.lib)),
              patch.object(sync, "fetch_snapshot", return_value=snap),
              patch.object(slicer, "slice_model", side_effect=fake_slice),
              patch.object(workflow.review, "inspect", side_effect=inspect),
              patch.object(workflow.review, "extract_preview", return_value=Path("preview.png"))):
            job = workflow.slice_with_review(self.cfg, model_path=MODEL, wiki_enabled=False, **options)
        saved = jobs.load(self.cfg, job["job_id"])
        self.assertEqual(saved["status"], "sliced")
        self.assertEqual(saved["report"], job["report"])
        return job["report"]

    def test_explicit_ams_zero_switches_material_in_place(self):
        report = self._slice(ams_slot=0)
        self.assertEqual(self.args["filaments"], [PETG])
        self.assertEqual(report["ams_mapping"], {"1": 0})
        self.assertEqual(report["changes"][0]["slot"], 0)
        self.assertEqual(self.args["machine_overrides"]["filament_map"], ["1"])

    def test_invalid_or_conflicting_slots_are_not_silently_reassigned(self):
        for options in ({"ams_slot": False}, {"ams_slot": 1.8}, {"ams_mapping": {"2": 254}},
                        {"ams_mapping": {"0": 1}}, {"ams_mapping": [0]},
                        {"ams_slot": 0, "ams_mapping": {"1": 254}}):
            with self.subTest(options=options), self.assertRaises(slicer.SliceError):
                self._slice(**options)

    def test_all_plates_mcp_to_card_and_preflight(self):
        def export(args, cwd, **kwargs):
            self.assertEqual(args[args.index("--slice") + 1], "0")
            path = Path(cwd)
            settings = (path / "settings" / "machine.json").read_bytes()
            rows = []
            with ZipFile(path / "out.3mf", "w") as archive:
                archive.writestr("Metadata/project_settings.config", settings)
                archive.writestr("Metadata/model_settings.config", "<config><plate/><plate/></config>")
                for n in (10, 2):
                    archive.writestr(f"Metadata/plate_{n}.gcode", "G1 X10 Y10 E1")
                    archive.writestr(f"Metadata/plate_{n}.png", b"\x89PNG\r\n\x1a\n" + str(n).encode())
                    rows.append({"id": n, "objects": [{"name": str(n)}], "total_predication": 10 * n,
                                 "filaments": [{"id": 1, "total_used_g": n}]})
            (path / "result.json").write_text(json.dumps({"sliced_plates": rows}), encoding="utf-8")
            return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")

        self.cfg["wiki"] = {"enabled": False}
        snap = sync.parse_status(self.raw, model="X2D")
        studio = SimpleNamespace(cmd=["fake-studio"])
        with (patch.object(slicer, "load_env", return_value=(studio, self.lib)),
              patch.object(sync, "fetch_snapshot", return_value=snap),
              patch.object(slicer, "run_prefix", return_value=[]),
              patch.object(slicer.subprocess, "run", side_effect=export)):
            view = mcpserver.t_slice(self.cfg, {"model_path": str(MODEL), "ams_slot": 254,
                                               "plate": 0, "wiki": False})["structured"]
        self.assertEqual(view["plate"], 0)
        self.assertEqual(view["weight_g"], 12)
        self.assertEqual(view["report"]["preview"]["plate"], 2)
        self.assertIn("全部盘合计", view["summary_markdown"])
        html = Path(view["abs_card_html"]).read_text(encoding="utf-8")
        self.assertIn("第 2 盘预览", html)
        self.assertIn("全部盘合计", html)
        with patch.object(mcpserver, "_engine_call", return_value={"structured": {"preview_id": "pv"}}) as send:
            mcpserver.t_preflight(self.cfg, {"job_id": view["job_id"], "plate": 10})
        self.assertEqual(send.call_args.args[2]["plate"], 10)

    def test_explicit_external_still_allowed_when_automatic_matching_is_off(self):
        self.printer["external_spool"] = "off"
        report = self._slice(ams_mapping={"1": 255})
        self.assertEqual(self.args["filaments"], [PETG])
        self.assertEqual(report["ams_mapping"], {"1": 255})
        self.assertEqual(report["changes"][0]["slot"], 255)
        self.assertEqual(self.args["machine_overrides"]["filament_map"], ["2"])
        self.assertEqual(self._slice()["ams_mapping"], {"1": 0})

    def test_matching_direction_is_pinned_without_a_false_mismatch(self):
        report = self._slice(ams_slot=254)
        expected = {"filament_map": ["1"], "filament_map_mode": "Manual"}
        self.assertEqual(self.args["machine_overrides"], expected)
        self.assertEqual(report["machine_overrides"], expected)
        self.assertEqual(report["sync"]["machine_overrides"], expected)
        self.assertEqual(self.review_cfg, self.machine | expected)
        self.assertNotIn("filament_map", self.machine)
        self.assertEqual(report["changes"], [])

    def test_full_vector_replaces_automatic_or_short_map(self):
        self.machine.update(filament_map=[1], filament_map_mode="Auto For Flush")
        report = self._slice(filaments=[PLA, PETG], ams_mapping={"2": 0, "1": 254})
        self.assertEqual(report["machine_overrides"], {"filament_map": ["1", "1"], "filament_map_mode": "Manual"})
        self.assertEqual(report["changes"], [])

    def test_default_left_assignment_reaches_real_archive_audit(self):
        def export(*args, cwd, **kwargs):
            settings = (Path(cwd) / "settings" / "machine.json").read_bytes()
            with ZipFile(Path(cwd) / "out.3mf", "w") as archive:
                archive.writestr("Metadata/project_settings.config", settings)
                archive.writestr("Metadata/model_settings.config", (
                    '<config><plate><metadata key="filament_map_mode" value="Auto For Flush"/>'
                    '<metadata key="filament_maps" value="2"/></plate></config>'))
                archive.writestr("Metadata/plate_1.gcode", "G1 X10 Y10 E1\n")
            return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")

        snap = sync.parse_status(self.raw, model="X2D")
        studio = SimpleNamespace(cmd=["fake-studio"])
        with (patch.object(slicer, "load_env", return_value=(studio, self.lib)),
              patch.object(sync, "fetch_snapshot", return_value=snap),
              patch.object(slicer, "run_prefix", return_value=[]),
              patch.object(slicer.subprocess, "run", side_effect=export),
              patch.object(workflow.review, "extract_preview", return_value=Path("preview.png"))):
            job = workflow.slice_with_review(self.cfg, model_path=MODEL, ams_slot=254, wiki_enabled=False)
        saved = jobs.load(self.cfg, job["job_id"])
        audit = saved["report"]["nozzle_audit"]
        self.assertEqual(saved["status"], "sliced")
        self.assertTrue(audit["ok"])
        self.assertEqual(audit["filament_map"], ["1"])
        self.assertEqual(audit["plates"][0]["filament_map_mode"], "Manual")
        self.assertEqual(audit["plates"][0]["filament_maps"], ["1"])

    def test_two_rounds_report_both_flow_and_final_assignment_once(self):
        self.raw["device"]["nozzle"]["info"][1]["type"] = "HH01"
        report = self._slice(ams_slot=255)
        alignments = [change for change in report["changes"] if change["kind"] == "nozzle_align"]
        self.assertEqual(len(alignments), 1)
        self.assertIn("左喷嘴高流量", alignments[0]["to"])
        self.assertIn("耗材 1→右喷嘴", alignments[0]["to"])
        self.assertEqual(report["machine_overrides"]["filament_map"], ["2"])

    def test_no_forced_mapping_without_verified_dual_auto_fix(self):
        self._slice(ams_slot=254, auto_fix=False)
        self.assertIsNone(self.args["machine_overrides"])
        self._slice(ams_slot=254, sync_enabled=False)
        self.assertIsNone(self.args["machine_overrides"])
        self.printer["model"] = "A1"
        self.raw["device"]["nozzle"]["info"].pop()
        self.machine["nozzle_diameter"] = ["0.4"]
        self._slice(ams_slot=254)
        self.assertIsNone(self.args["machine_overrides"])
        self.raw = {}
        self._slice(ams_slot=254)
        self.assertIsNone(self.args["machine_overrides"])

    def test_interrupted_review_does_not_publish_a_sliced_job(self):
        with patch.object(workflow.card, "build_card", side_effect=OSError("card failed")):
            with self.assertRaisesRegex(OSError, "card failed"):
                self._slice(ams_slot=254)
        self.assertEqual(jobs.load(self.cfg, "test")["status"], "reviewing")
