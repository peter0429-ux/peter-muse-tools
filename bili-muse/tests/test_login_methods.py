"""bili-muse 0.4.0 登录方式测试：国际版邮箱/手机号密码登录、国内版短信验证码登录、人工验证码预请求。

全部离线（HTTP 一律 mock，不真实发码、不连网、不碰真实 ~/.bili-muse）。
敏感值（密码/邮箱/手机号/短信验证码/Cookie）在任何输出、错误、pending 文件中都不能出现。
"""

from __future__ import annotations

import base64
import io
import json
import os
import re
import shutil
import sys
import tempfile
import unittest
import urllib.parse
from contextlib import contextmanager, redirect_stdout
from pathlib import Path
from unittest import mock

import httpx
from Cryptodome.Cipher import PKCS1_v1_5
from Cryptodome.PublicKey import RSA

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from bili_muse import auth, cli, config, mcp_server  # noqa: E402
from bili_muse.errors import (  # noqa: E402
    ApiError,
    CaptchaRequiredError,
    InputError,
    NetworkError,
    RiskControlError,
)

TEST_KEY = RSA.generate(1024)
PUBLIC_KEY_PEM = TEST_KEY.publickey().export_key().decode("ascii")
HASH = "0123456789abcdef"
USERNAME = "alice@example.com"
PASSWORD = "P@ssw0rd!非常"
TEL = "13800138000"
TEL2 = "13912345678"
SMS_CODE = "246810"
SESS_VALUE = "sess-new,val"
NEW_CSRF = "csrf-new-val"
DEFAULT_SESSION = {"buvid3": "pre-b3", "buvid4": "pre-b4", "b_nut": "1700000000"}
ENV_KEYS = (
    "BILI_MUSE_HOME", "BILI_MUSE_ACCOUNT", "BILI_MUSE_USERNAME",
    "BILI_MUSE_PASSWORD", "BILI_MUSE_TEL", "BILI_MUSE_SMS_CODE",
)

GEETEST_CAPTCHA = {
    "captcha_type": "geetest",
    "captcha_token": "tok-gee",
    "captcha_validate": "validate-val",
    "captcha_seccode": "seccode-val|jordan",
    "captcha_challenge": "challenge-val",
}
GEETEST4_CAPTCHA = {
    "captcha_type": "geetest4",
    "captcha_token": "tok-gee4",
    "captcha_lot_number": "lot-1",
    "captcha_output": "output-1",
    "captcha_pass_token": "pass-1",
    "captcha_gen_time": "1700000000",
}
IMG_CAPTCHA = {
    "captcha_type": "img",
    "captcha_token": "tok-img",
    "captcha_image_code": "AB12C",
}


# ---------- 通用假对象 ----------

class _Cookie:
    def __init__(self, name, value):
        self.name = name
        self.value = value


class _Jar:
    def __init__(self, items=None):
        self._items = [_Cookie(k, v) for k, v in (items or {}).items()]

    def add(self, name, value):
        self._items = [c for c in self._items if c.name != name]
        self._items.append(_Cookie(name, value))

    def __iter__(self):
        return iter(self._items)


class _Cookies:
    def __init__(self, items=None):
        self.jar = _Jar(items)

    def add(self, name, value):
        self.jar.add(name, value)


class _FakeResp:
    def __init__(self, payload, status_code=200):
        self.payload = payload
        self.status_code = status_code

    def json(self):
        if isinstance(self.payload, Exception):
            raise self.payload
        return self.payload


class _FakeHttp:
    """伪造 passport HTTP 会话：记录每次 get/post，cookie jar 行为贴近 httpx。"""

    def __init__(self, handler, cookies=None):
        self.cookies = _Cookies(cookies)
        self.handler = handler
        self.calls = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def _call(self, method, url, params=None, data=None):
        p = dict(params or {})
        d = dict(data or {})
        self.calls.append({"method": method, "url": url, "params": p, "data": d})
        res = self.handler(method, url, p, d, self)
        return res if isinstance(res, _FakeResp) else _FakeResp(res)

    def get(self, url, params=None, **kw):
        return self._call("GET", url, params=params)

    def post(self, url, data=None, **kw):
        return self._call("POST", url, data=data)


def _fresh_factory(handler, *, on_create=None):
    """返回可替换 auth._fresh_http 的工厂；初始 cookie jar 等于传入的 session。"""
    def fake_fresh(site="cn", cookies=None):
        if on_create:
            on_create(site, dict(cookies or {}))
        return _FakeHttp(handler, cookies=cookies)
    return fake_fresh


class _FakeBiliClient:
    instances: list = []

    def __init__(self, cookies=None, site=None, **kw):
        self.cookies = dict(cookies or {})
        self.site = site
        self.kwargs = kw
        self.closed = False
        self.__class__.instances.append(self)

    def close(self):
        self.closed = True


@contextmanager
def _fake_login_finish(info=None):
    """拦截登录成功后的 nav 校验与 Cookie 补齐（不连网）。"""
    info = dict(info or {"mid": 20002, "uname": "新号", "level": 5, "vip": False})
    _FakeBiliClient.instances = []
    with mock.patch("bili_muse.auth.BiliClient", _FakeBiliClient), \
            mock.patch("bili_muse.auth.fetch_self_info", return_value=info) as m_info, \
            mock.patch("bili_muse.auth.enrich_cookies",
                       side_effect=lambda client, cookies, info=None: dict(cookies)) as m_enrich:
        yield {"info": info, "fetch": m_info, "enrich": m_enrich}


def _assert_no_secrets(test, obj, secrets):
    text = obj if isinstance(obj, str) else json.dumps(obj, ensure_ascii=False, default=str)
    for secret in secrets:
        for form in (secret, urllib.parse.quote(secret, safe="")):
            if len(form) >= 4:
                test.assertNotIn(form, text, f"泄露敏感值：{secret!r}")


def _run_cli(argv):
    buf = io.StringIO()
    with redirect_stdout(buf):
        code = cli.main(argv)
    text = buf.getvalue()
    return code, json.loads(text), text


def _html_cfg(html: str) -> dict:
    m = re.search(r'<script id="bili-muse-cfg" type="application/json">(.*?)</script>', html, re.S)
    assert m, "辅助页缺少 cfg JSON"
    return json.loads(m.group(1))


def _captcha_payload(ctype="geetest", token="tok-gee", gt="gt-val", challenge="ch-val"):
    data = {"type": ctype, "token": token, "geetest": {"gt": gt, "challenge": challenge}}
    return {"code": 0, "message": "OK", "data": data}


def _login_success_payload(mid="20002", sess=SESS_VALUE, csrf=NEW_CSRF, status=0, url=None):
    if url is None:
        url = (
            "https://passport.bilibili.com/x/passport-login/web/crossDomain?"
            f"DedeUserID={mid}&DedeUserID__ckMd5=md5new&SESSDATA={urllib.parse.quote(sess, safe='')}"
            f"&bili_jct={csrf}&gourl=x"
        )
    return {
        "code": 0,
        "message": "0",
        "data": {
            "status": status,
            "url": url,
            "refresh_token": "refresh-tok",
            "timestamp": 1700000000,
        },
    }


def _save_existing(mid="10001", uname="已有号", *, site="cn", tags=None, note="", active=True):
    cookies = {
        "SESSDATA": f"sess-old-{mid}",
        "bili_jct": f"csrf-old-{mid}",
        "DedeUserID": str(mid),
        "DedeUserID__ckMd5": f"md5-old-{mid}",
        "buvid3": "old-b3",
        "buvid4": "old-b4",
    }
    if site == "intl":
        cookies["user_site"] = "OVERSEAS"
    return config.save_creds(
        cookies, {"mid": int(mid), "uname": uname, "level": 5, "vip": False},
        site=site, tags=tags, note=note, activate=active,
    )


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="bili-muse-040-"))
        self._old_env = {k: os.environ.get(k) for k in ENV_KEYS}
        os.environ["BILI_MUSE_HOME"] = str(self.tmp / "home")
        for key in ENV_KEYS:
            if key != "BILI_MUSE_HOME":
                os.environ.pop(key, None)
        _FakeBiliClient.instances = []

    def tearDown(self):
        for key, value in self._old_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        shutil.rmtree(self.tmp, ignore_errors=True)

    @property
    def home(self) -> Path:
        return Path(os.environ["BILI_MUSE_HOME"])

    def home_text(self) -> str:
        chunks = []
        if self.home.exists():
            for path in sorted(self.home.rglob("*")):
                if path.is_file():
                    chunks.append(path.read_text(encoding="utf-8", errors="replace"))
        return "\n".join(chunks)


# ---------- 纯函数 / 校验 / 错误信封 ----------

