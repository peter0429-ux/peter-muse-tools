"""3MF 盘级配置、改写和失败任务回归测试，无需 Studio 或打印机。"""
import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from bambu_muse import slicer


PROJECT = "Metadata/project_settings.config"
MODEL = "Metadata/model_settings.config"
GCODE = "Metadata/plate_1.gcode"
PLATE = ('<plate><metadata key="filament_map_mode" value="Manual"/>'
         '<metadata key="filament_maps" value="2 1"/></plate>')


class ArtifactAuditTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.path = self.root / "out.3mf"
        self.machine = {"filament_map": ["2", "1"], "filament_map_mode": "Manual"}
        self.cfg = {"jobs_dir": str(self.root), "printers": {"x2d": {
            "machine_preset": "X", "process_preset": "X", "filament_preset": "X"}}}

    def write_archive(self, model, project=None, gcode=b"G1 X1 Y1 E1\n"):
        with zipfile.ZipFile(self.path, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.comment = b"archive comment"
            zf.writestr(PROJECT, json.dumps(self.machine if project is None else project))
            if model is not None:
                zf.writestr(MODEL, model)
            info = zipfile.ZipInfo(GCODE, (2026, 1, 2, 3, 4, 6))
            info.comment = b"entry comment"
            zf.writestr(info, gcode, compress_type=zipfile.ZIP_DEFLATED)

    def test_checks_every_plate_even_if_project_matches(self):
        wrong = PLATE.replace("Manual", "Auto For Flush").replace("2 1", "1 2")
        self.write_archive(f"<config>{PLATE}{wrong}</config>")
        audit = slicer._audit_nozzle_config(self.path, self.machine)
        self.assertFalse(audit["ok"])
        self.assertEqual(len(audit["problems"]), 2)
        self.assertTrue(all("第 2 盘" in p for p in audit["problems"]))
        self.assertEqual(audit["plates"][1]["filament_maps"], ["1", "2"])

    def test_manual_mode_also_required_at_project_level(self):
        self.write_archive(f"<config>{PLATE}</config>", {**self.machine, "filament_map_mode": "Auto For Flush"})
        audit = slicer._audit_nozzle_config(self.path, self.machine)
        self.assertFalse(audit["ok"])
        self.assertIn("项目 filament_map_mode", audit["problems"][0])

    def test_invalid_plate_settings_fail_without_rewriting_original(self):
        duplicate = PLATE.replace("</plate>", '<metadata key="filament_maps" value="1 2"/></plate>')
        for model in (None, "<broken>", "<config/>", f"<config>{duplicate}</config>"):
            with self.subTest(model=model):
                self.write_archive(model)
                before = self.path.read_bytes()
                self.assertFalse(slicer._audit_nozzle_config(self.path, self.machine)["ok"])
                with self.assertRaisesRegex(slicer.SliceError, "盘级耗材映射"):
                    slicer._patch_plate_filament_maps(self.path, ["2", "1"])
                self.assertEqual(self.path.read_bytes(), before)

    def test_invalid_project_type_returns_failed_audit(self):
        self.write_archive(f"<config>{PLATE}</config>", [])
        audit = slicer._audit_nozzle_config(self.path, self.machine)
        self.assertFalse(audit["ok"])
        self.assertIn("project_settings.config", audit["problems"][0])

    def test_single_nozzle_without_mapping_needs_no_plate_settings(self):
        single = {"nozzle_volume_type": ["Standard"]}
        self.write_archive(None, single)
        slicer._patch_plate_filament_maps(self.path, [])
        self.assertTrue(slicer._audit_nozzle_config(self.path, single)["ok"])

    def test_patch_streams_payload_preserves_metadata_and_skips_repeated_work(self):
        payload = b"G1 X1 Y1 E1\n" * 200000
        self.write_archive(f"<config><!--keep--><plate/>{PLATE}</config>", gcode=payload)
        original = zipfile.ZipExtFile.read

        def bounded_read(stream, n=-1):
            if stream.name == GCODE:
                self.assertTrue(0 < n < len(payload), "G-code 应分块读取")
            return original(stream, n)

        with mock.patch.object(zipfile.ZipExtFile, "read", bounded_read):
            slicer._patch_plate_filament_maps(self.path, ["2", "1"])
        with zipfile.ZipFile(self.path) as zf:
            self.assertEqual(zf.comment, b"archive comment")
            self.assertEqual(zf.getinfo(GCODE).comment, b"entry comment")
            self.assertEqual(zf.getinfo(GCODE).date_time, (2026, 1, 2, 3, 4, 6))
            self.assertEqual(zf.getinfo(GCODE).compress_type, zipfile.ZIP_DEFLATED)
            self.assertEqual(zf.read(GCODE), payload)
            self.assertIn(b"<!--keep-->", zf.read(MODEL))
        audit = slicer._audit_nozzle_config(self.path, self.machine)
        self.assertTrue(audit["ok"], audit)
        self.assertEqual(len(audit["plates"]), 2)
        with mock.patch.object(Path, "replace", side_effect=AssertionError("映射一致时不应重写")):
            slicer._patch_plate_filament_maps(self.path, ["2", "1"])

    def test_copy_error_preserves_archive_and_cleans_up_temporary_file(self):
        self.write_archive("<config><plate/></config>")
        before = self.path.read_bytes()
        with mock.patch.object(slicer.shutil, "copyfileobj", side_effect=OSError("disk full")):
            with self.assertRaisesRegex(slicer.SliceError, "disk full"):
                slicer._patch_plate_filament_maps(self.path, ["2", "1"])
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(list(self.root.iterdir()), [self.path])

    def slice_archive(self, rows=None, **kwargs):
        src = self.root / "cube.stl"
        src.write_text("solid cube", encoding="ascii")
        lib = mock.Mock()
        lib.list.return_value = ["X"]
        lib.resolve.return_value = {}
        studio = SimpleNamespace(cmd=["fake-studio"])

        def fake_run(*args, cwd, **kwargs):
            self.path.replace(Path(cwd) / "out.3mf")
            if rows is not None:
                (Path(cwd) / "result.json").write_text(json.dumps({"sliced_plates": rows}), encoding="utf-8")
            return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")

        with mock.patch.object(slicer, "load_env", return_value=(studio, lib)), \
             mock.patch.object(slicer, "run_prefix", return_value=[]), \
             mock.patch.object(slicer.subprocess, "run", side_effect=fake_run):
            return slicer.slice_model(self.cfg, model_path=src, machine_overrides=self.machine, **kwargs)

    def test_review_pending_job_never_saved_as_sliced(self):
        self.write_archive("<config><plate/></config>")
        with mock.patch.object(slicer.jobs_mod, "save", wraps=slicer.jobs_mod.save) as save:
            job = self.slice_archive(review_pending=True)
        save.assert_called_once()
        self.assertEqual(job["status"], "reviewing")
        self.assertEqual(slicer.jobs_mod.load(self.cfg, job["job_id"])["status"], "reviewing")

    def test_standalone_slice_keeps_sliced_status(self):
        self.write_archive("<config><plate/></config>")
        job = self.slice_archive()
        self.assertEqual(job["status"], "sliced")
        self.assertTrue(job["settings"]["nozzle_audit"]["ok"])
        self.assertTrue((self.root / job["job_id"] / job["artifacts"]["gcode_3mf"]).is_file())

    def test_failed_audit_saves_diagnostics_without_publishing_print_file(self):
        self.write_archive("<config><plate/></config>", {**self.machine, "filament_map": ["1", "2"]})
        with self.assertRaisesRegex(slicer.SliceError, "喷嘴配置核对失败"):
            self.slice_archive(review_pending=True)
        job, = slicer.jobs_mod.list_jobs(self.cfg)
        self.assertEqual(job["status"], "failed")
        self.assertFalse(job["settings"]["nozzle_audit"]["ok"])
        job_dir = self.root / job["job_id"]
        self.assertTrue((job_dir / "out.3mf").is_file())
        self.assertFalse(list(job_dir.glob("*.gcode.3mf")))

    def test_requested_gcode_must_match_exactly_and_be_nonempty(self):
        for value in (None, b""):
            with self.subTest(value=value):
                self.write_archive(f"<config>{PLATE}</config>")
                with zipfile.ZipFile(self.path, "a") as zf:
                    zf.writestr("Metadata/plate_20.gcode", "G1 X20")
                    if value is not None:
                        zf.writestr("Metadata/plate_2.gcode", value)
                with self.assertRaisesRegex(slicer.SliceError, "plate_2.gcode"):
                    self.slice_archive(plate=2)
        self.assertTrue(all(j["status"] == "failed" for j in slicer.jobs_mod.list_jobs(self.cfg)))

    def multi_plate_archive(self):
        self.write_archive(f"<config>{PLATE}{PLATE}</config>", gcode=b"")
        with zipfile.ZipFile(self.path, "a") as zf:
            zf.writestr("Metadata/plate_10.gcode", "G1 X10")
            zf.writestr("Metadata/plate_2.gcode", "G1 X2")
            zf.writestr("Metadata/plate_bad.gcode", "bad")
            zf.writestr("Metadata/slice_info.config", '''<config>
                <plate><metadata key="index" value="1"/><metadata key="weight" value="999"/></plate>
                <plate><metadata key="index" value="2"/><metadata key="prediction" value="50"/>
                    <filament id="1" used_g="4" used_m="1.3" type="PLA" color="#ff0000"/></plate>
                <plate index="10"><metadata key="prediction" value="100"/>
                    <filament id="1" used_g="2" used_m="0.7" type="PLA"/>
                    <filament id="2" used_g="5" used_m="2" type="PETG"/></plate>
                </config>''')
        return [{"id": 1, "total_predication": 999, "filaments": [{"id": 1, "total_used_g": 999}]},
                {"id": 2, "total_predication": 48, "filaments": [{"id": 1, "total_used_g": 4.15}]},
                {"id": 10, "total_predication": 98, "filaments": [{"id": 1, "total_used_g": 2.15},
                                                                  {"id": 2, "total_used_g": 5.1}]}]

    def test_all_plates_aggregate_only_nonempty_gcode_in_numeric_order(self):
        job = self.slice_archive(rows=self.multi_plate_archive(), plate=0)
        self.assertEqual(job["artifacts"]["plate_gcode_entries"], ["Metadata/plate_2.gcode", "Metadata/plate_10.gcode"])
        stats = job["stats"]
        self.assertEqual([p["index"] for p in stats["plates"]], [2, 10])
        self.assertEqual(stats["predicted_time_s"], 146)
        self.assertEqual(stats["weight_g"], 11.4)
        self.assertEqual(stats["filaments"], [
            {"slot": 1, "used_g": 6.3, "used_m": 2.0, "type": "PLA", "color": "#ff0000"},
            {"slot": 2, "used_g": 5.1, "used_m": 2.0, "type": "PETG"}])

    def test_selected_plate_does_not_include_other_plate_statistics(self):
        job = self.slice_archive(rows=self.multi_plate_archive(), plate=2)
        self.assertEqual(job["artifacts"]["plate_gcode_entries"], ["Metadata/plate_2.gcode"])
        self.assertEqual(job["stats"]["plates"], [{"index": 2, "predicted_time_s": 48, "weight_g": 4.15}])
        self.assertEqual(job["stats"]["weight_g"], 4.15)
        self.assertEqual(len(job["stats"]["filaments"]), 1)

    def test_missing_result_uses_xml_per_plate_without_reusing_foreign_rows(self):
        rows = self.multi_plate_archive()
        job = self.slice_archive(rows=rows[:1], plate=0)
        self.assertEqual(job["stats"]["weight_g"], 11.0)
        self.assertEqual(job["stats"]["predicted_time_s"], 150)
        self.assertEqual([f["used_g"] for f in job["stats"]["filaments"]], [6.0, 5.0])

    def test_single_stats_row_accepts_missing_or_zero_id_but_not_a_different_plate(self):
        for row, expected in (({}, 12), ({"id": 0}, 12), ({"id": 2}, None)):
            with self.subTest(row=row):
                self.write_archive(f"<config>{PLATE}</config>")
                job = self.slice_archive(rows=[{**row, "total_predication": 12}], plate=1)
                self.assertEqual(job["stats"]["predicted_time_s"], expected)

    def test_partial_or_ambiguous_statistics_are_not_reported_as_totals(self):
        row = {"id": 1, "total_predication": 12, "filaments": [{"id": 1, "total_used_g": 1}]}
        self.assertEqual(slicer.plate_records([row, row], [1]), {})
        self.write_archive(f"<config>{PLATE}{PLATE}</config>")
        with zipfile.ZipFile(self.path, "a") as zf:
            zf.writestr("Metadata/plate_2.gcode", "G1 X2")
        stats = self.slice_archive(rows=[row], plate=0)["stats"]
        self.assertEqual(stats["plates"][0]["predicted_time_s"], 12)
        self.assertIsNone(stats["plates"][1]["predicted_time_s"])
        self.assertIsNone(stats["predicted_time_s"])
        self.assertIsNone(stats["weight_g"])

    def test_zero_based_json_and_one_based_xml_filaments_are_not_double_counted(self):
        rows = self.multi_plate_archive()
        rows[1]["filaments"][0]["id"] = 0
        stats = self.slice_archive(rows=rows, plate=2)["stats"]
        self.assertEqual(stats["weight_g"], 4.15)
        self.assertEqual([f["slot"] for f in stats["filaments"]], [1])
