"""大 STL 的悬垂面统计和预览共用同一套解析规则。"""
import struct
import tempfile
import tracemalloc
import unittest
from pathlib import Path
from unittest import mock

from bambu_muse import review


class StreamingSTLTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "model.stl"

    def test_many_faces_keep_memory_bounded(self):
        count = 8193
        # 二进制标题可以是 solid，末尾可带扩展字段。ASCII 也允许将多组顶点写在一行。
        binary = struct.pack("<80sI", b"solid", count) + struct.pack("<12x9f2x", 0, 0, 2, 0, 3, 2, 4, 0, 2) * count
        ascii_stl = b"vertex 0 0 2 vertex 0 3 2 vertex 4 0 2 " * count
        for kind, data in [("binary", binary + b"suffix"), ("ascii", ascii_stl)]:
            with self.subTest(kind=kind):
                self.path.write_bytes(data)
                measure = not tracemalloc.is_tracing()
                if measure:
                    tracemalloc.start()
                try:
                    stats = review.overhang_stats(self.path)
                    if measure:
                        self.assertLess(tracemalloc.get_traced_memory()[1], 1024 * 1024)
                finally:
                    if measure:
                        tracemalloc.stop()
                self.assertEqual(stats, {"ok": True, "area_mm2": count * 6.0, "faces": count,
                                         "triangles": count, "z_min": 2.0, "z_max": 2.0})

    def test_ascii_split_vertices_and_preview_list(self):
        face = "vertex 0 0\n2e+0 vertex 0 3 2 vertex 4 0 2"
        for pos in [1, 5, 6, 13, 15, len(face) - 1]:
            with self.subTest(pos=pos):
                self.path.write_bytes((" " * (65536 - pos) + face).encode())
                self.assertEqual(review._stl_triangles(self.path), [((0, 0, 2), (0, 3, 2), (4, 0, 2))])

    def test_bed_angle_and_empty_model(self):
        self.path.write_bytes(b"solid t\nendsolid t")
        self.assertEqual(review.overhang_stats(self.path), {"ok": True, "area_mm2": 0.0, "faces": 0,
                                                           "triangles": 0, "z_min": None, "z_max": None})
        self.path.write_bytes(b"vertex 0 0 .5 vertex 0 1 .5 vertex 1 0 1.5\n"
                              b"vertex 0 0 10 vertex 0 0 10 vertex 0 0 10\nvertex 0 0 12")
        self.assertEqual(review.overhang_stats(self.path), {"ok": True, "area_mm2": 0.0, "faces": 0,
                                                           "triangles": 2, "z_min": 0.5, "z_max": 10.0})
        self.assertEqual(review.overhang_stats(self.path, bed_tol=0.4)["area_mm2"], 0.7)
        self.assertEqual(review.overhang_stats(self.path, bed_tol=0.4, max_angle_cos=0.71)["faces"], 0)

    def test_late_io_error_does_not_return_partial_result(self):
        self.path.touch()

        def interrupted():
            yield (0, 0, 2), (0, 3, 2), (4, 0, 2)
            raise OSError("read failed")

        with mock.patch.object(review, "_stl_triangles", return_value=interrupted()):
            self.assertEqual(review.overhang_stats(self.path), {"ok": False, "reason": "STL 解析失败：read failed"})