class TestLoginHelpers(Base):
    def test_rsa_encrypt_roundtrip_uses_hash_plus_plaintext(self):
        enc = auth._encrypt_password(PASSWORD, HASH, PUBLIC_KEY_PEM)
        self.assertIsInstance(enc, str)
        raw = base64.b64decode(enc)
        cipher = PKCS1_v1_5.new(TEST_KEY)
        sentinel = b"__bad__"
        plain = cipher.decrypt(raw, sentinel)
        self.assertEqual(plain, (HASH + PASSWORD).encode("utf-8"))
        self.assertNotIn(PASSWORD.encode("utf-8"), raw)
        self.assertNotIn(HASH.encode("utf-8"), raw)

        other = RSA.generate(1024)
        self.assertEqual(PKCS1_v1_5.new(other).decrypt(raw, sentinel), sentinel)

    def test_redact_and_mask_phone(self):
        encoded_user = urllib.parse.quote(USERNAME, safe="")
        msg = f"bad {USERNAME} / {encoded_user} pwd={PASSWORD} tel={TEL} code={SMS_CODE}"
        red = auth._redact(msg, USERNAME, PASSWORD, TEL, SMS_CODE)
        self.assertNotIn(USERNAME, red)
        self.assertNotIn(encoded_user, red)
        self.assertNotIn(PASSWORD, red)
        self.assertNotIn(TEL, red)
        self.assertNotIn(SMS_CODE, red)
        self.assertIn("***", red)
        self.assertEqual(auth._redact(None, USERNAME), "")
        self.assertEqual(auth.mask_phone(TEL), "138****8000")
        self.assertEqual(auth.mask_phone("91234567", "852"), "912*4567")
        self.assertEqual(auth.mask_phone("12345"), "1***5")
        self.assertEqual(auth.mask_phone("12"), "**")
        self.assertEqual(auth.mask_phone(""), "")

    def test_phone_and_cid_validation(self):
        self.assertEqual(auth._normalize_cid(None), "86")
        self.assertEqual(auth._normalize_cid(""), "86")
        self.assertEqual(auth._normalize_cid("+86"), "86")
        self.assertEqual(auth._normalize_cid(" 852 "), "852")
        for bad in ("86a", "12345", "8 6", "-1"):
            with self.assertRaises(InputError):
                auth._normalize_cid(bad)

        self.assertEqual(auth._validate_phone(" 13800138000 ", "86"), TEL)
        self.assertEqual(auth._validate_phone("91234567", "852"), "91234567")
        self.assertEqual(auth._validate_phone("123456789012345", "1"), "123456789012345")
        for tel, cid in (
            ("", "86"), ("12800138000", "86"), ("1380013800", "86"),
            ("1380013800a", "86"), ("+8613800138000", "86"),
            ("1234567890123456", "1"), ("138 0013 8000", "86"),
        ):
            with self.assertRaises(InputError):
                auth._validate_phone(tel, cid)

    def test_captcha_form_fields_three_types_and_missing(self):
        self.assertEqual(auth._captcha_form_fields(GEETEST_CAPTCHA, "intl"), ({
            "token": "tok-gee",
            "validate": "validate-val",
            "seccode": "seccode-val|jordan",
            "challenge": "challenge-val",
        }, "geetest"))
        self.assertEqual(auth._captcha_form_fields(GEETEST4_CAPTCHA, "intl"), ({
            "token": "tok-gee4",
            "lot_number": "lot-1",
            "captcha_output": "output-1",
            "pass_token": "pass-1",
            "gen_time": "1700000000",
        }, "geetest4"))
        self.assertEqual(auth._captcha_form_fields(IMG_CAPTCHA, "cn"), ({
            "token": "tok-img",
            "captcha": "AB12C",
        }, "img"))

        # 不传 captcha_type 时按字段推断
        no_type_4 = {k: v for k, v in GEETEST4_CAPTCHA.items() if k != "captcha_type"}
        self.assertEqual(auth._captcha_form_fields(no_type_4, "cn")[1], "geetest4")
        no_type_img = {"captcha_token": "t", "captcha_image_code": "ABCDE"}
        self.assertEqual(auth._captcha_form_fields(no_type_img, "cn"),
                         ({"token": "t", "captcha": "ABCDE"}, "img"))
        only_token = {"captcha_token": "t"}
        with self.assertRaises(CaptchaRequiredError) as ctx:
            auth._captcha_form_fields(only_token, "intl")
        self.assertEqual(ctx.exception.exit_code, 7)
        self.assertIn("captcha_validate", ctx.exception.hint or "")
        self.assertIn("login captcha", ctx.exception.hint or "")

        with self.assertRaises(CaptchaRequiredError) as ctx:
            auth._captcha_form_fields(None, "cn")
        self.assertEqual(ctx.exception.kind, "captcha_required")
        self.assertIn("captcha_token", ctx.exception.hint or "")

        bad_type = {**GEETEST_CAPTCHA, "captcha_type": "unknown"}
        with self.assertRaises(InputError):
            auth._captcha_form_fields(bad_type, "cn")

    def test_captcha_required_envelope_exit_code_and_cli_json(self):
        err = CaptchaRequiredError("需要验证码", code=-105, hint="先 login captcha")
        self.assertEqual((err.kind, err.exit_code), ("captcha_required", 7))
        env = err.to_dict()
        self.assertFalse(env["ok"])
        self.assertEqual(env["error"]["type"], "captcha_required")
        self.assertEqual(env["error"]["code"], -105)

        os.environ["BILI_MUSE_PASSWORD"] = PASSWORD
        code, out, text = _run_cli(["login", "password", "--username", USERNAME])
        self.assertEqual(code, 7)
        self.assertFalse(out["ok"])
        self.assertEqual(out["error"]["type"], "captcha_required")
        self.assertIn("login captcha", out["error"]["hint"])
        _assert_no_secrets(self, text, [USERNAME, PASSWORD])

    def test_html_json_escaping(self):
        raw = {"x": "</script>&\"'", "token": "t"}
        escaped = auth._html_json(raw)
        self.assertNotIn("<", escaped)
        self.assertNotIn(">", escaped)
        self.assertNotIn("&", escaped)
        self.assertEqual(json.loads(escaped), raw)

    def test_passport_json_error_mapping(self):
        self.assertEqual(auth._passport_json(_FakeResp({"code": 0}), "测试"), {"code": 0})
        with self.assertRaises(RiskControlError) as ctx:
            auth._passport_json(_FakeResp({"code": -412}, 412), "测试")
        self.assertEqual(ctx.exception.exit_code, 6)
        with self.assertRaises(NetworkError) as ctx:
            auth._passport_json(_FakeResp({"code": 0}, 502), "测试")
        self.assertEqual(ctx.exception.exit_code, 5)
        with self.assertRaises(ApiError):
            auth._passport_json(_FakeResp(ValueError("not json")), "测试")
        with self.assertRaises(ApiError):
            auth._passport_json(_FakeResp([1, 2, 3]), "测试")

    def test_reject_phone_in_account_extras(self):
        auth._reject_phone_in_account_extras(TEL, ["muse", "138****8000"], "备注 138****8000")
        with self.assertRaises(InputError) as ctx:
            auth._reject_phone_in_account_extras(TEL, [f"tel:{TEL}"], None)
        self.assertIn("脱敏", ctx.exception.hint or "")
        with self.assertRaises(InputError):
            auth._reject_phone_in_account_extras(TEL, None, f"我的手机 {TEL}")


# ---------- 人工验证码预请求 + 辅助页 ----------

class TestCaptchaPreRequest(Base):
    def test_geetest_intl_saves_pending_session_and_helper(self):
        seen = {}
        payload = _captcha_payload("geetest", "tok-gee", "gt-val", "ch-val")

        def handler(method, url, params, data, client):
            seen["method"] = method
            seen["url"] = url
            seen["params"] = params
            client.cookies.add("buvid3", "server-b3")
            return payload

        def on_create(site, cookies):
            seen["site"] = site
            seen["session"] = cookies

        with mock.patch("bili_muse.auth._new_session_cookies", return_value=dict(DEFAULT_SESSION)), \
                mock.patch("bili_muse.auth._fresh_http",
                           side_effect=_fresh_factory(handler, on_create=on_create)):
            out = auth.login_captcha("intl")

        self.assertTrue(out["ok"])
        self.assertEqual(out["action"], "login_captcha")
        self.assertEqual(out["site"], "intl")
        self.assertEqual(out["captcha_type"], "geetest")
        self.assertEqual(out["captcha_token"], "tok-gee")
        self.assertEqual(out["captcha_gt"], "gt-val")
        self.assertEqual(out["captcha_challenge"], "ch-val")
        self.assertNotIn("captcha_image_url", out)
        self.assertIn("login password", out["next"])
        self.assertIn("login sms-send", out["next"])
        self.assertNotIn("buvid", json.dumps(out))

        self.assertEqual(seen["method"], "GET")
        self.assertEqual(seen["url"], auth.CAPTCHA_URL)
        self.assertEqual(seen["site"], "intl")
        self.assertEqual(seen["session"], DEFAULT_SESSION)
        self.assertEqual(seen["params"]["source"], "main-fe")
        self.assertEqual(seen["params"]["web_location"], "333.1228")
        self.assertEqual(
            json.loads(seen["params"]["x-bili-device-req-json"])["mobi_app"], "web_i"
        )

        pending = config.load_pending_login()
        self.assertEqual(pending["kind"], "captcha")
        self.assertEqual(pending["site"], "intl")
        self.assertEqual(pending["captcha_type"], "geetest")
        self.assertEqual(pending["token"], "tok-gee")
        self.assertEqual(pending["gt"], "gt-val")
        self.assertEqual(pending["challenge"], "ch-val")
        self.assertEqual(pending["session"].get("buvid3"), "server-b3")
        self.assertEqual(pending["session"].get("b_nut"), DEFAULT_SESSION["b_nut"])
        self.assertNotIn("user_site", pending["session"])

        html_path = config.captcha_html_path()
        self.assertEqual(out["helper_html_path"], str(html_path))
        self.assertTrue(html_path.is_file())
        html = html_path.read_text(encoding="utf-8")
        self.assertIn("https://static.geetest.com/static/tools/gt.js", html)
        self.assertIn("initGeetest", html)
        self.assertIn('maxlength="5"', html)
        cfg = _html_cfg(html)
        self.assertEqual(cfg["site"], "intl")
        self.assertEqual(cfg["captcha_type"], "geetest")
        self.assertEqual(cfg["token"], "tok-gee")
        self.assertEqual(cfg["gt"], "gt-val")
        self.assertEqual(cfg["challenge"], "ch-val")
        self.assertEqual(cfg["image_url"], "")
        self.assertNotIn("buvid", html)

    def test_geetest4_cn_helper_and_pending(self):
        seen = {}
        payload = {
            "code": 0,
            "data": {"type": "geetest4", "token": "tok-gee4", "geetest": {"gt": "gt4-val"}},
        }

        def handler(method, url, params, data, client):
            seen["params"] = params
            return payload

        with mock.patch("bili_muse.auth._new_session_cookies", return_value=dict(DEFAULT_SESSION)), \
                mock.patch("bili_muse.auth._fresh_http", side_effect=_fresh_factory(handler)):
            out = auth.login_captcha()

        self.assertEqual(out["site"], "cn")
        self.assertEqual(out["captcha_type"], "geetest4")
        self.assertEqual(out["captcha_gt"], "gt4-val")
        self.assertEqual(out["captcha_challenge"], "")
        self.assertNotIn("captcha_image_url", out)
        self.assertEqual(seen["params"]["source"], "main-fe")
        self.assertEqual(json.loads(seen["params"]["x-bili-device-req-json"])["mobi_app"], "web_cn")
        html = Path(out["helper_html_path"]).read_text(encoding="utf-8")
        self.assertIn("https://static.geetest.com/v4/gt4.js", html)
        self.assertIn("initGeetest4", html)
        self.assertIn("captchaId: data.gt", html)
        self.assertIn('data.captcha_type === "geetest4"', html)
        cfg = _html_cfg(html)
        self.assertEqual(cfg["captcha_type"], "geetest4")
        self.assertEqual(cfg["gt"], "gt4-val")
        pending = config.load_pending_login()
        self.assertEqual(pending["captcha_type"], "geetest4")
        self.assertEqual(pending["token"], "tok-gee4")

    def test_legacy_flat_fields_and_image_captcha(self):
        legacy = {
            "code": 0,
            "data": {
                "recaptcha_type": "geetest",
                "recaptcha_token": "tok-old",
                "gee_gt": "gt-old",
                "gee_challenge": "ch-old",
            },
        }
        with mock.patch("bili_muse.auth._new_session_cookies", return_value=dict(DEFAULT_SESSION)), \
                mock.patch("bili_muse.auth._fresh_http",
                           side_effect=_fresh_factory(lambda *a: legacy)):
            old = auth.login_captcha("intl")
        self.assertEqual((old["captcha_type"], old["captcha_token"]), ("geetest", "tok-old"))
        self.assertEqual((old["captcha_gt"], old["captcha_challenge"]), ("gt-old", "ch-old"))

        img = {
            "code": 0,
            "data": {"type": "image", "token": "tok/img?x=1"},
        }
        with mock.patch("bili_muse.auth._new_session_cookies", return_value=dict(DEFAULT_SESSION)), \
                mock.patch("bili_muse.auth._fresh_http",
                           side_effect=_fresh_factory(lambda *a: img)):
            out = auth.login_captcha("cn")
        self.assertEqual(out["captcha_type"], "img")
        self.assertNotIn("captcha_gt", out)
        img_url = out["captcha_image_url"]
        self.assertTrue(img_url.startswith("https://api.bilibili.com/x/recaptcha/img?_="))
        self.assertIn("&token=tok%2Fimg%3Fx%3D1", img_url)
        html = Path(out["helper_html_path"]).read_text(encoding="utf-8")
        self.assertIn('maxlength="5"', html)
        self.assertIn("code.length !== 5", html)
        self.assertIn("请输入图片中的 5 位字符", html)
        cfg = _html_cfg(html)
        self.assertEqual(cfg["captcha_type"], "img")
        self.assertEqual(cfg["image_url"], img_url)
        self.assertNotIn('"gt": "gt-val"', html)
        pending = config.load_pending_login()
        self.assertEqual((pending["kind"], pending["captcha_type"], pending["token"]),
                         ("captcha", "img", "tok/img?x=1"))

    def test_captcha_api_and_payload_errors(self):
        cases = [
            ({"code": -400, "message": "bad request"}, "bad request"),
            ({"code": 0, "data": {"type": "geetest", "geetest": {"gt": "g", "challenge": "c"}}}, "token"),
            ({"code": 0, "data": {"type": "geetest", "token": "t", "geetest": {"gt": "g"}}}, "challenge"),
            ({"code": 0, "data": {"type": "geetest4", "token": "t", "geetest": {}}}, "gt"),
            ({"code": 0, "data": "not-an-object"}, "data"),
        ]
        for payload, needle in cases:
            with self.subTest(payload=payload):
                with mock.patch("bili_muse.auth._new_session_cookies", return_value=dict(DEFAULT_SESSION)), \
                        mock.patch("bili_muse.auth._fresh_http",
                                   side_effect=_fresh_factory(lambda *a, p=payload: p)):
                    with self.assertRaises(ApiError) as ctx:
                        auth.login_captcha("cn")
                self.assertIn(needle, ctx.exception.message)

    def test_helper_write_failure_still_saves_pending(self):
        blocker = self.home / "login-captcha.html"
        blocker.mkdir(parents=True, exist_ok=True)
        payload = _captcha_payload()
        with mock.patch("bili_muse.auth._new_session_cookies", return_value=dict(DEFAULT_SESSION)), \
                mock.patch("bili_muse.auth._fresh_http",
                           side_effect=_fresh_factory(lambda *a: payload)), \
                mock.patch("bili_muse.config.captcha_html_path", return_value=blocker):
            out = auth.login_captcha("cn")
        self.assertIsNone(out["helper_html_path"])
        self.assertIn("写入失败", out["next"])
        self.assertIn("login captcha", out["next"])
        self.assertIsNotNone(config.load_pending_login())

    def test_logout_clears_pending_login_and_helper_html(self):
        payload = _captcha_payload()
        with mock.patch("bili_muse.auth._new_session_cookies", return_value=dict(DEFAULT_SESSION)), \
                mock.patch("bili_muse.auth._fresh_http",
                           side_effect=_fresh_factory(lambda *a: payload)):
            auth.login_captcha("cn")
        self.assertTrue(config.pending_login_path().exists())
        self.assertTrue(config.captcha_html_path().exists())
        res = auth.logout(all=True)
        self.assertTrue(res["ok"])
        self.assertIsNone(config.load_pending_login())
        self.assertFalse(config.pending_login_path().exists())
        self.assertFalse(config.captcha_html_path().exists())


