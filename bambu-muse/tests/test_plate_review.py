"""指定盘和全部盘使用同一份实际 G-code 盘号清单。"""
import json
import tempfile
import unittest
import zipfile
from pathlib import Path

from bambu_muse import review


PNG = b"\x89PNG\r\n\x1a\n"


def plate_row(index, *, x=0, height=10, warning=""):
    return {"id": index, "warning_message": warning, "objects": [{
        "name": f"model-{index}", "bbox": {"x": x, "y": 5, "width": 20, "depth": 10, "height": height}}]}


def studio_files(index=1, *, height="1.40", boxes=((41.99999, 32, 81.99999, 62),)):
    # Studio 2.7 在独立 JSON 中按两个角点记录 XY 范围，在 G-code 头中记录最高 Z。
    objects = [{"name": f"flowrate_{i}", "id": 114 + i, "bbox": box, "area": 1000, "layer_height": 0.2}
               for i, box in enumerate(boxes)]
    header = ("; HEADER_BLOCK_START\n; object max height: " + ",".join([height] * len(objects)) +
              f"\n; max_z_height: {height}\n; HEADER_BLOCK_END\nG1 X1\n")
    return {f"plate_{index}.gcode": header, f"plate_{index}.json": json.dumps({"bbox_objects": objects})}


class PlateReviewTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.artifact = self.root / "test.gcode.3mf"
        self.result = self.root / "result.json"

    def archive(self, indices, extras=None):
        with zipfile.ZipFile(self.artifact, "w") as zf:
            for index in indices:
                zf.writestr(f"Metadata/plate_{index}.gcode", "G1 X1\n")
            for name, data in (extras or {}).items():
                zf.writestr(f"Metadata/{name}", data)

    def inspect(self, plate, rows=None):
        if rows is not None:
            self.result.write_text(json.dumps({"sliced_plates": rows}), encoding="utf-8")
        job = {"settings": {"plate": plate}, "artifacts": {"gcode_3mf": self.artifact.name},
               "stats": {"weight_g": 1, "filaments": [{"slot": 1}]}}
        machine = {"printable_area": ["0x0", "100x100"], "printable_height": 150}
        return review.inspect(job, self.root, machine_cfg=machine)

    def test_requires_exact_nonempty_gcode(self):
        self.archive([10], {"plate_1.gcode": b"", "plate_1_extra.gcode": b"G1"})
        report = self.inspect(1, [plate_row(1)])
        self.assertFalse(report["ok"])
        self.assertEqual(report["errors"][0]["id"], "missing_gcode")
        self.assertEqual(report["stats"]["plate_ids"], [])

    def test_all_plates_report_each_issue_against_its_own_plate(self):
        self.archive([10, 4, 2], {"plate_8.gcode": b""})
        report = self.inspect(0, [plate_row(2), plate_row(8, warning="unused"), {"id": 4, "objects": []},
                                  plate_row(10, x=90, height=151, warning="slow down")])
        self.assertFalse(report["ok"])
        self.assertEqual(report["stats"]["plate_ids"], [2, 4, 10])
        self.assertEqual(report["stats"]["objects"], 2)
        self.assertEqual({(e["plate"], e["id"]) for e in report["errors"]},
                         {(4, "empty_plate"), (10, "outside_bed"), (10, "too_tall")})
        self.assertEqual([(w["plate"], w["id"]) for w in report["warnings"]], [(10, "slicer_warning")])
        self.assertIn("slow down", report["warnings"][0]["detail"])

    def test_single_plate_checks_only_its_own_row(self):
        self.archive([1, 2])
        report = self.inspect(2, [plate_row(1, x=500, warning="ignore"), plate_row("2")])
        self.assertTrue(report["ok"])
        self.assertEqual(report["stats"]["objects"], 1)
        self.assertEqual(report["stats"]["plate_ids"], [2])
        self.assertFalse(report["warnings"])
        for row in [plate_row(0), {"objects": plate_row(2)["objects"]}]:
            self.assertTrue(self.inspect(2, [row])["ok"])

    def test_missing_invalid_or_wrong_plate_info_blocks_review(self):
        self.archive([1, 2])
        missing = self.inspect(2)
        self.result.write_text("not json", encoding="utf-8")
        invalid = self.inspect(2)
        wrong = self.inspect(2, [plate_row(1)])
        partial = self.inspect(0, [plate_row(1)])
        for report in (missing, invalid, wrong, partial):
            self.assertFalse(report["ok"])
            self.assertEqual([(e["plate"], e["id"]) for e in report["errors"]], [(2, "missing_plate_info")])

    def test_studio_27_reads_corners_and_object_names(self):
        self.archive([], studio_files(boxes=[[41.99999, 32, 81.99999, 62], [60, 70, 100, 100]]))
        report = self.inspect(1, [{"id": 1, "triangle_count": 6920}])
        self.assertTrue(report["ok"], report["errors"])
        self.assertEqual(report["stats"]["objects"], 2)
        checks = {c["id"]: c for c in report["checks"]}
        self.assertIn("flowrate_1", checks["plate"]["detail"])
        self.assertFalse(checks["bounds"]["skipped"])

    def test_studio_27_checks_both_xy_and_z(self):
        self.archive([], studio_files(height="150.50", boxes=[[10, 10, 30, 40], [10, 50, 20, 101]]))
        report = self.inspect(1, [{"id": 1, "triangle_count": 6920}])
        self.assertFalse(report["ok"])
        errors = {e["id"]: e for e in report["errors"]}
        self.assertEqual(set(errors), {"outside_bed", "too_tall"})
        self.assertIn("flowrate_1", errors["outside_bed"]["detail"])
        self.assertIn("150.5", errors["too_tall"]["detail"])

    def test_studio_27_does_not_override_explicit_empty_objects(self):
        self.archive([], studio_files())
        report = self.inspect(1, [{"id": 1, "triangle_count": 6920, "objects": []}])
        self.assertEqual([e["id"] for e in report["errors"]], ["empty_plate"])
        self.assertEqual(report["stats"]["objects"], 0)

    def test_studio_outside_flag_applies_only_to_corresponding_plate(self):
        xml = ('<config><plate><metadata key="index" value="4"/><metadata key="outside" value="true"/></plate>'
               '<plate><metadata key="index" value="1"/><metadata key="outside" value="false"/></plate></config>')
        self.archive([], {**studio_files(), **studio_files(4), "slice_info.config": xml})
        rows = [{"id": i, "triangle_count": 6920} for i in (1, 4)]
        self.assertTrue(self.inspect(1, rows)["ok"])
        errors = self.inspect(0, rows)["errors"]
        self.assertEqual([(err["plate"], err["id"]) for err in errors], [(4, "outside_bed")])

    def test_studio_rejects_oversized_plate_metadata_and_ambiguous_height(self):
        files = studio_files()
        self.archive([], {**files, "plate_1.json": files["plate_1.json"] + " " * (4 * 1024**2)})
        row = {"id": 1, "triangle_count": 6920}
        self.assertEqual(self.inspect(1, [row])["errors"][0]["id"], "missing_plate_info")
        files["plate_1.gcode"] = files["plate_1.gcode"].replace("; max_z_height:", "; max_z_height: 152\n; max_z_height:")
        self.archive([], files)
        self.assertEqual(self.inspect(1, [row])["errors"][0]["id"], "missing_plate_info")

    def test_studio_27_requires_matching_result_and_model_evidence(self):
        self.archive([], studio_files())
        for row in ({"id": 2, "triangle_count": 6920}, {"id": 1}, {"id": 1, "triangle_count": 0}):
            with self.subTest(row=row):
                report = self.inspect(1, [row])
                self.assertEqual([e["id"] for e in report["errors"]], ["missing_plate_info"])

    def test_studio_27_requires_unique_metadata_for_target_plate(self):
        files = studio_files()
        self.archive([], {"plate_1.gcode": files["plate_1.gcode"], "plate_2.json": files["plate_1.json"]})
        row = {"id": 1, "triangle_count": 6920}
        self.assertEqual([e["id"] for e in self.inspect(1, [row])["errors"]], ["missing_plate_info"])
        self.archive([], files)
        with zipfile.ZipFile(self.artifact, "a") as zf, self.assertWarnsRegex(UserWarning, "Duplicate name"):
            zf.writestr("Metadata/plate_1.json", files["plate_1.json"])
        self.assertEqual([e["id"] for e in self.inspect(1, [row])["errors"]], ["missing_plate_info"])

    def test_studio_27_rejects_incomplete_or_invalid_bounds(self):
        for box in ([1, 2, 3], [30, 0, 10, 20], [10, 0, 20, float("nan")], [1, 2, None, 3]):
            with self.subTest(box=box):
                self.archive([], studio_files(boxes=[[1, 2, 3, 4], box]))
                report = self.inspect(1, [{"id": 1, "triangle_count": 6920}])
                self.assertEqual([e["id"] for e in report["errors"]], ["missing_plate_info"])

    def test_studio_27_requires_valid_height_in_header(self):
        files = studio_files()
        for gcode in ("G1 X1\n; max_z_height: 10\n", studio_files(height="nan")["plate_1.gcode"],
                      studio_files(height="-2.0")["plate_1.gcode"]):
            with self.subTest(gcode=gcode):
                self.archive([], {**files, "plate_1.gcode": gcode})
                report = self.inspect(1, [{"id": 1, "triangle_count": 6920}])
                self.assertEqual([e["id"] for e in report["errors"]], ["missing_plate_info"])

    def test_studio_27_all_plates_keep_their_own_data(self):
        self.archive([2], {**studio_files(4), **studio_files(10, height="151.00")})
        report = self.inspect(0, [{"id": 10, "triangle_count": 6920}, plate_row(2),
                                  {"id": 4, "triangle_count": 6920}])
        self.assertEqual(report["stats"]["objects"], 3)
        self.assertEqual([(e["plate"], e["id"]) for e in report["errors"]], [(10, "too_tall")])

    def test_preview_never_borrows_another_plate(self):
        self.archive([10, 2], {"plate_1.png": PNG + b"1", "plate_10.png": PNG + b"10"})
        self.assertIsNone(review.extract_preview(self.artifact, 2, self.root))
        self.assertIsNone(review.extract_preview(self.artifact, 0, self.root))
        self.archive([10, 2], {"plate_2.png": b"invalid", "top_2.png": PNG + b"2", "plate_10.png": PNG + b"10"})
        self.assertEqual(review.extract_preview(self.artifact, 0, self.root).read_bytes(), PNG + b"2")
        self.assertEqual(review.extract_preview(self.artifact, 10, self.root).read_bytes(), PNG + b"10")
