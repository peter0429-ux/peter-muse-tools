"""bili-muse 单元测试：跑 `python -m unittest discover -s tests -v`。全部离线（网络调用一律 mock）。"""

from __future__ import annotations

import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from bili_muse import auth, cli, config, mcp_server, ops_comment, ops_im, ops_video  # noqa: E402
from bili_muse.errors import (  # noqa: E402
    ApiError,
    AuthError,
    InputError,
    RiskControlError,
    raise_for_bili_code,
)
from bili_muse.http import mixin_key, sign_wbi  # noqa: E402


MOCK_CREDS = {
    "SESSDATA": "mock-sessdata",
    "bili_jct": "mock-csrf",
    "DedeUserID": "10001",
    "DedeUserID__ckMd5": "mock-md5",
    "buvid3": "mock-buvid3",
    "buvid4": "mock-buvid4",
}


class BaseCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="bili-muse-test-"))
        self._old_env = os.environ.get("BILI_MUSE_HOME")
        os.environ["BILI_MUSE_HOME"] = str(self.tmp / "home")
        config.save_creds(MOCK_CREDS, {"mid": 10001, "uname": "我"})

    def tearDown(self):
        if self._old_env is None:
            os.environ.pop("BILI_MUSE_HOME", None)
        else:
            os.environ["BILI_MUSE_HOME"] = self._old_env
        shutil.rmtree(self.tmp, ignore_errors=True)


class _FakeResp:
    status_code = 200

    def __init__(self, payload):
        self.payload = payload

    def json(self):
        return self.payload


def _fake_http(payload):
    """伪造一次 passport HTTP 请求（带空 cookie jar）。"""
    import httpx

    class _FakeHttp:
        def __init__(self):
            self.cookies = httpx.Cookies()

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def get(self, *a, **kw):
            return _FakeResp(payload)

    return _FakeHttp()


class TestConfigAndParsing(BaseCase):
    def test_credentials_roundtrip_whitelist(self):
        path = config.save_creds({**MOCK_CREDS, "evil_key": "x", "empty": ""}, {"mid": 1})
        self.assertTrue(path.is_file())
        creds = config.load_creds()
        self.assertEqual(creds["cookies"]["SESSDATA"], "mock-sessdata")
        self.assertNotIn("evil_key", creds["cookies"])
        self.assertNotIn("empty", creds["cookies"])

    def test_parse_cookie_input_json_and_header(self):
        parsed = auth.parse_cookie_input(json.dumps({"SESSDATA": "a", "bili_jct": "b", "DedeUserID": 12}))
        self.assertEqual(parsed["DedeUserID"], "12")
        parsed2 = auth.parse_cookie_input("Cookie: SESSDATA=abc%2C1; bili_jct=xyz; DedeUserID=42")
        self.assertEqual(parsed2["SESSDATA"], "abc%2C1")
        self.assertEqual(parsed2["DedeUserID"], "42")
        with self.assertRaises(InputError):
            auth.parse_cookie_input("   ")

    def test_wbi_mixin_and_sign(self):
        img = "7cd084941338484aae1ad9425b84077c"
        sub = "493cffd3eb7a7d4b0c0b7d3c3e3f3a3b"
        mk = mixin_key(img, sub)
        self.assertEqual(len(mk), 32)
        signed = sign_wbi({"w_sender_uid": 1, "foo": "a b/c!d"}, img, sub, wts=1700000000)
        self.assertEqual(signed["wts"], "1700000000")
        self.assertEqual(len(signed["w_rid"]), 32)
        self.assertEqual(signed["foo"], "a b/cd")  # ! 被过滤
        signed_again = sign_wbi({"foo": "a b/c!d", "w_sender_uid": 1}, img, sub, wts=1700000000)
        self.assertEqual(signed["w_rid"], signed_again["w_rid"])