# ---------- 密码登录（国际版邮箱/手机号 + 国内版同一接口） ----------

class TestPasswordLogin(Base):
    def _pending(self, token="tok-gee", site="intl"):
        config.save_pending_captcha(
            site=site, captcha_type="geetest", token=token, gt="g", challenge="c",
            session=dict(DEFAULT_SESSION),
        )
        config.captcha_html_path().parent.mkdir(parents=True, exist_ok=True)
        config.captcha_html_path().write_text("helper", encoding="utf-8")

    def _handler(self, records, *, login_payload=None, key_payload=None, add_cookies=None,
                 raise_on_login=None):
        key_payload = key_payload if key_payload is not None else {
            "code": 0, "data": {"hash": HASH, "key": PUBLIC_KEY_PEM},
        }
        login_payload = login_payload if login_payload is not None else _login_success_payload()
        add_cookies = add_cookies if add_cookies is not None else {"buvid3": "jar-b3", "sid": "sid-new"}

        def handler(method, url, params, data, client):
            if method == "GET" and url == auth.LOGIN_KEY_URL:
                records.setdefault("calls", []).append("key")
                records["key_params"] = params
                return key_payload
            if method == "POST" and url == auth.LOGIN_URL:
                records.setdefault("calls", []).append("login")
                records["login_form"] = data
                if raise_on_login is not None:
                    raise raise_on_login
                for k, v in add_cookies.items():
                    client.cookies.add(k, v)
                return login_payload
            raise AssertionError(f"unexpected request: {method} {url}")

        return handler

    def _success_call(self, handler, *, site="intl", info=None, username=USERNAME,
                      password=PASSWORD, captcha=GEETEST_CAPTCHA, **kwargs):
        seen = {}

        def on_create(site_arg, cookies_arg):
            seen["site"] = site_arg
            seen["session"] = cookies_arg

        with mock.patch("bili_muse.auth._new_session_cookies",
                        return_value=dict(DEFAULT_SESSION)) as m_new, \
                mock.patch("bili_muse.auth._fresh_http",
                           side_effect=_fresh_factory(handler, on_create=on_create)):
            with _fake_login_finish(info=info) as finish:
                result = auth.login_password(
                    site, username=username, password=password, captcha=captcha, **kwargs,
                )
        return result, seen, m_new, finish

    def test_password_login_intl_success_full_flow(self):
        _save_existing("10001", "已有号", site="intl", tags=["muse"], note="自用")
        self._pending()
        records = {}
        handler = self._handler(records)

        result, seen, m_new, finish = self._success_call(
            handler, info={"mid": 20002, "uname": "新号", "level": 5, "vip": False},
            tags=["user", "新"], note="邮箱号", activate=False,
        )

        self.assertTrue(result["ok"])
        self.assertEqual(result["action"], "login_password")
        self.assertTrue(result["logged_in"])
        self.assertEqual(result["site"], "intl")
        self.assertEqual(result["user"]["uname"], "新号")
        self.assertEqual(Path(result["credential_file"]).name, "accounts.json")
        self.assertEqual(result["account"]["id"], "20002")
        self.assertEqual(result["account"]["site"], "intl")
        self.assertEqual(result["account"]["tags"], ["user", "新"])
        self.assertEqual(result["account"]["note"], "邮箱号")
        _assert_no_secrets(self, result, [USERNAME, PASSWORD, SESS_VALUE, NEW_CSRF, "refresh-tok"])

        self.assertEqual(records["calls"], ["key", "login"])
        self.assertEqual(seen["site"], "intl")
        self.assertEqual(seen["session"], DEFAULT_SESSION)
        m_new.assert_not_called()
        self.assertTrue(records["key_params"]["_"].isdigit())

        form = records["login_form"]
        self.assertEqual(form["source"], "main_web")
        self.assertEqual(form["username"], USERNAME)
        self.assertEqual(form["go_url"], "")
        self.assertEqual(form["token"], "tok-gee")
        self.assertEqual(form["validate"], "validate-val")
        self.assertEqual(form["seccode"], "seccode-val|jordan")
        self.assertEqual(form["challenge"], "challenge-val")
        self.assertNotIn(PASSWORD, form["password"])
        self.assertNotEqual(form["password"], PASSWORD)
        plain = PKCS1_v1_5.new(TEST_KEY).decrypt(base64.b64decode(form["password"]), b"__bad__")
        self.assertEqual(plain, (HASH + PASSWORD).encode("utf-8"))

        self.assertEqual(len(_FakeBiliClient.instances), 1)
        client = _FakeBiliClient.instances[0]
        self.assertEqual(client.site, "intl")
        self.assertEqual(client.cookies.get("user_site"), "OVERSEAS")
        self.assertEqual(client.cookies.get("SESSDATA"), SESS_VALUE)
        self.assertEqual(client.cookies.get("bili_jct"), NEW_CSRF)
        self.assertEqual(client.cookies.get("DedeUserID"), "20002")
        self.assertEqual(client.cookies.get("buvid3"), "jar-b3")
        self.assertTrue(client.closed)
        finish["fetch"].assert_called_once()
        finish["enrich"].assert_called_once()

        self.assertIsNone(config.load_pending_login())
        self.assertFalse(config.pending_login_path().exists())
        self.assertFalse(config.captcha_html_path().exists())

        store = config.load_accounts_store()
        self.assertEqual(store["active"], "10001")  # 新账号默认不抢 active
        new_acct = store["accounts"]["20002"]
        self.assertEqual(new_acct["site"], "intl")
        self.assertEqual(new_acct["tags"], ["user", "新"])
        self.assertEqual(new_acct["note"], "邮箱号")
        self.assertEqual(new_acct["cookies"]["user_site"], "OVERSEAS")
        self.assertEqual(new_acct["cookies"]["SESSDATA"], SESS_VALUE)
        self.assertEqual(new_acct["cookies"]["bili_jct"], NEW_CSRF)
        self.assertEqual(new_acct["cookies"]["DedeUserID"], "20002")
        self.assertEqual(new_acct["cookies"]["buvid3"], "jar-b3")
        self.assertEqual(new_acct["cookies"]["buvid4"], "pre-b4")
        self.assertEqual(store["accounts"]["10001"]["cookies"]["SESSDATA"], "sess-old-10001")
        self.assertEqual(config.load_creds()["id"], "10001")

        # 落盘文件里也不应出现密码/邮箱（Cookie 本身需要保存，不在此断言）
        _assert_no_secrets(self, self.home_text(), [USERNAME, PASSWORD])

    def test_password_login_same_mid_merges_and_activate_switches(self):
        _save_existing("10001", "已有号", site="intl", tags=["muse"], note="自用")
        records1 = {}
        self._pending()
        result1, _, _, _ = self._success_call(
            self._handler(records1), info={"mid": 10001, "uname": "已有号"},
            tags=["学习"], note=None, activate=False,
        )
        self.assertEqual(Path(result1["credential_file"]).name, "credentials.json")
        store = config.load_accounts_store()
        self.assertEqual(store["active"], "10001")
        self.assertEqual(store["accounts"]["10001"]["tags"], ["muse", "学习"])
        self.assertEqual(store["accounts"]["10001"]["note"], "自用")
        self.assertEqual(store["accounts"]["10001"]["cookies"]["SESSDATA"], SESS_VALUE)
        self.assertEqual(len(store["accounts"]), 1)

        records2 = {}
        self._pending()
        result2, _, _, _ = self._success_call(
            self._handler(records2), info={"mid": 20002, "uname": "新号"},
            tags=["user"], note="新号备注", activate=True,
        )
        self.assertEqual(Path(result2["credential_file"]).name, "credentials.json")
        store = config.load_accounts_store()
        self.assertEqual(store["active"], "20002")
        self.assertEqual(store["accounts"]["20002"]["tags"], ["user"])
        self.assertEqual(store["accounts"]["20002"]["note"], "新号备注")
        self.assertEqual(store["accounts"]["20002"]["cookies"]["user_site"], "OVERSEAS")
        self.assertEqual(store["accounts"]["10001"]["tags"], ["muse", "学习"])
        self.assertEqual(config.load_creds()["id"], "20002")
        self.assertEqual(config.load_creds()["cookies"]["DedeUserID"], "20002")

    def test_password_login_verification_required_does_not_save_cookies(self):
        self._pending()
        records = {}
        handler = self._handler(
            records,
            login_payload={
                "code": 0, "data": {"status": 2, "url": "https://example.invalid/verify?token=abc"},
            },
            add_cookies={"SESSDATA": "should-not-save"},
        )
        with mock.patch("bili_muse.auth._new_session_cookies", return_value=dict(DEFAULT_SESSION)), \
                mock.patch("bili_muse.auth._fresh_http", side_effect=_fresh_factory(handler)):
            res = auth.login_password(
                "intl", username=USERNAME, password=PASSWORD, captcha=GEETEST_CAPTCHA,
                tags=["user"], note="x", activate=True,
            )
        self.assertTrue(res["ok"])
        self.assertFalse(res["logged_in"])
        self.assertEqual(res["state"], "verification_required")
        self.assertEqual(res["verification_url"], "https://example.invalid/verify?token=abc")
        self.assertEqual(res["status"], 2)
        self.assertIn("verification_url", res["message"])
        self.assertNotIn("account", res)
        self.assertNotIn("credential_file", res)
        _assert_no_secrets(self, res, [USERNAME, PASSWORD, "should-not-save"])
        self.assertIsNone(config.load_pending_login())
        self.assertFalse(config.captcha_html_path().exists())
        self.assertFalse(config.accounts_path().exists())
        self.assertFalse(config.creds_path().exists())
        self.assertNotIn("should-not-save", self.home_text())

        # data.status != 0 且没有 url 的文案分支
        self._pending()
        records2 = {}
        handler2 = self._handler(records2, login_payload={"code": 0, "data": {"status": 3}})
        with mock.patch("bili_muse.auth._new_session_cookies", return_value=dict(DEFAULT_SESSION)), \
                mock.patch("bili_muse.auth._fresh_http", side_effect=_fresh_factory(handler2)):
            res2 = auth.login_password(
                "intl", username=USERNAME, password=PASSWORD, captcha=GEETEST_CAPTCHA,
            )
        self.assertTrue(res2["ok"])
        self.assertFalse(res2["logged_in"])
        self.assertIsNone(res2["verification_url"])
        self.assertEqual(res2["status"], 3)
        self.assertIn("未返回 verification_url", res2["message"])
        self.assertFalse(config.accounts_path().exists())

    def test_password_login_minus_105_is_captcha_required_and_redacted(self):
        self._pending()
        records = {}
        encoded_user = urllib.parse.quote(USERNAME, safe="")
        handler = self._handler(
            records,
            login_payload={
                "code": -105,
                "message": f"验证码错误 {USERNAME} / {encoded_user} pwd={PASSWORD}",
            },
            add_cookies={"SESSDATA": "should-not-save"},
        )
        with mock.patch("bili_muse.auth._new_session_cookies", return_value=dict(DEFAULT_SESSION)), \
                mock.patch("bili_muse.auth._fresh_http", side_effect=_fresh_factory(handler)):
            with self.assertRaises(CaptchaRequiredError) as ctx:
                auth.login_password(
                    "intl", username=USERNAME, password=PASSWORD, captcha=GEETEST_CAPTCHA,
                )
        err = ctx.exception
        self.assertEqual((err.kind, err.exit_code, err.code), ("captcha_required", 7, -105))
        env = err.to_dict()
        self.assertIn("人工验证码", env["error"]["message"])
        self.assertIn("login captcha", env["error"]["hint"])
        _assert_no_secrets(self, json.dumps(env, ensure_ascii=False), [USERNAME, PASSWORD])
        self.assertEqual(records["calls"], ["key", "login"])
        self.assertIsNone(config.load_pending_login())
        self.assertFalse(config.captcha_html_path().exists())
        self.assertFalse(config.accounts_path().exists())
        self.assertFalse(config.creds_path().exists())

    def test_password_login_other_errors_clear_pending_and_redact(self):
        # 业务码非 0
        self._pending()
        records = {}
        handler = self._handler(
            records,
            login_payload={"code": -629, "message": f"账号 {USERNAME} 密码 {PASSWORD} 错误"},
            add_cookies={"SESSDATA": "should-not-save"},
        )
        with mock.patch("bili_muse.auth._new_session_cookies", return_value=dict(DEFAULT_SESSION)), \
                mock.patch("bili_muse.auth._fresh_http", side_effect=_fresh_factory(handler)):
            with self.assertRaises(ApiError) as ctx:
                auth.login_password(
                    "intl", username=USERNAME, password=PASSWORD, captcha=GEETEST_CAPTCHA,
                )
        self.assertEqual(ctx.exception.code, -629)
        self.assertEqual(ctx.exception.exit_code, 4)
        _assert_no_secrets(self, json.dumps(ctx.exception.to_dict(), ensure_ascii=False),
                           [USERNAME, PASSWORD])
        self.assertIsNone(config.load_pending_login())
        self.assertFalse(config.captcha_html_path().exists())
        self.assertFalse(config.accounts_path().exists())

        # code=0 但 data 为空
        for payload in ({"code": 0}, {"code": 0, "data": {}}, {"code": 0, "data": None}):
            with self.subTest(payload=payload):
                self._pending()
                records = {}
                handler = self._handler(records, login_payload=payload, add_cookies={})
                with mock.patch("bili_muse.auth._new_session_cookies", return_value=dict(DEFAULT_SESSION)), \
                        mock.patch("bili_muse.auth._fresh_http", side_effect=_fresh_factory(handler)):
                    with self.assertRaises(ApiError) as ctx:
                        auth.login_password(
                            "intl", username=USERNAME, password=PASSWORD, captcha=GEETEST_CAPTCHA,
                        )
                self.assertIn("data 为空", ctx.exception.message)
                self.assertIsNone(config.load_pending_login())
                self.assertFalse(config.accounts_path().exists())

    def test_password_login_key_and_network_errors(self):
        # key 接口业务错误：不发起 login POST，pending 保留（验证码未被消费），消息脱敏
        self._pending()
        records = {}
        handler = self._handler(
            records,
            key_payload={"code": -400, "message": f"bad {USERNAME} {PASSWORD}"},
        )
        with mock.patch("bili_muse.auth._new_session_cookies", return_value=dict(DEFAULT_SESSION)), \
                mock.patch("bili_muse.auth._fresh_http", side_effect=_fresh_factory(handler)):
            with self.assertRaises(ApiError) as ctx:
                auth.login_password(
                    "intl", username=USERNAME, password=PASSWORD, captcha=GEETEST_CAPTCHA,
                )
        self.assertEqual(ctx.exception.code, -400)
        _assert_no_secrets(self, json.dumps(ctx.exception.to_dict(), ensure_ascii=False),
                           [USERNAME, PASSWORD])
        self.assertEqual(records["calls"], ["key"])
        self.assertIsNotNone(config.load_pending_login())

        # key 缺字段
        for bad_key in (
            {"code": 0, "data": {"hash": HASH}},
            {"code": 0, "data": {"key": PUBLIC_KEY_PEM}},
            {"code": 0, "data": {}},
        ):
            with self.subTest(bad_key=bad_key):
                self._pending()
                records = {}
                handler = self._handler(records, key_payload=bad_key)
                with mock.patch("bili_muse.auth._new_session_cookies", return_value=dict(DEFAULT_SESSION)), \
                        mock.patch("bili_muse.auth._fresh_http", side_effect=_fresh_factory(handler)):
                    with self.assertRaises(ApiError) as ctx:
                        auth.login_password(
                            "intl", username=USERNAME, password=PASSWORD, captcha=GEETEST_CAPTCHA,
                        )
                self.assertIn("公钥返回不完整", ctx.exception.message)
                self.assertEqual(records["calls"], ["key"])

        # key 返回非法 PEM：密码加密失败
        self._pending()
        records = {}
        handler = self._handler(records, key_payload={"code": 0, "data": {"hash": HASH, "key": "not-pem"}})
        with mock.patch("bili_muse.auth._new_session_cookies", return_value=dict(DEFAULT_SESSION)), \
                mock.patch("bili_muse.auth._fresh_http", side_effect=_fresh_factory(handler)):
            with self.assertRaises(ApiError) as ctx:
                auth.login_password(
                    "intl", username=USERNAME, password=PASSWORD, captcha=GEETEST_CAPTCHA,
                )
        self.assertIn("密码加密失败", ctx.exception.message)
        _assert_no_secrets(self, json.dumps(ctx.exception.to_dict(), ensure_ascii=False),
                           [USERNAME, PASSWORD])

        # key HTTP 412 -> 风控
        self._pending()
        records = {}
        handler = self._handler(records, key_payload=_FakeResp({"code": -412}, 412))
        with mock.patch("bili_muse.auth._new_session_cookies", return_value=dict(DEFAULT_SESSION)), \
                mock.patch("bili_muse.auth._fresh_http", side_effect=_fresh_factory(handler)):
            with self.assertRaises(RiskControlError) as ctx:
                auth.login_password(
                    "intl", username=USERNAME, password=PASSWORD, captcha=GEETEST_CAPTCHA,
                )
        self.assertEqual(ctx.exception.exit_code, 6)

        # login POST 网络异常 -> NetworkError
        self._pending()
        records = {}
        handler = self._handler(records, raise_on_login=httpx.ConnectError("boom"))
        with mock.patch("bili_muse.auth._new_session_cookies", return_value=dict(DEFAULT_SESSION)), \
                mock.patch("bili_muse.auth._fresh_http", side_effect=_fresh_factory(handler)):
            with self.assertRaises(NetworkError) as ctx:
                auth.login_password(
                    "intl", username=USERNAME, password=PASSWORD, captcha=GEETEST_CAPTCHA,
                )
        self.assertEqual(ctx.exception.exit_code, 5)
        _assert_no_secrets(self, json.dumps(ctx.exception.to_dict(), ensure_ascii=False),
                           [USERNAME, PASSWORD])

    def test_password_login_missing_cookies_and_validation(self):
        # 成功响应但 Cookie 不完整：不保存任何账号
        self._pending()
        records = {}
        handler = self._handler(
            records,
            login_payload={"code": 0, "data": {"status": 0, "url": "https://example.invalid/ok"}},
            add_cookies={},
        )
        with mock.patch("bili_muse.auth._new_session_cookies", return_value=dict(DEFAULT_SESSION)), \
                mock.patch("bili_muse.auth._fresh_http", side_effect=_fresh_factory(handler)):
            with self.assertRaises(ApiError) as ctx:
                auth.login_password(
                    "intl", username=USERNAME, password=PASSWORD, captcha=GEETEST_CAPTCHA,
                )
        self.assertIn("完整的登录 Cookie", ctx.exception.message)
        self.assertIn("SESSDATA", ctx.exception.message)
        self.assertFalse(config.accounts_path().exists())
        self.assertIsNone(config.load_pending_login())

        # 参数校验（不访问网络）
        with mock.patch("bili_muse.auth._fresh_http") as m_http:
            with self.assertRaises(InputError):
                auth.login_password("intl", username="  ", password=PASSWORD, captcha=GEETEST_CAPTCHA)
            with self.assertRaises(InputError):
                auth.login_password("intl", username=USERNAME, password="", captcha=GEETEST_CAPTCHA)
            with self.assertRaises(InputError):
                auth.login_password("tv", username=USERNAME, password=PASSWORD, captcha=GEETEST_CAPTCHA)
            with self.assertRaises(CaptchaRequiredError) as ctx:
                auth.login_password("intl", username=USERNAME, password=PASSWORD, captcha=None)
            self.assertEqual(ctx.exception.exit_code, 7)
            m_http.assert_not_called()

        # 拿另一个站点预请求的 token：直接拒绝且不消费 pending
        self._pending(site="intl")
        records = {}
        handler = self._handler(records)
        with mock.patch("bili_muse.auth._new_session_cookies", return_value=dict(DEFAULT_SESSION)), \
                mock.patch("bili_muse.auth._fresh_http", side_effect=_fresh_factory(handler)):
            with self.assertRaises(InputError) as ctx:
                auth.login_password(
                    "cn", username=USERNAME, password=PASSWORD, captcha=GEETEST_CAPTCHA,
                )
        self.assertIn("预请求", ctx.exception.message)
        self.assertIn("--site cn", ctx.exception.hint or "")
        self.assertNotIn("calls", records)
        pending = config.load_pending_login()
        self.assertEqual(pending["site"], "intl")
        self.assertTrue(config.captcha_html_path().exists())

    def test_password_login_cn_site_and_first_account_becomes_active(self):
        self._pending(site="cn")
        records = {}
        handler = self._handler(records)
        result, seen, _, _ = self._success_call(
            handler, site="cn", info={"mid": 20003, "uname": "国内新号"},
        )
        self.assertEqual(result["site"], "cn")
        self.assertTrue(result["logged_in"])
        self.assertEqual(seen["site"], "cn")
        self.assertEqual(Path(result["credential_file"]).name, "credentials.json")
        self.assertEqual(records["login_form"]["source"], "main_web")
        store = config.load_accounts_store()
        self.assertEqual(store["active"], "20003")
        acct = store["accounts"]["20003"]
        self.assertEqual(acct["site"], "cn")
        self.assertNotIn("user_site", acct["cookies"])
        self.assertEqual(acct["cookies"]["SESSDATA"], SESS_VALUE)
        self.assertEqual(acct["cookies"]["bili_jct"], NEW_CSRF)
        self.assertEqual(_FakeBiliClient.instances[0].site, "cn")
        self.assertNotIn("user_site", _FakeBiliClient.instances[0].cookies)
        self.assertEqual(_FakeBiliClient.instances[0].cookies["buvid3"], "jar-b3")
        self.assertEqual(records["calls"], ["key", "login"])


