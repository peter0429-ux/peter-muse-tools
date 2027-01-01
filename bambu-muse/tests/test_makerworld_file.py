"""MakerWorld 下载入库离线测试，所有数据均在临时目录内生成。"""
import hashlib
import io
import tempfile
import unittest
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

from bambu_muse import makerworld_file as mw


MAIN = "3D/3dmodel.model"
PART = "3D/Objects/object_1.model"
MESH = ('<model xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02">'
        '<resources><object id="1"><mesh><vertices><vertex x="0" y="0" z="0"/>'
        '<vertex x="0" y="1" z="0"/><vertex x="1" y="0" z="0"/></vertices>'
        '<triangles><triangle v1="0" v2="1" v3="2"/></triangles></mesh></object></resources></model>')


def package(entries, compression=zipfile.ZIP_DEFLATED):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression) as archive:
        for name, data in entries.items():
            archive.writestr(name, data)
    return buf.getvalue()


class MakerWorldFileTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        patch = mock.patch.object(mw.C, "data_dir", return_value=root)
        patch.start()
        self.addCleanup(patch.stop)
        self.directory = root / "uploads" / "makerworld"
        self.options = dict(source="cn", design_id=11, instance_id=22, max_bytes=2 * 1024**2)

    def save(self, data, **options):
        return mw.save_model(io.BytesIO(data), **(self.options | options))

    def rejected(self, data, **options):
        with self.assertRaises(mw.ModelError):
            self.save(data, **options)
        self.assertEqual(list(self.directory.glob("*")), [])

    def test_preserves_multipart_project_and_embedded_slice(self):
        data = package({MAIN: '<model><resources><object id="2"><components>'
                              '<component objectid="1"/></components></object></resources></model>',
                        PART: MESH, "Metadata/plate_1.gcode": b"G1 X1 Y1 E1\n"})
        result = self.save(data, source="global", max_bytes=len(data), expected_size=len(data))
        path = Path(result["path"])
        self.assertEqual(path.parent, self.directory)
        self.assertEqual(path.suffix, ".3mf")
        self.assertEqual(path.read_bytes(), data)
        self.assertEqual(result["model_path"], str(path))
        self.assertEqual(result["bytes"], len(data))
        self.assertEqual(result["sha256"], hashlib.sha256(data).hexdigest())
        self.assertEqual(list(self.directory.iterdir()), [path])

    def test_invalid_or_empty_model(self):
        cases = [b"", b"<html>Login</html>", b'{"error":"denied"}',
                 package({"Metadata/plate_1.gcode": "G1 X5"}), package({"elsewhere.model": MESH}),
                 package({MAIN: ""}), package({MAIN: "<model/>"}), package({MAIN: "<html><mesh/></html>"}),
                 package({MAIN: "<!DOCTYPE model><model><mesh/></model>"}),
                 package({MAIN: MESH, PART: "<model><mesh/></broken>"})]
        for index, data in enumerate(cases):
            with self.subTest(case=index):
                self.rejected(data)

    def test_corrupt_zip_or_non_model_crc(self):
        data = package({MAIN: MESH, "Metadata/plate_1.png": b"testimage"}, zipfile.ZIP_STORED)
        self.rejected(data[:-12])
        self.rejected(data.replace(b"testimage", b"bad-image"))
        self.rejected(b"<html>" + data)

    def test_invalid_paths_and_duplicate_parts(self):
        for name in ("../x", "3D/../../x", "/x", "C:/x", "..\\x", MAIN.upper()):
            with self.subTest(name=name):
                self.rejected(package({MAIN: MESH, name: b"unused"}))
        symlink = zipfile.ZipInfo("Extras/file")
        symlink.external_attr = 0o120777 << 16
        self.rejected(package({MAIN: MESH, symlink: "../other"}))

    def test_member_and_expansion_limits(self):
        data = package({MAIN: MESH, "Extra/notes.txt": "x" * 5000})
        with mock.patch.object(mw, "_MAX_ENTRIES", 1):
            self.rejected(data)
        with mock.patch.object(mw, "_MAX_EXPANDED", 5001):
            self.rejected(data)

    def test_lengths_and_ids(self):
        data = package({MAIN: MESH})
        for opts in [dict(expected_size=0), dict(expected_size=-2), dict(expected_size=len(data) + 1),
                     dict(expected_size=len(data) - 1), dict(max_bytes=len(data) - 1), dict(max_bytes=0),
                     dict(source="../../"), dict(instance_id=True), dict(design_id=-1)]:
            with self.subTest(opts=opts):
                self.rejected(data, **opts)
        stream = io.BytesIO(data)
        with self.assertRaises(mw.ModelError):
            mw.save_model(stream, expected_size=self.options["max_bytes"] + 1, **self.options)
        self.assertEqual(stream.tell(), 0)

    def test_bounded_reads_and_failure_cleanup(self):
        data = package({MAIN: MESH.replace("<vertices>", "<vertices>" + " " * 800000)}, zipfile.ZIP_STORED)
        stream = mock.Mock(wraps=io.BytesIO(data))
        original = zipfile.ZipExtFile.read

        def bounded_read(part, n=-1):
            self.assertTrue(0 < n < len(data))
            return original(part, n)

        with mock.patch.object(zipfile.ZipExtFile, "read", bounded_read):
            result = mw.save_model(stream, **self.options)
        self.assertTrue(all(0 < call.args[0] < len(data) for call in stream.read.call_args_list))
        interrupted = mock.Mock()
        interrupted.read.side_effect = [data[:20], ConnectionError("interrupted")]
        with self.assertRaises(ConnectionError):
            mw.save_model(interrupted, **self.options)
        with mock.patch.object(Path, "replace", side_effect=PermissionError):
            self.assertEqual(self.save(data), result)
            with self.assertRaises(PermissionError):
                self.save(data, source="global")
        path = Path(result["path"])
        self.assertEqual(list(self.directory.iterdir()), [path])
        self.assertEqual(path.read_bytes(), data)

    def test_locked_corrupt_file_is_not_reused(self):
        data = package({MAIN: MESH})
        path = Path(self.save(data)["path"])
        path.write_bytes(b"x" * len(data))
        with mock.patch.object(Path, "replace", side_effect=PermissionError):
            with self.assertRaises(PermissionError):
                self.save(data)
        self.assertEqual(list(self.directory.iterdir()), [path])
        self.assertEqual(path.read_bytes(), b"x" * len(data))
        self.assertEqual(Path(self.save(data)["path"]).read_bytes(), data)

    def test_concurrent_identical_and_updated_downloads(self):
        payloads = [package({MAIN: MESH}), package({PART: MESH})] * 6
        with ThreadPoolExecutor(max_workers=6) as pool:
            paths = [Path(item["path"]) for item in pool.map(self.save, payloads)]
        self.assertEqual(len(set(paths)), 2)
        self.assertEqual(set(self.directory.iterdir()), set(paths))
        self.assertEqual([path.read_bytes() for path in paths], payloads)