class TestImOps(BaseCase):
    def test_extract_bvid(self):
        self.assertEqual(ops_im.extract_bvid("https://www.bilibili.com/video/BV1xx411c7mD?p=1"), "BV1xx411c7mD")
        with self.assertRaises(InputError):
            ops_im.extract_bvid("https://www.bilibili.com/video/av123")

    @mock.patch("bili_muse.ops_im.send_im")
    @mock.patch("bili_muse.ops_im.lookup_user")
    def test_send_dm_dry_run_then_yes(self, m_lookup, m_send):
        m_lookup.return_value = {"uid": 42, "name": "小明", "face": None}
        m_send.return_value = {"msg_key": 999}

        dry = ops_im.send_dm("42", "你好呀", yes=False)
        self.assertTrue(dry["ok"] and dry["dry_run"] and not dry["executed"])
        self.assertIn("小明", dry["preview"]["summary"])
        self.assertIn("你好呀", dry["preview"]["summary"])
        m_send.assert_not_called()

        done = ops_im.send_dm("42", "你好呀", yes=True)
        self.assertTrue(done["executed"])
        self.assertEqual(done["result"]["msg_key"], 999)
        m_send.assert_called_once()
        args, _ = m_send.call_args
        self.assertEqual(args[1], 42)
        self.assertEqual(args[2], 1)
        self.assertEqual(args[3], {"content": "你好呀"})

        with self.assertRaises(InputError):
            ops_im.send_dm("abc", "hi")
        with self.assertRaises(InputError):
            ops_im.send_dm("42", "   ")
        with self.assertRaises(InputError):
            ops_im.send_dm("0", "hi")

    @mock.patch("bili_muse.ops_im.send_im")
    @mock.patch("bili_muse.ops_im.lookup_user")
    @mock.patch("bili_muse.ops_im.fetch_video")
    def test_share_video_card(self, m_video, m_lookup, m_send):
        m_video.return_value = {
            "bvid": "BV1xx411c7mD", "aid": 170001, "title": "测试视频", "author": "UP主A",
            "author_mid": 7, "cover": "http://i0.hdslb.com/cover.jpg", "desc": "", "duration": 60,
        }
        m_lookup.return_value = {"uid": 42, "name": "小明", "face": None}
        m_send.return_value = {"msg_key": 123456}

        dry = ops_im.share_video("https://www.bilibili.com/video/BV1xx411c7mD", "42", "看看这个")
        card = dry["preview"]["message"]["card"]
        self.assertEqual(dry["preview"]["message"]["msg_type"], 7)
        self.assertEqual(card["source"], 5)
        self.assertEqual(card["id"], 170001)
        self.assertEqual(card["bvid"], "BV1xx411c7mD")
        self.assertEqual(card["headline"], "看看这个")
        self.assertEqual(card["url"], "https://www.bilibili.com/video/BV1xx411c7mD")
        self.assertIn("测试视频", dry["preview"]["summary"])
        m_send.assert_not_called()

        done = ops_im.share_video("BV1xx411c7mD", "42", yes=True)
        self.assertTrue(done["executed"])
        self.assertEqual(done["result"]["msg_key"], 123456)
        args, _ = m_send.call_args
        self.assertEqual(args[2], 7)
        self.assertEqual(args[3]["source"], 5)
        self.assertEqual(args[3]["headline"], "")


class TestCommentOps(BaseCase):
    @mock.patch("bili_muse.ops_comment.fetch_video")
    def test_reply_comment_preview_and_validation(self, m_video):
        m_video.return_value = {
            "bvid": "BV1xx411c7mD", "aid": 170001, "title": "测试视频", "author": "UP主A",
            "author_mid": 7, "cover": "", "desc": "", "duration": 60,
        }
        top = ops_comment.reply_comment("BV1xx411c7mD", "前排")
        self.assertIsNone(top["preview"]["comment"]["root"])
        self.assertIsNone(top["preview"]["comment"]["parent"])
        reply = ops_comment.reply_comment("BV1xx411c7mD", "同意", parent="99")
        self.assertEqual(reply["preview"]["comment"], {"text": "同意", "root": 99, "parent": 99})
        nested = ops_comment.reply_comment("BV1xx411c7mD", "楼中楼", parent="10", root="5")
        self.assertEqual(nested["preview"]["comment"], {"text": "楼中楼", "root": 5, "parent": 10})

        with self.assertRaises(InputError):
            ops_comment.reply_comment("BV1xx411c7mD", "x", root="5")
        with self.assertRaises(InputError):
            ops_comment.reply_comment("BV1xx411c7mD", "   ")
        with self.assertRaises(InputError):
            ops_comment.reply_comment("BV1xx411c7mD", "x", parent="abc")