# ---------- 国内版手机短信验证码登录 ----------

class TestSmsLogin(Base):
    def _pending_captcha(self, token="tok-gee", site="cn"):
        config.save_pending_captcha(
            site=site, captcha_type="geetest", token=token, gt="g", challenge="c",
            session=dict(DEFAULT_SESSION),
        )
        config.captcha_html_path().parent.mkdir(parents=True, exist_ok=True)
        config.captcha_html_path().write_text("helper", encoding="utf-8")

    def _pending_sms(self, *, captcha_key="ck-1", cid="86", tags=None, note="", activate=False,
                     site="cn", write_helper=True):
        config.save_pending_sms(
            site=site, captcha_key=captcha_key, cid=cid, session=dict(DEFAULT_SESSION),
            tags=tags if tags is not None else ["user"], note=note, activate=activate,
        )
        if write_helper:
            config.captcha_html_path().parent.mkdir(parents=True, exist_ok=True)
            config.captcha_html_path().write_text("helper", encoding="utf-8")

    def _handler(self, records, *, send_payload=None, verify_payload=None, add_cookies=None,
                 raise_on_post=None):
        send_payload = send_payload if send_payload is not None else {
            "code": 0, "message": "0", "data": {"captcha_key": "ck-1"},
        }
        verify_payload = verify_payload if verify_payload is not None else _login_success_payload()
        add_cookies = add_cookies if add_cookies is not None else {"buvid3": "jar-sms-b3"}

        def handler(method, url, params, data, client):
            if method == "POST" and url == auth.SMS_SEND_URL:
                records.setdefault("calls", []).append("send")
                records["send_form"] = data
                if raise_on_post is not None:
                    raise raise_on_post
                for k, v in add_cookies.items():
                    client.cookies.add(k, v)
                return send_payload
            if method == "POST" and url == auth.SMS_LOGIN_URL:
                records.setdefault("calls", []).append("verify")
                records["verify_form"] = data
                if raise_on_post is not None:
                    raise raise_on_post
                for k, v in add_cookies.items():
                    client.cookies.add(k, v)
                return verify_payload
            raise AssertionError(f"unexpected request: {method} {url}")

        return handler

    def test_sms_send_dry_run_masks_phone_and_needs_no_network(self):
        with mock.patch("bili_muse.auth._fresh_http") as m_http:
            out = auth.sms_send(
                TEL, tags=["user"], note="手机号 138****8000", activate=True,
            )
        self.assertTrue(out["ok"])
        self.assertEqual(out["action"], "login_sms_send")
        self.assertEqual(out["site"], "cn")
        self.assertTrue(out["dry_run"])
        self.assertFalse(out["executed"])
        self.assertEqual(out["preview"]["phone_masked"], "138****8000")
        self.assertEqual(out["preview"]["cid"], "86")
        self.assertTrue(out["preview"]["captcha_required"])
        self.assertIn("138****8000", out["preview"]["summary"])
        self.assertIn("真实短信", out["preview"]["summary"])
        self.assertEqual(out["pending_account"], {
            "tags": ["user"], "note": "手机号 138****8000", "activate": True,
        })
        self.assertIn("login captcha", out["next"])
        self.assertIn("--yes", out["next"])
        _assert_no_secrets(self, out, [TEL])
        m_http.assert_not_called()
        self.assertFalse(config.pending_login_path().exists())

        with mock.patch("bili_muse.auth._fresh_http") as m_http:
            plain = auth.sms_send(TEL)
            foreign = auth.sms_send("91234567", cid="852")
        self.assertNotIn("pending_account", plain)
        self.assertEqual(foreign["preview"]["phone_masked"], "912*4567")
        self.assertEqual(foreign["preview"]["cid"], "852")
        _assert_no_secrets(self, plain, [TEL])
        _assert_no_secrets(self, foreign, ["91234567"])
        m_http.assert_not_called()

    def test_sms_send_yes_success_saves_pending_without_phone(self):
        self._pending_captcha()
        records = {}
        seen = {}

        def on_create(site_arg, cookies_arg):
            seen["site"] = site_arg
            seen["session"] = cookies_arg

        with mock.patch("bili_muse.auth._new_session_cookies",
                        return_value=dict(DEFAULT_SESSION)) as m_new, \
                mock.patch("bili_muse.auth._fresh_http",
                           side_effect=_fresh_factory(self._handler(records), on_create=on_create)):
            out = auth.sms_send(
                TEL, cid="86", captcha=GEETEST_CAPTCHA, yes=True,
                tags=["user"], note="短信号", activate=True,
            )

        self.assertTrue(out["ok"])
        self.assertEqual(out["action"], "login_sms_send")
        self.assertEqual(out["site"], "cn")
        self.assertTrue(out["sent"])
        self.assertFalse(out["dry_run"])
        self.assertTrue(out["executed"])
        self.assertEqual(out["phone_masked"], "138****8000")
        self.assertEqual(out["cid"], "86")
        self.assertEqual(out["expires_in_seconds"], 300)
        self.assertEqual(out["resend_after_seconds"], 60)
        self.assertIn("sms-verify", out["next"])
        self.assertIn("BILI_MUSE_SMS_CODE", out["next"])
        self.assertEqual(out["pending_account"], {
            "tags": ["user"], "note": "短信号", "activate": True,
        })
        _assert_no_secrets(self, out, [TEL])
        self.assertEqual(seen["site"], "cn")
        self.assertEqual(seen["session"], DEFAULT_SESSION)
        m_new.assert_not_called()
        self.assertEqual(records["calls"], ["send"])

        form = records["send_form"]
        self.assertEqual(set(form.keys()), {
            "source", "tel", "cid", "token", "validate", "seccode", "challenge",
        })
        self.assertNotIn("go_url", form)
        self.assertEqual(form["source"], "main_web")
        self.assertEqual(form["tel"], TEL)
        self.assertEqual(form["cid"], "86")
        self.assertEqual(form["token"], "tok-gee")
        self.assertEqual(form["validate"], "validate-val")
        self.assertEqual(form["seccode"], "seccode-val|jordan")
        self.assertEqual(form["challenge"], "challenge-val")

        pending = config.load_pending_login()
        self.assertEqual(pending["kind"], "sms")
        self.assertEqual(pending["site"], "cn")
        self.assertEqual(pending["captcha_key"], "ck-1")
        self.assertEqual(pending["cid"], "86")
        self.assertEqual(pending["tags"], ["user"])
        self.assertEqual(pending["note"], "短信号")
        self.assertIs(pending["activate"], True)
        self.assertEqual(pending["session"].get("buvid3"), "jar-sms-b3")
        self.assertEqual(pending["session"].get("buvid4"), "pre-b4")
        self.assertNotIn("user_site", pending["session"])
        self.assertNotIn(TEL, json.dumps(pending, ensure_ascii=False))
        self.assertNotIn(TEL, config.pending_login_path().read_text(encoding="utf-8"))
        self.assertFalse(config.captcha_html_path().exists())
        self.assertNotIn(TEL, self.home_text())

    def test_sms_send_captcha_required_and_errors_clear_pending(self):
        # -105 -> captcha_required，消息脱敏
        self._pending_captcha()
        records = {}
        encoded_tel = urllib.parse.quote(TEL, safe="")
        handler = self._handler(records, send_payload={
            "code": -105, "message": f"验证码错误 {TEL} / {encoded_tel}",
        })
        with mock.patch("bili_muse.auth._new_session_cookies", return_value=dict(DEFAULT_SESSION)), \
                mock.patch("bili_muse.auth._fresh_http", side_effect=_fresh_factory(handler)):
            with self.assertRaises(CaptchaRequiredError) as ctx:
                auth.sms_send(TEL, captcha=GEETEST_CAPTCHA, yes=True)
        err = ctx.exception
        self.assertEqual((err.kind, err.exit_code, err.code), ("captcha_required", 7, -105))
        env = err.to_dict()
        self.assertIn("login captcha", env["error"]["hint"])
        _assert_no_secrets(self, json.dumps(env, ensure_ascii=False), [TEL])
        self.assertIsNone(config.load_pending_login())
        self.assertFalse(config.captcha_html_path().exists())
        self.assertFalse(config.accounts_path().exists())
        self.assertEqual(records["calls"], ["send"])

        # 其他业务错误 -> ApiError，pending 清除，手机号脱敏
        self._pending_captcha()
        records = {}
        handler = self._handler(records, send_payload={
            "code": -1203, "message": f"发送过于频繁 {TEL}",
        })
        with mock.patch("bili_muse.auth._new_session_cookies", return_value=dict(DEFAULT_SESSION)), \
                mock.patch("bili_muse.auth._fresh_http", side_effect=_fresh_factory(handler)):
            with self.assertRaises(ApiError) as ctx:
                auth.sms_send(TEL, captcha=GEETEST_CAPTCHA, yes=True)
        self.assertEqual((ctx.exception.code, ctx.exception.exit_code), (-1203, 4))
        _assert_no_secrets(self, json.dumps(ctx.exception.to_dict(), ensure_ascii=False), [TEL])
        self.assertIsNone(config.load_pending_login())
        self.assertNotIn(TEL, self.home_text())

        # code=0 但缺 captcha_key
        self._pending_captcha()
        records = {}
        handler = self._handler(records, send_payload={"code": 0, "data": {}})
        with mock.patch("bili_muse.auth._new_session_cookies", return_value=dict(DEFAULT_SESSION)), \
                mock.patch("bili_muse.auth._fresh_http", side_effect=_fresh_factory(handler)):
            with self.assertRaises(ApiError) as ctx:
                auth.sms_send(TEL, captcha=GEETEST_CAPTCHA, yes=True)
        self.assertIn("captcha_key", ctx.exception.message)
        self.assertIsNone(config.load_pending_login())

        # 网络异常 -> NetworkError，不产生 sms pending
        self._pending_captcha()
        records = {}
        handler = self._handler(records, raise_on_post=httpx.ConnectError("boom"))
        with mock.patch("bili_muse.auth._new_session_cookies", return_value=dict(DEFAULT_SESSION)), \
                mock.patch("bili_muse.auth._fresh_http", side_effect=_fresh_factory(handler)):
            with self.assertRaises(NetworkError) as ctx:
                auth.sms_send(TEL, captcha=GEETEST_CAPTCHA, yes=True)
        self.assertEqual(ctx.exception.exit_code, 5)
        pending = config.load_pending_login()
        self.assertTrue(pending is None or pending.get("kind") != "sms")

    def test_sms_send_validation_extras_and_cross_site(self):
        with mock.patch("bili_muse.auth._fresh_http") as m_http:
            with self.assertRaises(InputError) as ctx:
                auth.sms_send(TEL, site="intl", yes=False)
            self.assertIn("仅支持国内版", ctx.exception.message)
            with self.assertRaises(InputError):
                auth.sms_send("12800138000", yes=False)
            with self.assertRaises(InputError):
                auth.sms_send(TEL, cid="abc", yes=False)
            with self.assertRaises(InputError) as ctx:
                auth.sms_send(TEL, tags=[f"tel:{TEL}"], yes=False)
            self.assertIn("脱敏", ctx.exception.hint or "")
            with self.assertRaises(InputError) as ctx:
                auth.sms_send(TEL, note=f"我的手机 {TEL}", yes=False)
            self.assertIn("备注", ctx.exception.message)
            with self.assertRaises(CaptchaRequiredError) as ctx:
                auth.sms_send(TEL, yes=True)
            self.assertEqual(ctx.exception.exit_code, 7)
            m_http.assert_not_called()
        self.assertNotIn(TEL, self.home_text())

        # 跨站点 token 直接拒绝，不消费 pending
        self._pending_captcha(site="intl")
        records = {}
        with mock.patch("bili_muse.auth._new_session_cookies", return_value=dict(DEFAULT_SESSION)), \
                mock.patch("bili_muse.auth._fresh_http",
                           side_effect=_fresh_factory(self._handler(records))):
            with self.assertRaises(InputError) as ctx:
                auth.sms_send(TEL, captcha=GEETEST_CAPTCHA, yes=True)
        self.assertIn("预请求", ctx.exception.message)
        self.assertIn("--site cn", ctx.exception.hint or "")
        self.assertNotIn("calls", records)
        pending = config.load_pending_login()
        self.assertEqual((pending["kind"], pending["site"]), ("captcha", "intl"))

    def test_sms_verify_success_saves_account_and_clears_pending(self):
        _save_existing("10001", "已有号", site="cn", tags=["muse"], note="自用")
        self._pending_sms(captcha_key="ck-1", cid="86", tags=["user"], note="短信号", activate=False)
        records = {}
        seen = {}

        def on_create(site_arg, cookies_arg):
            seen["site"] = site_arg
            seen["session"] = cookies_arg

        handler = self._handler(
            records, verify_payload=_login_success_payload(mid="20002"),
            add_cookies={"buvid3": "jar-v-b3", "sid": "sid-sms"},
        )
        with mock.patch("bili_muse.auth._fresh_http",
                        side_effect=_fresh_factory(handler, on_create=on_create)):
            with _fake_login_finish(info={"mid": 20002, "uname": "短信新号"}) as finish:
                result = auth.sms_verify(TEL, SMS_CODE)

        self.assertTrue(result["ok"])
        self.assertEqual(result["action"], "login_sms_verify")
        self.assertTrue(result["logged_in"])
        self.assertEqual(result["site"], "cn")
        self.assertEqual(result["user"]["uname"], "短信新号")
        self.assertEqual(Path(result["credential_file"]).name, "accounts.json")
        self.assertEqual(result["account"]["id"], "20002")
        self.assertEqual(result["account"]["site"], "cn")
        self.assertEqual(result["account"]["tags"], ["user"])
        self.assertEqual(result["account"]["note"], "短信号")
        _assert_no_secrets(self, result, [TEL, SMS_CODE, SESS_VALUE, NEW_CSRF])

        self.assertEqual(seen["site"], "cn")
        self.assertEqual(seen["session"], DEFAULT_SESSION)
        self.assertEqual(records["calls"], ["verify"])
        form = records["verify_form"]
        self.assertEqual(set(form.keys()), {
            "source", "captcha_key", "cid", "tel", "code", "go_url",
        })
        self.assertEqual(form["source"], "main_web")
        self.assertEqual(form["captcha_key"], "ck-1")
        self.assertEqual(form["cid"], "86")
        self.assertEqual(form["tel"], TEL)
        self.assertEqual(form["code"], SMS_CODE)
        self.assertEqual(form["go_url"], "")

        self.assertEqual(len(_FakeBiliClient.instances), 1)
        client = _FakeBiliClient.instances[0]
        self.assertEqual(client.site, "cn")
        self.assertNotIn("user_site", client.cookies)
        self.assertEqual(client.cookies["SESSDATA"], SESS_VALUE)
        self.assertEqual(client.cookies["bili_jct"], NEW_CSRF)
        self.assertEqual(client.cookies["DedeUserID"], "20002")
        self.assertEqual(client.cookies["buvid3"], "jar-v-b3")
        self.assertTrue(client.closed)
        finish["fetch"].assert_called_once()
        finish["enrich"].assert_called_once()

        self.assertIsNone(config.load_pending_login())
        self.assertFalse(config.captcha_html_path().exists())
        store = config.load_accounts_store()
        self.assertEqual(store["active"], "10001")  # 新账号默认不抢 active
        acct = store["accounts"]["20002"]
        self.assertEqual(acct["site"], "cn")
        self.assertEqual(acct["tags"], ["user"])
        self.assertEqual(acct["note"], "短信号")
        self.assertNotIn("user_site", acct["cookies"])
        self.assertEqual(acct["cookies"]["SESSDATA"], SESS_VALUE)
        self.assertEqual(acct["cookies"]["bili_jct"], NEW_CSRF)
        self.assertEqual(acct["cookies"]["DedeUserID"], "20002")
        self.assertEqual(acct["cookies"]["buvid3"], "jar-v-b3")
        self.assertEqual(acct["cookies"]["buvid4"], "pre-b4")
        self.assertEqual(store["accounts"]["10001"]["cookies"]["SESSDATA"], "sess-old-10001")
        self.assertEqual(config.load_creds()["id"], "10001")
        self.assertNotIn(TEL, self.home_text())
        self.assertNotIn(SMS_CODE, self.home_text())

    def test_sms_verify_retryable_errors_keep_pending_and_terminal_errors_clear(self):
        # 验证码错误：保留 pending 允许核对后重试，手机号/验证码脱敏
        self._pending_sms(captcha_key="ck-retry")
        records = {}
        handler = self._handler(records, verify_payload={
            "code": -629,
            "message": f"验证码错误 tel={TEL} code={SMS_CODE}",
        })
        with mock.patch("bili_muse.auth._fresh_http", side_effect=_fresh_factory(handler)):
            with self.assertRaises(ApiError) as ctx:
                auth.sms_verify(TEL, SMS_CODE)
        self.assertEqual((ctx.exception.code, ctx.exception.exit_code), (-629, 4))
        _assert_no_secrets(self, json.dumps(ctx.exception.to_dict(), ensure_ascii=False),
                           [TEL, SMS_CODE])
        pending = config.load_pending_login()
        self.assertEqual((pending["kind"], pending["captcha_key"]), ("sms", "ck-retry"))
        self.assertTrue(config.captcha_html_path().exists())
        self.assertFalse(config.accounts_path().exists())

        # -105：验证码失效，清 pending 并抛 captcha_required
        self._pending_sms(captcha_key="ck-105")
        records = {}
        handler = self._handler(records, verify_payload={
            "code": -105, "message": f"验证码错误 {TEL} {SMS_CODE}",
        })
        with mock.patch("bili_muse.auth._fresh_http", side_effect=_fresh_factory(handler)):
            with self.assertRaises(CaptchaRequiredError) as ctx:
                auth.sms_verify(TEL, SMS_CODE)
        self.assertEqual((ctx.exception.kind, ctx.exception.exit_code, ctx.exception.code),
                         ("captcha_required", 7, -105))
        _assert_no_secrets(self, json.dumps(ctx.exception.to_dict(), ensure_ascii=False),
                           [TEL, SMS_CODE])
        self.assertIsNone(config.load_pending_login())
        self.assertFalse(config.captcha_html_path().exists())
        self.assertFalse(config.accounts_path().exists())

        # code=0 但 data 为空：清 pending，不保存
        for payload in ({"code": 0}, {"code": 0, "data": {}}):
            with self.subTest(payload=payload):
                self._pending_sms(captcha_key="ck-empty")
                records = {}
                handler = self._handler(records, verify_payload=payload, add_cookies={})
                with mock.patch("bili_muse.auth._fresh_http", side_effect=_fresh_factory(handler)):
                    with self.assertRaises(ApiError) as ctx:
                        auth.sms_verify(TEL, SMS_CODE)
                self.assertIn("data 为空", ctx.exception.message)
                self.assertIsNone(config.load_pending_login())
                self.assertFalse(config.captcha_html_path().exists())
                self.assertFalse(config.accounts_path().exists())

        # 二次验证：清 pending，不落 Cookie
        self._pending_sms(captcha_key="ck-verify")
        records = {}
        handler = self._handler(
            records,
            verify_payload={
                "code": 0, "data": {"status": 2, "url": "https://example.invalid/sms-verify?x=1"},
            },
            add_cookies={"SESSDATA": "should-not-save"},
        )
        with mock.patch("bili_muse.auth._fresh_http", side_effect=_fresh_factory(handler)):
            res = auth.sms_verify(TEL, SMS_CODE)
        self.assertTrue(res["ok"])
        self.assertFalse(res["logged_in"])
        self.assertEqual(res["state"], "verification_required")
        self.assertEqual(res["verification_url"], "https://example.invalid/sms-verify?x=1")
        self.assertEqual(res["status"], 2)
        _assert_no_secrets(self, res, [TEL, SMS_CODE, "should-not-save", "x=1"])
        self.assertIsNone(config.load_pending_login())
        self.assertFalse(config.captcha_html_path().exists())
        self.assertFalse(config.accounts_path().exists())
        self.assertFalse(config.creds_path().exists())
        self.assertNotIn("should-not-save", self.home_text())

        # 网络异常：pending 保留，可重试
        self._pending_sms(captcha_key="ck-net")
        records = {}
        handler = self._handler(records, raise_on_post=httpx.ConnectError("boom"))
        with mock.patch("bili_muse.auth._fresh_http", side_effect=_fresh_factory(handler)):
            with self.assertRaises(NetworkError) as ctx:
                auth.sms_verify(TEL, SMS_CODE)
        self.assertEqual(ctx.exception.exit_code, 5)
        pending = config.load_pending_login()
        self.assertEqual(pending["captcha_key"], "ck-net")
        self.assertFalse(config.accounts_path().exists())

    def test_sms_verify_validation_pending_errors_and_foreign_cid(self):
        with mock.patch("bili_muse.auth._fresh_http") as m_http:
            with self.assertRaises(InputError) as ctx:
                auth.sms_verify(TEL, SMS_CODE)
            self.assertIn("没有待完成的短信登录", ctx.exception.message)
            self.assertIn("login sms-send", ctx.exception.hint or "")

            self._pending_captcha()
            with self.assertRaises(InputError) as ctx:
                auth.sms_verify(TEL, SMS_CODE)
            self.assertIn("没有待完成的短信登录", ctx.exception.message)
            self.assertEqual(config.load_pending_login()["kind"], "captcha")

            self._pending_sms(site="intl")
            with self.assertRaises(InputError) as ctx:
                auth.sms_verify(TEL, SMS_CODE)
            self.assertIn("不是国内版", ctx.exception.message)

            self._pending_sms(captcha_key="ck-val", cid="86")
            for bad_code in ("12345", "1234567", "abcdef", "", " 12345 "):
                with self.assertRaises(InputError) as ctx:
                    auth.sms_verify(TEL, bad_code)
                self.assertIn("6 位数字", ctx.exception.message)
            for bad_tel in ("", "12345", "12800138000", "+8613800138000"):
                with self.assertRaises(InputError):
                    auth.sms_verify(bad_tel, SMS_CODE)
            self.assertEqual(config.load_pending_login()["captcha_key"], "ck-val")
            m_http.assert_not_called()

        # 非大陆区号：pending 里 cid=852，手机号按非 86 规则校验并原样提交
        self._pending_sms(captcha_key="ck-852", cid="852", tags=[], note="", activate=True)
        records = {}
        handler = self._handler(
            records, verify_payload=_login_success_payload(mid="20004"),
            add_cookies={"buvid3": "jar-852"},
        )
        with mock.patch("bili_muse.auth._fresh_http", side_effect=_fresh_factory(handler)):
            with _fake_login_finish(info={"mid": 20004, "uname": "境外号"}) as finish:
                res = auth.sms_verify("91234567", "123456")
        self.assertTrue(res["logged_in"])
        self.assertEqual(res["site"], "cn")
        self.assertEqual(records["verify_form"]["cid"], "852")
        self.assertEqual(records["verify_form"]["tel"], "91234567")
        self.assertEqual(records["verify_form"]["code"], "123456")
        self.assertEqual(config.load_accounts_store()["active"], "20004")
        _assert_no_secrets(self, res, ["91234567", "123456"])
        finish["fetch"].assert_called_once()
        self.assertIsNone(config.load_pending_login())


