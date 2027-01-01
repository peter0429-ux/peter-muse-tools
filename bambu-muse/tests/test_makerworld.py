"""离线覆盖分区、配置归属、授权下载和保存。只替换 HTTP 边界或下游引擎。"""
from __future__ import annotations

import hashlib
import io
import json
import os
import tempfile
import unittest
import urllib.error
import zipfile
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from bambu_muse import makerworld as mw
from bambu_muse import makerworld_http as http
from bambu_muse import config, diagnose, mcpserver


class Reply(io.BytesIO):
    status = 200

    def __init__(self, data, **headers):
        super().__init__(data if isinstance(data, bytes) else json.dumps(data).encode())
        self.headers = headers


def project():
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("3D/3dmodel.model", '<model><resources><object id="1"><mesh/></object></resources></model>')
    return data.getvalue()


CN = "https://makerworld.com.cn/zh/models/125824-xiao-chuan-3d-benchy"
GLOBAL = "https://www.makerworld.com/en/models/125824-example"
CDN = "https://makerworld-cdn.bblmw.cn/example.3mf?sig=temporary-signature"


def design(*ids):
    compatibility = {"devProductName": "A1", "nozzleDiameter": 0.4}
    model_info = {"compatibility": compatibility, "otherCompatibility": [compatibility, {"devProductName": "X2D"}],
                  "plates": [{"index": 0}], "f3mf": {"size": 123}}
    return {"id": 125824, "slug": "xiao-chuan-3d-benchy", "title": "小船 3D Benchy", "license": "BY-ND",
            "designCreator": {"name": "Bambu Lab"}, "downloadCount": 120, "defaultInstanceId": 8983,
            "instances": [{"id": iid, "profileId": 14876680, "title": "快速", "weight": 13, "prediction": 1661,
                           "needAms": False, "extention": {"modelInfo": model_info}} for iid in ids]}


class MakerWorldTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        env = patch.dict(os.environ, {"BAMBU_MUSE_HOME": tmp.name})
        env.start()
        self.addCleanup(env.stop)
        self.token = self.home / "cn.txt"
        self.token.write_bytes(b"test-cn-only\n")
        self.cfg = {"makerworld": {"cn_token_file": str(self.token), "timeout_s": 12}}
        stub = patch.object(http.urllib.request, "build_opener")
        self.opener = stub.start()
        self.addCleanup(stub.stop)
        self.open = self.opener.return_value.open
        engine = patch.object(mw.makerworld_engine, "download")
        self.engine = engine.start()
        self.addCleanup(engine.stop)

    def request(self, index):
        return self.open.call_args_list[index].args[0]

    def test_doctor_reports_optional_routes_without_opening_credentials(self):
        cfg = config._deep_merge(config.DEFAULTS, {**self.cfg, "wiki": {"enabled": False},
                                                  "jobs_dir": str(self.home / "jobs")})
        with (patch.object(diagnose, "locate", side_effect=RuntimeError("test")),
              patch.object(diagnose, "engine_status", return_value={"available": False, "reason": "test"}),
              patch.object(Path, "open", side_effect=AssertionError("should not read account data"))):
            checks = {c["name"]: c for c in diagnose.report(cfg)["checks"]}
        self.assertTrue(checks["makerworld_cn"]["ok"])
        self.assertFalse(checks["makerworld_global"]["ok"])
        self.assertTrue(all(checks[k]["optional"] for k in ("makerworld_cn", "makerworld_global")))
        self.assertNotIn(self.token.name, str(checks))
        self.open.assert_not_called()

    def test_public_search_and_link(self):
        self.open.return_value = Reply({"total": 8, "hits": [design(8986), design(8983)]})
        result = mw.search(self.cfg, " 小船 & 帆船 ", limit=1, offset=3)
        url = urlsplit(self.request(0).full_url)
        self.assertEqual(url.netloc, "api.bambulab.cn")
        self.assertEqual(parse_qs(url.query), {"keyword": ["小船 & 帆船"], "limit": ["1"], "offset": ["3"]})
        self.assertIsNone(self.request(0).get_header("Authorization"))
        self.assertEqual(self.open.call_args.kwargs["timeout"], 12)
        self.assertEqual(result["total"], 8)
        self.assertEqual(len(result["results"]), 1)
        self.assertEqual(result["results"][0]["url"], CN)
        self.assertEqual(result["results"][0]["author"], "Bambu Lab")

    def test_search_empty_or_bad_input(self):
        self.open.return_value = Reply({"hits": [], "total": 0})
        self.assertEqual(mw.search({"makerworld": {"region": "global"}}, "x")["results"], [])
        self.assertEqual(urlsplit(self.request(0).full_url).hostname, "api.bambulab.com")
        for args in [{"query": "  "}, {"query": "x" * 121}, {"region": "us"}, {"limit": True},
                     {"limit": 0}, {"limit": 21}, {"offset": -1}, {"offset": 10001}]:
            with self.subTest(args=args), self.assertRaises(mw.MakerWorldError):
                mw.search({}, **({"query": "a"} | args))
        self.assertEqual(self.open.call_count, 1)

    def test_link_region_and_instance_fields(self):
        self.open.side_effect = [Reply(design(8986, 8983)) for _ in range(4)]
        for model in (GLOBAL + "?from=share#profileId-8986", GLOBAL + "?profileId=8986", GLOBAL + "#instanceId=8986",
                      "https://makerworld.com/models/125824?instance_id=8986"):
            result = mw.info(self.cfg, model)
            self.assertEqual(result["region"], "global")
            self.assertEqual(result["selected_instance_id"], 8986)
            self.assertEqual(self.request(-1).full_url, "https://api.bambulab.com/v1/design-service/design/125824")
            first, second = result["profiles"]
            self.assertFalse(first["default"])
            self.assertTrue(second["default"])
            self.assertEqual(first["printers"], ["A1", "X2D"])
            self.assertEqual((first["nozzle_mm"], first["time_s"], first["weight_g"], first["plate_count"]),
                             (0.4, 1661, 13, 1))
            self.assertNotIn("14876680", str(result))

    def test_bad_links_do_not_reach_network(self):
        for value in (True, 0, "-1", "1.0", "0", "file:///models/1", "https://makerworld.com.example/zh/models/1",
                      "https://example.com@makerworld.com/en/models/2", "https://makerworld.com:8443/models/2",
                      "https://makerworld.com/anything/2", "http://makerworld.com/models/2", "https://[invalid",
                      CN + "?instanceId=7#profileId-8", CN + "#profileId-zero", CN + "?profileId="):
            with self.subTest(value=value), self.assertRaises(mw.MakerWorldError):
                mw.info({}, value)
        with self.assertRaises(mw.MakerWorldError):
            mw.info({}, CN, region="global")
        self.open.assert_not_called()

    def test_ask_before_selecting_even_when_site_has_default(self):
        self.open.return_value = Reply(design(8986, 8983))
        result = mw.download(self.cfg, 125824)
        self.assertFalse(result["ok"])
        self.assertTrue(result["needs_selection"])
        self.assertNotIn("model_path", result)
        self.assertEqual(self.open.call_count, 1)
        self.engine.assert_not_called()

    def test_mismatch_no_profiles_and_wrong_ids_stop_early(self):
        for body, model, chosen in [(design(), CN, None), (design(8986), CN, 14876680),
                                    (design(8986), CN + "#profileId-2", None),
                                    (design(8986, 8983), CN + "#profileId-8986", 8983),
                                    (design(8986, 8986), CN, None), (design(8986) | {"id": 11}, CN, None),
                                    (design(8986) | {"instances": {}}, CN, None)]:
            with self.subTest(model=model, chosen=chosen), self.assertRaises(mw.MakerWorldError):
                self.open.reset_mock()
                self.open.return_value = Reply(body)
                mw.download(self.cfg, model, instance_id=chosen)
            self.assertEqual(self.open.call_count, 1)
        for value in (False, 0, "2.5", -1):
            with self.assertRaises(mw.MakerWorldError):
                mw.download({}, CN, instance_id=value)
        self.engine.assert_not_called()

    def test_full_mcp_model_download_exact_bytes_and_private_ticket(self):
        data = project()
        self.open.side_effect = [Reply(design(8986, 8983)), Reply({"url": CDN, "name": "../file.3mf"}),
                                 Reply(data, **{"Content-Length": str(len(data))})]
        with patch.object(mcpserver, "_log_line") as logs, patch.object(mcpserver.W, "slice_with_review") as sliced:
            rpc = mcpserver.handle_jsonrpc(self.cfg, {"id": 2, "method": "tools/call", "params": {
                "name": "bambu_makerworld_download", "arguments": {"model": CN + "#profileId-8986"}}})
            sliced.assert_not_called()
        self.assertFalse(rpc["result"]["isError"])
        result = rpc["result"]["structuredContent"]
        self.assertTrue(result["ok"])
        self.assertEqual(result["sha256"], hashlib.sha256(data).hexdigest())
        self.assertEqual(Path(result["model_path"]).read_bytes(), data)
        self.assertEqual(result["slice_args"], {"model_path": result["model_path"], "arrange": False})
        self.assertEqual(result["instance_id"], 8986)
        self.assertEqual(self.request(1).full_url, "https://api.bambulab.cn/v1/design-service/instance/8986/f3mf?type=download")
        self.assertEqual(self.request(2).full_url, CDN)
        self.assertEqual([self.request(i).get_header("Authorization") for i in range(3)], [None, "Bearer test-cn-only", None])
        self.assertFalse(self.request(1).headers.get("Authorization"))
        for private in ("test-cn-only", "temporary-signature"):
            self.assertNotIn(private, str(rpc) + str(logs.call_args_list))
        self.engine.assert_not_called()

    def test_one_profile_uses_international_engine_with_no_cn_auth(self):
        self.open.return_value = Reply(design(8986))
        self.engine.return_value = {"model_path": "a.3mf"}
        result = mw.download(self.cfg, GLOBAL)
        self.engine.assert_called_once_with(self.cfg, design_id=125824, instance_id=8986, max_bytes=256 * 1024**2)
        self.assertEqual(result["instance_id"], 8986)
        self.assertEqual(self.open.call_count, 1)

    def test_international_direct_download_uses_own_region_only(self):
        other = self.home / "global.txt"
        other.write_bytes(b"international")
        self.cfg["makerworld"]["global_token_file"] = str(other)
        self.open.side_effect = [Reply(design(8986, 8983)), Reply({"url": CDN.replace(".cn/", ".com/")}), Reply(project())]
        result = mw.download(self.cfg, "125824", region="global", instance_id=8983)
        self.assertTrue(result["ok"])
        self.assertEqual(self.request(1).get_header("Authorization"), "Bearer international")
        self.assertEqual(urlsplit(self.request(1).full_url).netloc, "api.bambulab.com")
        self.engine.assert_not_called()

    def test_explicit_auth_only_no_fallback(self):
        for raw in [None, b"", b"test\r\nheader", b"a" * 16385]:
            self.open.return_value = Reply(design(8986))
            if raw is not None:
                self.token.write_bytes(raw)
            with self.assertRaisesRegex(mw.MakerWorldError, "cn_token_file"):
                mw.download({} if raw is None else self.cfg, CN)
        self.engine.assert_not_called()
        self.assertEqual(self.open.call_count, 4)

    def test_size_limit_before_transfer(self):
        body = design(8986)
        body["instances"][0]["extention"]["modelInfo"]["f3mf"]["size"] = 2 * 1024**2
        self.open.return_value = Reply(body)
        with self.assertRaisesRegex(mw.MakerWorldError, "上限"):
            mw.download({"makerworld": {"max_mb": 1}}, GLOBAL)
        self.engine.assert_not_called()

    def test_reject_unknown_cdn_and_signed_redirects(self):
        for target in (None, "http://bblmw.cn/model", "https://bblmw.cn.other.test/model", "https://bblmw.com/model",
                       "https://localhost/model", "https://x@bblmw.cn/model", "https://bblmw.cn:8000/model"):
            with self.subTest(target=target), self.assertRaisesRegex(mw.MakerWorldError, "下载地址"):
                self.open.reset_mock()
                self.open.side_effect = [Reply(design(8986)), Reply({"url": target})]
                mw.download(self.cfg, CN)
            self.assertEqual(self.open.call_count, 2)
        handler = self.opener.call_args.args[0]
        self.assertIsNone(handler.redirect_request(self.request(1), None, 302, "", {}, "https://example.org"))

    def test_sanitized_errors_and_truncated_models(self):
        for failure, hint in [(Reply(b"<html>private</html>"), "3MF"), (Reply(b"xyz", **{"Content-Length": "6"}), "长度"),
                              (Reply(b"xyz", **{"Content-Length": "?"}), "长度"), (TimeoutError("private"), "超时"),
                              (urllib.error.URLError("private"), "失败")]:
            with self.subTest(hint=hint), self.assertRaisesRegex(mw.MakerWorldError, hint) as raised:
                self.open.side_effect = [Reply(design(8986)), Reply({"url": CDN}), failure]
                mw.download(self.cfg, CN)
            self.assertNotIn("private", str(raised.exception))
            self.assertFalse(list(self.home.rglob("*.part")))
            self.assertFalse(list(self.home.rglob("*.3mf")))

    def test_http_statuses_do_not_echo_upstream_data(self):
        for code in [301, 401, 403, 404, 429, 500]:
            self.open.side_effect = urllib.error.HTTPError(CDN, code, "private", {}, io.BytesIO(b"private"))
            with self.assertRaisesRegex(mw.MakerWorldError, str(code)) as raised:
                mw.info({}, CN)
            self.assertNotIn("private", str(raised.exception))
            self.assertNotIn("signature", str(raised.exception))

    def test_invalid_json_and_service_errors(self):
        for raw in [b"<html>login</html>", [], {"error": "private"}, {"code": 1}, {"hits": "bad"}]:
            self.open.return_value = Reply(raw)
            with self.assertRaises(mw.MakerWorldError) as raised:
                mw.search({}, "x")
            self.assertNotIn("private", str(raised.exception))
        with patch.object(http, "_JSON_LIMIT", 10), self.assertRaisesRegex(mw.MakerWorldError, "过大"):
            self.open.return_value = Reply(b" " * 11)
            mw.info({}, CN)