class TestUploadOps(BaseCase):
    def _files(self):
        from PIL import Image

        video = self.tmp / "clip.mp4"
        video.write_bytes(b"0" * 2048)
        cover = self.tmp / "cover.png"
        Image.new("RGB", (64, 64), "red").save(cover)
        return video, cover

    def test_upload_dry_run(self):
        video, cover = self._files()
        res = ops_video.upload_video(str(video), "我的投稿", str(cover), "160", "日常，生活,日常")
        self.assertTrue(res["dry_run"])
        v = res["preview"]["video"]
        self.assertEqual(v["tags"], ["日常", "生活"])
        self.assertEqual(v["tid"], 160)
        self.assertTrue(v["original"])
        self.assertIsNone(v["source"])
        self.assertEqual(v["size_bytes"], 2048)
        self.assertEqual(v["cover_image"], {"format": "png", "width": 64, "height": 64})
        self.assertIn("我的投稿", res["preview"]["summary"])

        bad_cover = self.tmp / "bad.png"
        bad_cover.write_bytes(b"not-an-image")
        with self.assertRaises(InputError):
            ops_video.upload_video(str(video), "t", str(bad_cover), "160", "a")

        rep = ops_video.upload_video(str(video), "转载视频", str(cover), 160, "a", reprint_source="某处")
        self.assertFalse(rep["preview"]["video"]["original"])
        self.assertEqual(rep["preview"]["video"]["source"], "某处")

    def test_upload_validation(self):
        video, cover = self._files()
        with self.assertRaises(InputError):
            ops_video.upload_video(str(self.tmp / "missing.mp4"), "t", str(cover), "160", "a")
        with self.assertRaises(InputError):
            ops_video.upload_video(str(video), "x" * 81, str(cover), "160", "a")
        with self.assertRaises(InputError):
            ops_video.upload_video(str(video), "t", str(cover), "160", "a,b,c,d,e,f,g,h,i,j,k")
        with self.assertRaises(InputError):
            ops_video.upload_video(str(video), "t", str(cover), "abc", "a")
        with self.assertRaises(InputError):
            ops_video.upload_video(str(video), "t", str(cover), "160", "  ")

    @mock.patch("bili_muse.ops_video.run_lib")
    def test_upload_execute_returns_bvid(self, m_run):
        def fake_run(coro):
            coro.close()
            return {"bvid": "BV1new", "aid": 1}

        m_run.side_effect = fake_run
        video, cover = self._files()
        res = ops_video.upload_video(str(video), "投稿", str(cover), "160", "a", yes=True)
        self.assertTrue(res["executed"])
        self.assertEqual(res["result"]["bvid"], "BV1new")
        m_run.assert_called_once()