# ---------- CLI ----------

class TestCliLoginMethods(Base):
    def test_cli_login_captcha_default_and_site(self):
        fake = {"ok": True, "action": "login_captcha", "site": "cn"}
        with mock.patch("bili_muse.auth.login_captcha", return_value=fake) as m:
            code, out, _ = _run_cli(["login", "captcha"])
        self.assertEqual(code, 0)
        m.assert_called_once_with("cn")
        self.assertEqual(out["action"], "login_captcha")

        with mock.patch("bili_muse.auth.login_captcha", return_value=fake) as m:
            code, _, _ = _run_cli(["login", "captcha", "--site", "intl"])
        self.assertEqual(code, 0)
        m.assert_called_once_with("intl")

        code, out, _ = _run_cli(["login", "captcha", "--site", "tv"])
        self.assertEqual(code, 2)
        self.assertEqual(out["error"]["type"], "input")

    def test_cli_login_password_sources_and_forwarding(self):
        os.environ["BILI_MUSE_USERNAME"] = USERNAME
        os.environ["BILI_MUSE_PASSWORD"] = PASSWORD
        fake = {"ok": True, "action": "login_password", "logged_in": True}
        with mock.patch("bili_muse.auth.login_password", return_value=fake) as m:
            code, out, text = _run_cli([
                "login", "password", "--site", "intl",
                "--tag", "muse,自用", "--note", "邮箱号", "--use",
                "--captcha-token", "tok-gee",
                "--captcha-validate", "validate-val",
                "--captcha-seccode", "seccode-val|jordan",
                "--captcha-challenge", "challenge-val",
            ])
        self.assertEqual(code, 0)
        self.assertTrue(out["ok"])
        cli_captcha = {k: v for k, v in GEETEST_CAPTCHA.items() if k != "captcha_type"}
        m.assert_called_once_with(
            "intl", username=USERNAME, password=PASSWORD, captcha=cli_captcha,
            tags=["muse", "自用"], note="邮箱号", activate=True,
        )
        _assert_no_secrets(self, text, [USERNAME, PASSWORD])

        # 默认 site=intl；没有 extras 时不传 tags/note/activate
        with mock.patch("bili_muse.auth.login_password", return_value=fake) as m:
            code, _, text = _run_cli(["login", "password"])
        self.assertEqual(code, 0)
        m.assert_called_once_with("intl", username=USERNAME, password=PASSWORD, captcha={})
        _assert_no_secrets(self, text, [USERNAME, PASSWORD])

        # --password-stdin 优先于环境变量；--username 优先于环境变量
        os.environ["BILI_MUSE_USERNAME"] = "other@example.com"
        os.environ["BILI_MUSE_PASSWORD"] = "env-pass-123"
        with mock.patch("bili_muse.cli._read_stdin_text", return_value=PASSWORD + "\n"), \
                mock.patch("bili_muse.auth.login_password", return_value=fake) as m:
            code, _, text = _run_cli([
                "login", "password", "--username", USERNAME, "--password-stdin",
            ])
        self.assertEqual(code, 0)
        m.assert_called_once_with("intl", username=USERNAME, password=PASSWORD, captcha={})
        _assert_no_secrets(self, text, [USERNAME, PASSWORD, "env-pass-123"])

        # 交互终端：不回显读取密码（getpass）
        os.environ.pop("BILI_MUSE_PASSWORD", None)
        os.environ["BILI_MUSE_USERNAME"] = USERNAME

        class _TtyIn:
            def isatty(self):
                return True

        with mock.patch("sys.stdin", _TtyIn()), \
                mock.patch("getpass.getpass", return_value=PASSWORD) as m_get, \
                mock.patch("bili_muse.auth.login_password", return_value=fake) as m:
            code, _, text = _run_cli(["login", "password"])
        self.assertEqual(code, 0)
        self.assertEqual(m_get.call_args[0][0], "B 站登录密码（输入不回显）: ")
        m.assert_called_once_with("intl", username=USERNAME, password=PASSWORD, captcha={})
        _assert_no_secrets(self, text, [USERNAME, PASSWORD])

    def test_cli_login_password_missing_and_secret_flags(self):
        # 缺用户名
        code, out, _ = _run_cli(["login", "password"])
        self.assertEqual(code, 2)
        self.assertEqual(out["error"]["type"], "input")
        self.assertIn("BILI_MUSE_USERNAME", out["error"]["hint"])

        # 缺密码（非交互、无环境变量）
        os.environ["BILI_MUSE_USERNAME"] = USERNAME
        with mock.patch("sys.stdin", io.StringIO("")):
            code, out, text = _run_cli(["login", "password"])
        self.assertEqual(code, 2)
        self.assertIn("缺少登录密码", out["error"]["message"])
        self.assertIn("BILI_MUSE_PASSWORD", out["error"]["hint"])
        _assert_no_secrets(self, text, [USERNAME, PASSWORD])

        # 禁止把密码写在命令行参数里，且错误里不回显密码
        for flag_args in (
            ["--password", PASSWORD],
            [f"--password={PASSWORD}"],
        ):
            with self.subTest(flag_args=flag_args):
                code, out, text = _run_cli([
                    "login", "password", "--username", USERNAME, *flag_args,
                ])
                self.assertEqual(code, 2)
                self.assertEqual(out["error"]["type"], "input")
                self.assertIn("不要在命令行参数里直接传", out["error"]["message"])
                _assert_no_secrets(self, text, [USERNAME, PASSWORD])

    def test_cli_login_sms_send_and_verify_forwarding_and_sources(self):
        os.environ["BILI_MUSE_TEL"] = TEL
        fake = {"ok": True, "action": "login_sms_send"}
        with mock.patch("bili_muse.auth.sms_send", return_value=fake) as m:
            code, out, text = _run_cli([
                "login", "sms-send", "--tag", "user", "--note", "短信号", "--use",
            ])
        self.assertEqual(code, 0)
        self.assertTrue(out["ok"])
        m.assert_called_once_with(
            TEL, cid="86", captcha={}, yes=False,
            tags=["user"], note="短信号", activate=True,
        )
        _assert_no_secrets(self, text, [TEL])

        with mock.patch("bili_muse.auth.sms_send", return_value=fake) as m:
            code, _, text = _run_cli([
                "login", "sms-send", "--yes", "--cid", "86",
                "--captcha-token", "tok-gee",
                "--captcha-validate", "validate-val",
                "--captcha-seccode", "seccode-val|jordan",
                "--captcha-challenge", "challenge-val",
            ])
        self.assertEqual(code, 0)
        cli_captcha = {k: v for k, v in GEETEST_CAPTCHA.items() if k != "captcha_type"}
        m.assert_called_once_with(TEL, cid="86", captcha=cli_captcha, yes=True)
        _assert_no_secrets(self, text, [TEL])

        # --tel 优先于环境变量
        os.environ["BILI_MUSE_TEL"] = TEL2
        with mock.patch("bili_muse.auth.sms_send", return_value=fake) as m:
            code, _, _ = _run_cli(["login", "sms-send", "--tel", TEL])
        self.assertEqual(code, 0)
        m.assert_called_once_with(TEL, cid="86", captcha={}, yes=False)

        # 缺手机号
        os.environ.pop("BILI_MUSE_TEL", None)
        code, out, _ = _run_cli(["login", "sms-send"])
        self.assertEqual(code, 2)
        self.assertIn("BILI_MUSE_TEL", out["error"]["hint"])

        # sms-verify：环境变量验证码 + --tel
        os.environ["BILI_MUSE_SMS_CODE"] = SMS_CODE
        fake_verify = {"ok": True, "action": "login_sms_verify", "logged_in": True}
        with mock.patch("bili_muse.auth.sms_verify", return_value=fake_verify) as m:
            code, _, text = _run_cli(["login", "sms-verify", "--tel", TEL])
        self.assertEqual(code, 0)
        m.assert_called_once_with(TEL, SMS_CODE)
        _assert_no_secrets(self, text, [TEL, SMS_CODE])

        # --code-stdin 优先于环境变量；--tel 可用 BILI_MUSE_TEL
        os.environ["BILI_MUSE_TEL"] = TEL
        os.environ["BILI_MUSE_SMS_CODE"] = "111111"
        with mock.patch("bili_muse.cli._read_stdin_text", return_value=SMS_CODE + "\r\n"), \
                mock.patch("bili_muse.auth.sms_verify", return_value=fake_verify) as m:
            code, _, text = _run_cli(["login", "sms-verify", "--code-stdin"])
        self.assertEqual(code, 0)
        m.assert_called_once_with(TEL, SMS_CODE)
        _assert_no_secrets(self, text, [TEL, SMS_CODE, "111111"])

        # 缺验证码 / 缺手机号
        os.environ.pop("BILI_MUSE_SMS_CODE", None)
        with mock.patch("sys.stdin", io.StringIO("")):
            code, out, _ = _run_cli(["login", "sms-verify", "--tel", TEL])
        self.assertEqual(code, 2)
        self.assertIn("缺少短信验证码", out["error"]["message"])
        self.assertIn("BILI_MUSE_SMS_CODE", out["error"]["hint"])
        os.environ.pop("BILI_MUSE_TEL", None)
        os.environ["BILI_MUSE_SMS_CODE"] = SMS_CODE
        code, out, _ = _run_cli(["login", "sms-verify"])
        self.assertEqual(code, 2)
        self.assertIn("缺少手机号", out["error"]["message"])

        # 禁止把短信验证码写在命令行参数里
        for flag_args in (
            ["--code", SMS_CODE],
            [f"--sms-code={SMS_CODE}"],
        ):
            with self.subTest(flag_args=flag_args):
                code, out, text = _run_cli([
                    "login", "sms-verify", "--tel", TEL, *flag_args,
                ])
                self.assertEqual(code, 2)
                self.assertEqual(out["error"]["type"], "input")
                _assert_no_secrets(self, text, [TEL, SMS_CODE])

    def test_cli_errors_do_not_echo_phone_or_secrets(self):
        os.environ["BILI_MUSE_TEL"] = TEL
        code, out, text = _run_cli(["login", "sms-send", "--tag", f"tel:{TEL}"])
        self.assertEqual(code, 2)
        self.assertEqual(out["error"]["type"], "input")
        _assert_no_secrets(self, text, [TEL])

        os.environ["BILI_MUSE_USERNAME"] = USERNAME
        os.environ["BILI_MUSE_PASSWORD"] = PASSWORD
        code, out, text = _run_cli(["login", "password", "--captcha-token", "only-token"])
        self.assertEqual(code, 7)
        self.assertEqual(out["error"]["type"], "captcha_required")
        _assert_no_secrets(self, text, [USERNAME, PASSWORD])


