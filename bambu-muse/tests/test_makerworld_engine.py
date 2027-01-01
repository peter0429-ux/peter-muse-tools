"""用本地模拟引擎验证 MakerWorld 国际站下载，不启动云进程。"""
import os
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from bambu_muse import cloud, makerworld_engine as engine, makerworld_file


def _reply(text, *, failed=False):
    return {"isError": failed, "content": [{"type": "text", "text": text}]}


class MakerWorldEngineTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.work = self.home / "引擎 work"
        self.cfg = {"engine": {"env": {"BAMBU_WORK_DIR": str(self.work)}}}
        env = mock.patch.dict(os.environ, {"BAMBU_WORK_DIR": str(self.home / "env"),
                                           "BAMBU_MUSE_HOME": str(self.home / "muse")})
        env.start()
        self.addCleanup(env.stop)
        stub = mock.patch.object(cloud, "Engine", autospec=True)
        self.engine = stub.start()
        self.addCleanup(stub.stop)
        self.call = self.engine.return_value.call

    def _run(self, max_bytes=8192):
        return engine.download(self.cfg, design_id=123, instance_id=456, max_bytes=max_bytes)

    def test_valid_model_is_saved_outside_temporary_folder(self):
        def write_model(name, args):
            folder = Path(args["out_dir"])
            self.assertEqual(folder.parent, self.work)
            self.assertEqual(list(folder.iterdir()), [])
            self.assertEqual(name, "makerworld_download")
            self.assertEqual(args, {"instance_id": 456, "out_dir": str(folder)})
            path = folder / "支架 (新).3MF"
            with zipfile.ZipFile(path, "w") as archive:
                archive.writestr("3D/3dmodel.model", "<model><object><mesh/></object></model>")
            self.assertLess(path.stat().st_size, 512)
            return _reply(f"Downloaded {path} (0 KB).")

        self.call.side_effect = write_model
        result = self._run()
        self.engine.assert_called_once_with(self.cfg)
        path = Path(result["model_path"])
        self.assertTrue(path.is_file())
        self.assertEqual(path.stat().st_size, result["bytes"])
        self.assertEqual(path.name, f"mw-global-123-456-{result['sha256']}.3mf")
        self.assertEqual(list(self.work.iterdir()), [])

    def test_environment_default_and_relative_workspace(self):
        self.cfg = {}
        self.call.return_value = _reply("No MakerWorld token. Run npm run login")
        with self.assertRaisesRegex(engine.EngineDownloadError, "npm run login"):
            self._run()
        self.assertTrue((self.home / "env").is_dir())
        del os.environ["BAMBU_WORK_DIR"]
        with mock.patch.object(Path, "home", return_value=self.home):
            with self.assertRaises(engine.EngineDownloadError):
                self._run()
        self.assertTrue((self.home / ".bambu-mcp" / "work").is_dir())
        os.environ["BAMBU_WORK_DIR"] = "relative"
        with self.assertRaisesRegex(engine.EngineDownloadError, "绝对路径"):
            self._run()
        self.assertEqual(self.call.call_count, 2)

    def test_engine_failures_are_sanitized_and_cleaned_up(self):
        secret = "https://example.invalid/?token=private"
        for reply, hint in [(_reply("No MakerWorld token. Run " + secret), "npm run login"),
                            (_reply("MakerWorld refused the download: HTTP 401 " + secret), "npm run login"),
                            (_reply("MakerWorld refused the download: HTTP 403 " + secret), "权限"),
                            (_reply("Download failed: HTTP 429 " + secret), "频繁"),
                            (_reply("Download failed: HTTP 500 " + secret), "下载失败"),
                            (_reply(secret, failed=True), "云引擎"),
                            (_reply([secret]), "格式"), (None, "格式"),
                            (cloud.EngineError(secret), "云引擎")]:
            with self.subTest(hint=hint):
                self.call.side_effect = [reply]
                with self.assertRaisesRegex(engine.EngineDownloadError, hint) as raised:
                    self._run()
                self.assertNotIn("private", str(raised.exception))
                self.assertEqual(list(self.work.iterdir()), [])

    def test_rejects_missing_ambiguous_or_inconsistent_files_before_opening(self):
        other = self.home / "outside.3mf"
        other.write_bytes(b"x" * 512)

        def write_inconsistent(name, args):
            folder = Path(args["out_dir"])
            path = folder / ("file.zip" if case == "wrong_type" else "file.3mf")
            if case == "directory":
                path.mkdir()
            elif case == "hardlink":
                path.hardlink_to(other)
            elif case != "missing":
                path.write_bytes(b"x" * 512)
            if case == "extra":
                (folder / "another.3mf").touch()
            target = other if case == "outside" else path
            kb = 0 if case == "wrong_size" else 1
            return _reply(f"Downloaded {target} ({kb} KB).", failed=case == "isError")

        self.call.side_effect = write_inconsistent
        for case in ("directory", "hardlink", "missing", "extra", "outside", "wrong_type", "wrong_size", "isError"):
            with self.subTest(case=case), mock.patch.object(makerworld_file, "save_model") as save:
                with self.assertRaises(engine.EngineDownloadError):
                    self._run()
                save.assert_not_called()
                self.assertEqual(list(self.work.iterdir()), [])
                self.assertEqual(other.read_bytes(), b"x" * 512)

    def test_half_kb_rounds_up_and_file_errors_are_preserved(self):
        def write_invalid(name, args):
            path = Path(args["out_dir"]) / "test.3mf"
            path.write_bytes(b"x" * 512)
            return _reply(f"Downloaded {path} (1 KB).")

        self.call.side_effect = write_invalid
        for limit, message in [(511, "大小限制"), (512, "3MF")]:
            with self.assertRaisesRegex(makerworld_file.ModelError, message):
                self._run(max_bytes=limit)
            self.assertEqual(list(self.work.iterdir()), [])