class TestErrorsAndAuth(BaseCase):
    def test_code_mapping(self):
        with self.assertRaises(AuthError):
            raise_for_bili_code(-101, "账号未登录")
        with self.assertRaises(AuthError):
            raise_for_bili_code(-111, "csrf 校验失败")
        for code in (-412, -352, -509):
            with self.assertRaises(RiskControlError):
                raise_for_bili_code(code, "x")
        with self.assertRaises(ApiError) as ctx:
            raise_for_bili_code(12002, "评论区已关闭")
        self.assertIn("评论区", ctx.exception.hint or "")

    def test_bridge_exception_mapping(self):
        from bilibili_api import exceptions as libexc

        from bili_muse.bridge import convert_lib_exception

        mapped = convert_lib_exception(libexc.ResponseCodeException(12002, "评论区已关闭"))
        self.assertIsInstance(mapped, ApiError)
        self.assertIn("评论区", mapped.hint or "")
        self.assertIsInstance(convert_lib_exception(libexc.ResponseCodeException(-412, "风控")), RiskControlError)
        self.assertIsInstance(convert_lib_exception(libexc.ResponseCodeException(-101, "未登录")), AuthError)
        self.assertIsInstance(convert_lib_exception(libexc.CredentialNoSessdataException()), AuthError)
        net = convert_lib_exception(libexc.NetworkException(500, ""))
        self.assertEqual(net.exit_code, 5)
        self.assertIn("500", net.message)
        self.assertIsInstance(convert_lib_exception(libexc.ArgsException("bad")), InputError)

    def test_intl_passport_headers_and_jar_site(self):
        h = auth._passport_headers("intl")
        self.assertIn("site=OVERSEAS", h["Referer"])
        self.assertIn("passport.bilibili.com", h["Referer"])
        self.assertNotIn("Cookie", h)
        hc = auth._passport_headers("cn")
        self.assertNotIn("site=OVERSEAS", hc["Referer"])

        c = auth._fresh_http("intl", {"buvid3": "B3-test", "b_nut": "1"})
        try:
            self.assertEqual(c.cookies.get("user_site"), "OVERSEAS")
            self.assertEqual(c.cookies.get("buvid3"), "B3-test")
            self.assertIn("site=OVERSEAS", c.headers.get("referer", ""))
        finally:
            c.close()
        c2 = auth._fresh_http("cn")
        try:
            self.assertEqual(c2.cookies.get("user_site"), "CN")
            self.assertNotIn("site=OVERSEAS", c2.headers.get("referer", ""))
        finally:
            c2.close()

    def test_passport_params_switch_mobi_app_by_site(self):
        for site, mobi, lang in (("cn", "web_cn", "zh"), ("intl", "web_i", "en")):
            p = auth._passport_params(site)
            self.assertEqual(p["source"], "main_web")
            self.assertEqual(p["web_location"], "333.1228")
            self.assertEqual(p["x-bili-redirect"], "1")
            dev = json.loads(p["x-bili-device-req-json"])
            self.assertEqual(dev["mobi_app"], mobi)
            self.assertEqual(dev["platform"], "web")
            self.assertEqual(dev["spmid"], "333.1228")
            loc = json.loads(p["x-bili-locale-json"])
            self.assertEqual(loc["c_locale"]["language"], lang)

    def test_qr_generate_uses_session_site_params_and_saves_pending(self):
        gen_payload = {
            "code": 0, "message": "OK",
            "data": {"url": "https://account.bilibili.com/h5/account-h5/auth/scan-web?qrcode_key=KEY123", "qrcode_key": "KEY123"},
        }
        captured = {}

        def fake_fresh(site="cn", cookies=None):
            captured["site"] = site
            captured["cookies"] = dict(cookies or {})
            return _fake_http(gen_payload)

        with mock.patch("bili_muse.auth._new_session_cookies", return_value={"buvid3": "B3", "b_nut": "1"}):
            with mock.patch("bili_muse.auth._fresh_http", side_effect=fake_fresh):
                res = auth.qr_generate("intl", came_from="cn")
        self.assertEqual(res["site"], "intl")
        self.assertEqual(captured["site"], "intl")
        self.assertEqual(captured["cookies"], {"buvid3": "B3", "b_nut": "1"})
        pending = config.load_pending_qr()
        self.assertEqual(pending["qrcode_key"], "KEY123")
        self.assertEqual(pending["site"], "intl")
        self.assertEqual(pending["came_from"], "cn")
        self.assertEqual(pending["session"], {"buvid3": "B3", "b_nut": "1"})

    def test_poll_once_48007_both_shapes_and_direction(self):
        shapes = (
            {"code": 48007, "message": "当前账号暂不支持在本版本登录"},
            {"code": 0, "data": {"code": 48007, "message": "当前账号暂不支持在本版本登录"}},
        )
        for payload in shapes:
            with mock.patch("bili_muse.auth._fresh_http", return_value=_fake_http(payload)):
                r = auth._poll_once("k", site="cn")
            self.assertEqual((r["state"], r["to_site"]), ("switch_site", "intl"))
        with mock.patch("bili_muse.auth._fresh_http", return_value=_fake_http({"code": 0, "data": {"code": 48007}})):
            r = auth._poll_once("k", site="intl")
        self.assertEqual((r["state"], r["to_site"]), ("switch_site", "cn"))

    def test_poll_once_sends_site_params_and_session(self):
        seen = {}

        class _RecHttp:
            def __init__(self):
                import httpx
                self.cookies = httpx.Cookies()

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def get(self, url, params=None, **kw):
                seen["params"] = dict(params or {})
                return _FakeResp({"code": 0, "data": {"code": 86101, "message": "未扫码"}})

        def fake_fresh(site="cn", cookies=None):
            seen["site"] = site
            seen["session"] = dict(cookies or {})
            return _RecHttp()

        with mock.patch("bili_muse.auth._fresh_http", side_effect=fake_fresh):
            r = auth._poll_once("KEY9", site="intl", session={"buvid3": "B3", "b_nut": "1"})
        self.assertEqual(r["state"], "pending_scan")
        self.assertEqual(seen["site"], "intl")
        self.assertEqual(seen["session"], {"buvid3": "B3", "b_nut": "1"})
        p = seen["params"]
        self.assertEqual(p["qrcode_key"], "KEY9")
        self.assertEqual(json.loads(p["x-bili-device-req-json"])["mobi_app"], "web_i")
        self.assertEqual(p["x-bili-locale-json"], auth._passport_params("intl")["x-bili-locale-json"])

    def test_qr_poll_48007_regenerates_other_site_qr(self):
        config.save_pending_qr("key-cn", "https://example.invalid/qr", site="cn", session={"buvid3": "B3"})
        fake_switch = {"state": "switch_site", "to_site": "intl", "message": "x"}
        fresh = {
            "ok": True, "action": "login_qr", "site": "intl",
            "login_url": "https://example.invalid/intl-qr", "qr_png_path": "C:/fake/qr.png",
            "expires_in_seconds": 180,
        }
        with mock.patch("bili_muse.auth._poll_once", return_value=fake_switch) as m_poll, \
                mock.patch("bili_muse.auth.qr_generate", return_value=fresh) as m_gen:
            res = auth.qr_poll(0)
        self.assertEqual(res["state"], "switch_site")
        self.assertEqual((res["from_site"], res["to_site"]), ("cn", "intl"))
        self.assertEqual(res["login_url"], fresh["login_url"])
        self.assertEqual(res["qr_png_path"], fresh["qr_png_path"])
        m_poll.assert_called_once_with("key-cn", "cn", {"buvid3": "B3"})
        m_gen.assert_called_once_with("intl", came_from="cn", session={"buvid3": "B3"})

    def test_qr_poll_loop_guard_stops_second_switch(self):
        config.save_pending_qr("key-intl", "https://example.invalid/qr", site="intl", came_from="cn", session={"buvid3": "B3"})
        fake_switch = {"state": "switch_site", "to_site": "cn", "message": "x"}
        with mock.patch("bili_muse.auth._poll_once", return_value=fake_switch), \
                mock.patch("bili_muse.auth.qr_generate") as m_gen:
            res = auth.qr_poll(0)
        self.assertEqual(res["state"], "site_loop")
        self.assertEqual(res["site"], "intl")
        self.assertIn("48007", res["message"])
        self.assertIn("login cookie", res["hint"])
        m_gen.assert_not_called()
        self.assertIsNone(config.load_pending_qr())

    def test_qr_poll_intl_success_persists_site_cookie(self):
        config.save_pending_qr("key-intl", "https://example.invalid/qr", site="intl")
        url = (
            "https://passport.bilibili.com/x/passport-login/web/crossDomain?"
            "DedeUserID=10001&DedeUserID__ckMd5=md5y&SESSDATA=sessI&bili_jct=csrfI&gourl=x"
        )
        with mock.patch("bili_muse.auth._fresh_http", return_value=_fake_http({"code": 0, "data": {"code": 0, "url": url}})), \
                mock.patch("bili_muse.auth.fetch_self_info", return_value={"mid": 10001, "uname": "国际号"}), \
                mock.patch("bili_muse.auth.enrich_cookies", side_effect=lambda c, cookies, info: cookies):
            res = auth.qr_poll(0)
        self.assertEqual(res["state"], "confirmed")
        self.assertEqual(res["site"], "intl")
        creds = config.load_creds()
        self.assertEqual(creds["site"], "intl")
        self.assertEqual(creds["cookies"]["user_site"], "OVERSEAS")
        self.assertEqual(creds["cookies"]["SESSDATA"], "sessI")
        self.assertEqual(creds["cookies"]["bili_jct"], "csrfI")

    def test_login_cookie_site_detection(self):
        raw_overseas = json.dumps({"SESSDATA": "s", "bili_jct": "j", "DedeUserID": "10001", "user_site": "OVERSEAS"})
        raw_plain = json.dumps({"SESSDATA": "s", "bili_jct": "j", "DedeUserID": "10001"})
        fake_info = {"mid": 10001, "uname": "国际号"}
        for raw, site_arg, want in (
            (raw_overseas, None, "intl"),
            (raw_plain, "intl", "intl"),
            (raw_overseas, "cn", "cn"),
            (raw_plain, None, "cn"),
        ):
            with mock.patch("bili_muse.auth.fetch_self_info", return_value=fake_info), \
                    mock.patch("bili_muse.auth.enrich_cookies", side_effect=lambda c, cookies, info: cookies):
                res = auth.login_cookie(raw, site=site_arg)
            self.assertEqual(res["site"], want, (site_arg, want))
            creds = config.load_creds()
            self.assertEqual(creds["site"], want)
            if want == "intl":
                self.assertEqual(creds["cookies"]["user_site"], "OVERSEAS")
            else:
                self.assertNotIn("user_site", creds["cookies"])

    def test_bili_client_site_from_cookie_and_referer(self):
        from bili_muse.http import BiliClient

        c = BiliClient({"SESSDATA": "s", "user_site": "OVERSEAS"})
        try:
            self.assertEqual(c.site, "intl")
            self.assertIn("site=OVERSEAS", c._http.headers["referer"])
        finally:
            c.close()
        c2 = BiliClient({"SESSDATA": "s"})
        try:
            self.assertEqual(c2.site, "cn")
            self.assertEqual(c2._http.headers["referer"], "https://www.bilibili.com/")
        finally:
            c2.close()

    def test_ops_envelope_carries_intl_site(self):
        config.save_creds({**MOCK_CREDS, "user_site": "OVERSEAS"}, {"mid": 10001, "uname": "国际号"}, site="intl")
        with mock.patch("bili_muse.ops_im.lookup_user", return_value={"uid": 42, "name": "小明", "face": None}):
            dry = ops_im.send_dm("42", "hi")
        self.assertEqual(dry["site"], "intl")
        self.assertTrue(dry["dry_run"])

    def test_whoami_without_creds(self):
        config.clear_creds()
        with self.assertRaises(AuthError) as ctx:
            auth.whoami()
        self.assertEqual(ctx.exception.exit_code, 3)
        self.assertIn("login", ctx.exception.hint or "")

    def test_qr_poll_states_and_success(self):
        config.save_pending_qr("key-1", "https://example.invalid/qr")

        class FakeResp:
            status_code = 200

            def __init__(self, payload):
                self._payload = payload

            def json(self):
                return self._payload

        class FakeHttp:
            def __init__(self, payload):
                self.payload = payload
                import httpx
                self.cookies = httpx.Cookies()

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def get(self, *a, **kw):
                return FakeResp(self.payload)

        # 未扫码
        with mock.patch("bili_muse.auth._fresh_http", return_value=FakeHttp({"code": 0, "data": {"code": 86101}})):
            self.assertEqual(auth.qr_poll(0)["state"], "pending_scan")
        # 已扫码待确认
        with mock.patch("bili_muse.auth._fresh_http", return_value=FakeHttp({"code": 0, "data": {"code": 86090}})):
            self.assertEqual(auth.qr_poll(0)["state"], "scanned_wait_confirm")
        # 成功
        url = (
            "https://passport.bilibili.com/x/passport-login/web/crossDomain?"
            "DedeUserID=10001&DedeUserID__ckMd5=md5x&SESSDATA=mock%2Csess&bili_jct=csrfx&gourl=x"
        )
        payload = {"code": 0, "data": {"code": 0, "url": url}}
        self.assertTrue(config.creds_path().exists())
        config.clear_creds()
        with mock.patch("bili_muse.auth._fresh_http", return_value=FakeHttp(payload)), \
                mock.patch("bili_muse.auth.fetch_self_info", return_value={"mid": 10001, "uname": "测试号"}), \
                mock.patch("bili_muse.auth.enrich_cookies", side_effect=lambda c, cookies, info: cookies):
            res = auth.qr_poll(0)
        self.assertEqual(res["state"], "confirmed")
        self.assertEqual(res["user"]["uname"], "测试号")
        creds = config.load_creds()
        self.assertEqual(creds["cookies"]["SESSDATA"], "mock,sess")
        self.assertEqual(creds["cookies"]["bili_jct"], "csrfx")
        self.assertIsNone(config.load_pending_qr())

    def test_qr_poll_without_pending(self):
        with self.assertRaises(InputError):
            auth.qr_poll(0)