# ---------- MCP ----------

class TestMcpLoginTools(Base):
    def test_mcp_login_tool_schemas(self):
        by_name = {t["name"]: t for t in mcp_server.TOOLS}
        for name in ("login_captcha", "login_password", "login_sms_send", "login_sms_verify"):
            self.assertIn(name, by_name)

        cap = by_name["login_captcha"]["inputSchema"]
        self.assertEqual(cap["properties"]["site"]["enum"], ["cn", "intl"])
        self.assertEqual(cap["properties"]["site"]["default"], "cn")
        self.assertNotIn("required", cap)

        pwd = by_name["login_password"]["inputSchema"]
        self.assertEqual(pwd["required"], ["username", "password"])
        self.assertEqual(pwd["properties"]["site"]["enum"], ["cn", "intl"])
        self.assertEqual(pwd["properties"]["site"]["default"], "intl")
        for key in auth.CAPTCHA_KEYS:
            self.assertIn(key, pwd["properties"])
        for key in ("tags", "tag", "note", "use"):
            self.assertIn(key, pwd["properties"])
        self.assertNotIn("confirmed", pwd["properties"])

        sms_send = by_name["login_sms_send"]["inputSchema"]
        self.assertEqual(sms_send["required"], ["tel"])
        self.assertEqual(sms_send["properties"]["cid"]["default"], "86")
        self.assertIs(sms_send["properties"]["confirmed"]["default"], False)
        for key in auth.CAPTCHA_KEYS:
            self.assertIn(key, sms_send["properties"])
        for key in ("tags", "tag", "note", "use"):
            self.assertIn(key, sms_send["properties"])

        sms_verify = by_name["login_sms_verify"]["inputSchema"]
        self.assertEqual(sms_verify["required"], ["tel", "code"])
        self.assertEqual(set(sms_verify["properties"]), {"tel", "code"})

    def test_mcp_call_tool_login_dispatch(self):
        calls = [
            ("login_captcha", {}, "bili_muse.auth.login_captcha", ("cn",), {}),
            ("login_captcha", {"site": "intl"}, "bili_muse.auth.login_captcha", ("intl",), {}),
            (
                "login_password",
                {
                    "username": USERNAME, "password": PASSWORD,
                    "captcha_type": "geetest", "captcha_token": "tok-gee",
                    "captcha_validate": "validate-val", "captcha_seccode": "seccode-val|jordan",
                    "captcha_challenge": "challenge-val",
                },
                "bili_muse.auth.login_password",
                ("intl",),
                {
                    "username": USERNAME, "password": PASSWORD,
                    "captcha": {
                        "captcha_type": "geetest", "captcha_token": "tok-gee",
                        "captcha_validate": "validate-val", "captcha_seccode": "seccode-val|jordan",
                        "captcha_challenge": "challenge-val",
                    },
                },
            ),
            (
                "login_password",
                {
                    "site": "cn", "username": USERNAME, "password": PASSWORD,
                    "captcha_type": "geetest4", "captcha_token": "tok-gee4",
                    "captcha_lot_number": "lot-1", "captcha_output": "output-1",
                    "captcha_pass_token": "pass-1", "captcha_gen_time": "1700000000",
                    "tags": ["muse", "自用"], "note": "备注", "use": True,
                },
                "bili_muse.auth.login_password",
                ("cn",),
                {
                    "username": USERNAME, "password": PASSWORD,
                    "captcha": {
                        "captcha_type": "geetest4", "captcha_token": "tok-gee4",
                        "captcha_lot_number": "lot-1", "captcha_output": "output-1",
                        "captcha_pass_token": "pass-1", "captcha_gen_time": "1700000000",
                    },
                    "tags": ["muse", "自用"], "note": "备注", "activate": True,
                },
            ),
            (
                "login_password",
                {
                    "username": USERNAME, "password": PASSWORD,
                    "tag": "user, 学习", "note": "n",
                },
                "bili_muse.auth.login_password",
                ("intl",),
                {
                    "username": USERNAME, "password": PASSWORD, "captcha": {},
                    "tags": ["user", "学习"], "note": "n",
                },
            ),
            (
                "login_sms_send", {"tel": TEL}, "bili_muse.auth.sms_send", (TEL,),
                {"cid": "86", "captcha": {}, "yes": False},
            ),
            (
                "login_sms_send",
                {
                    "tel": TEL, "cid": "852", "confirmed": True,
                    "captcha_token": "tok-img", "captcha_image_code": "AB12C",
                    "tags": ["user"], "note": "短信号", "use": True,
                },
                "bili_muse.auth.sms_send",
                (TEL,),
                {
                    "cid": "852",
                    "captcha": {"captcha_token": "tok-img", "captcha_image_code": "AB12C"},
                    "yes": True, "tags": ["user"], "note": "短信号", "activate": True,
                },
            ),
            (
                "login_sms_verify", {"tel": TEL, "code": SMS_CODE},
                "bili_muse.auth.sms_verify", (TEL, SMS_CODE), {},
            ),
        ]
        for tool, args, target, pos, kw in calls:
            with self.subTest(tool=tool, args=args):
                with mock.patch(target, return_value={"ok": True}) as m:
                    self.assertEqual(mcp_server.call_tool(tool, args), {"ok": True})
                m.assert_called_once_with(*pos, **kw)

    def test_mcp_handle_message_login_dry_run_and_captcha_required(self):
        # 未确认：login_sms_send 只预演，不发短信，不回显完整手机号
        resp = mcp_server.handle_message({
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "login_sms_send", "arguments": {"tel": TEL}},
        })
        self.assertFalse(resp["result"]["isError"])
        text = resp["result"]["content"][0]["text"]
        payload = json.loads(text)
        self.assertTrue(payload["dry_run"])
        self.assertEqual(payload["preview"]["phone_masked"], "138****8000")
        _assert_no_secrets(self, text, [TEL])

        # confirmed=true 但缺 captcha_*：返回 captcha_required，不访问网络
        with mock.patch("bili_muse.auth._fresh_http") as m_http:
            resp = mcp_server.handle_message({
                "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                "params": {
                    "name": "login_sms_send",
                    "arguments": {"tel": TEL, "confirmed": True},
                },
            })
        self.assertTrue(resp["result"]["isError"])
        text = resp["result"]["content"][0]["text"]
        payload = json.loads(text)
        self.assertEqual(payload["error"]["type"], "captcha_required")
        self.assertIn("login captcha", payload["error"]["hint"])
        _assert_no_secrets(self, text, [TEL])
        m_http.assert_not_called()

        # login_password 缺 captcha_*：返回 captcha_required，密码/邮箱不泄露
        with mock.patch("bili_muse.auth._fresh_http") as m_http:
            resp = mcp_server.handle_message({
                "jsonrpc": "2.0", "id": 3, "method": "tools/call",
                "params": {
                    "name": "login_password",
                    "arguments": {"username": USERNAME, "password": PASSWORD},
                },
            })
        self.assertTrue(resp["result"]["isError"])
        text = resp["result"]["content"][0]["text"]
        payload = json.loads(text)
        self.assertEqual(payload["error"]["type"], "captcha_required")
        _assert_no_secrets(self, text, [USERNAME, PASSWORD])
        m_http.assert_not_called()

        # login_sms_verify 无 pending：input 错误，验证码/手机号不泄露
        with mock.patch("bili_muse.auth._fresh_http") as m_http:
            resp = mcp_server.handle_message({
                "jsonrpc": "2.0", "id": 4, "method": "tools/call",
                "params": {
                    "name": "login_sms_verify",
                    "arguments": {"tel": TEL, "code": SMS_CODE},
                },
            })
        self.assertTrue(resp["result"]["isError"])
        text = resp["result"]["content"][0]["text"]
        payload = json.loads(text)
        self.assertEqual(payload["error"]["type"], "input")
        _assert_no_secrets(self, text, [TEL, SMS_CODE])
        m_http.assert_not_called()

        # login_sms_send 预演（confirmed 缺省）不会产生 pending
        self.assertFalse(config.pending_login_path().exists())
        self.assertFalse(config.accounts_path().exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