class TestCliAndMcp(BaseCase):
    @mock.patch("bili_muse.ops_im.lookup_user", return_value={"uid": 42, "name": "小明", "face": None})
    def test_cli_dry_run_json(self, m_lookup):
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = cli.main(["send-dm", "--to", "42", "--text", "hello"])
        self.assertEqual(code, 0)
        out = json.loads(buf.getvalue())
        self.assertTrue(out["ok"] and out["dry_run"])

    def test_cli_input_error_json(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = cli.main(["send-dm", "--to", "abc", "--text", "hello"])
        self.assertEqual(code, 2)
        out = json.loads(buf.getvalue())
        self.assertFalse(out["ok"])
        self.assertEqual(out["error"]["type"], "input")

        buf = io.StringIO()
        with redirect_stdout(buf):
            code = cli.main(["no-such-command"])
        self.assertEqual(code, 2)
        self.assertFalse(json.loads(buf.getvalue())["ok"])

    def test_mcp_initialize_and_tools(self):
        resp = mcp_server.handle_message(
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}}
        )
        self.assertEqual(resp["id"], 1)
        self.assertEqual(resp["result"]["serverInfo"]["name"], "bili-muse")
        self.assertEqual(resp["result"]["protocolVersion"], "2025-06-18")

        resp = mcp_server.handle_message({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        names = [t["name"] for t in resp["result"]["tools"]]
        for expected in ("send_dm", "share_video", "reply_comment", "upload_video", "login_qr_start"):
            self.assertIn(expected, names)

        self.assertIsNone(mcp_server.handle_message({"jsonrpc": "2.0", "method": "notifications/initialized"}))

        with mock.patch("bili_muse.ops_im.lookup_user", return_value={"uid": 42, "name": "小明", "face": None}):
            resp = mcp_server.handle_message({
                "jsonrpc": "2.0", "id": 3, "method": "tools/call",
                "params": {"name": "send_dm", "arguments": {"to": "42", "text": "hello"}},
            })
        self.assertFalse(resp["result"]["isError"])
        payload = json.loads(resp["result"]["content"][0]["text"])
        self.assertTrue(payload["dry_run"])

        resp = mcp_server.handle_message({
            "jsonrpc": "2.0", "id": 4, "method": "tools/call",
            "params": {"name": "nope", "arguments": {}},
        })
        self.assertTrue(resp["result"]["isError"])

    def test_cli_login_qr_site_option(self):
        fake = {
            "ok": True, "action": "login_qr", "site": "intl", "login_url": "u",
            "qr_png_path": None, "expires_in_seconds": 180,
        }
        buf = io.StringIO()
        with mock.patch("bili_muse.auth.qr_generate", return_value=fake) as m_gen, redirect_stdout(buf):
            code = cli.main(["login", "qr", "--site", "intl"])
        self.assertEqual(code, 0)
        m_gen.assert_called_once_with("intl")
        self.assertEqual(json.loads(buf.getvalue())["site"], "intl")

        buf = io.StringIO()
        with redirect_stdout(buf):
            code = cli.main(["login", "qr", "--site", "tv"])
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(buf.getvalue())["error"]["type"], "input")

    def test_mcp_login_qr_start_site(self):
        fake = {"ok": True, "action": "login_qr", "site": "intl", "login_url": "u", "qr_png_path": None}
        with mock.patch("bili_muse.auth.qr_generate", return_value=fake) as m_gen:
            resp = mcp_server.handle_message({
                "jsonrpc": "2.0", "id": 5, "method": "tools/call",
                "params": {"name": "login_qr_start", "arguments": {"site": "intl"}},
            })
        payload = json.loads(resp["result"]["content"][0]["text"])
        self.assertEqual(payload["site"], "intl")
        m_gen.assert_called_once_with("intl")
        tools = {t["name"]: t for t in mcp_server.TOOLS}
        self.assertIn("site", tools["login_qr_start"]["inputSchema"]["properties"])

    def test_mcp_stdio_loop(self):
        lines = "\n".join([
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}),
            json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
            json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}),
        ]) + "\n"
        buf = io.StringIO()
        with mock.patch("sys.stdin", io.StringIO(lines)), redirect_stdout(buf):
            rc = mcp_server.run_stdio()
        self.assertEqual(rc, 0)
        outs = [json.loads(x) for x in buf.getvalue().strip().splitlines()]
        self.assertEqual([o["id"] for o in outs], [1, 2])
        self.assertTrue(outs[1]["result"]["tools"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
