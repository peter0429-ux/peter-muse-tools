"""bili-muse 0.3.0 多账号 / 历史 / 收藏夹 / 稍后观看 / 统一推送测试（全部离线，网络一律 mock）。"""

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

from bili_muse import (  # noqa: E402
    auth,
    cli,
    config,
    mcp_server,
    ops_accounts,
    ops_fav,
    ops_history,
    ops_im,
    ops_push,
    ops_toview,
)
from bili_muse.errors import ApiError, AuthError, InputError, RiskControlError  # noqa: E402


BV1 = "BV1xx411c7mD"
BV2 = "BV1GJ411x7h7"
BV3 = "BV1Bf4y1Q7QP"

VIDEOS = {
    BV1: {
        "bvid": BV1, "aid": 170001, "title": "测试视频一", "author": "UP主A",
        "author_mid": 7, "cover": "http://i0.hdslb.com/c1.jpg", "desc": "", "duration": 120,
    },
    BV2: {
        "bvid": BV2, "aid": 170002, "title": "测试视频二", "author": "UP主B",
        "author_mid": 8, "cover": "http://i0.hdslb.com/c2.jpg", "desc": "", "duration": 60,
    },
    BV3: {
        "bvid": BV3, "aid": 170003, "title": "测试视频三", "author": "UP主C",
        "author_mid": 9, "cover": "http://i0.hdslb.com/c3.jpg", "desc": "", "duration": 90,
    },
}


def _cookies(mid="10001", tag="s"):
    return {
        "SESSDATA": f"sess-{tag}-{mid}",
        "bili_jct": f"csrf-{tag}-{mid}",
        "DedeUserID": str(mid),
        "DedeUserID__ckMd5": f"md5-{tag}-{mid}",
        "buvid3": "b3-test",
        "buvid4": "b4-test",
    }


def _save(mid, uname, *, site="cn", tags=None, note=None, activate=False, tag="s"):
    cookies = _cookies(mid, tag)
    if site == "intl":
        cookies["user_site"] = "OVERSEAS"
    return config.save_creds(
        cookies, {"mid": int(mid), "uname": uname, "level": 5, "vip": False},
        site=site, tags=tags, note=note, activate=activate,
    )


class FakeClient:
    """替代 BiliClient 的离线假客户端：记录调用并允许按 URL 定制返回。"""

    def __init__(self, cookies=None, site=None, timeout=20.0, *, data_handler=None, request_handler=None):
        self.cookies = dict(cookies or {})
        self.site = site or config.site_from_cookies(self.cookies)
        self.timeout = timeout
        self.calls = []
        self.closed = False
        self.data_handler = data_handler
        self.request_handler = request_handler

    def data(self, method, url, **kwargs):
        self.calls.append(("DATA", method, url, kwargs))
        if callable(self.data_handler):
            return self.data_handler(method, url, kwargs)
        return {}

    def request(self, method, url, **kwargs):
        self.calls.append(("REQUEST", method, url, kwargs))
        if callable(self.request_handler):
            return self.request_handler(method, url, kwargs)
        return {"code": 0, "data": {}}

    def close(self):
        self.closed = True


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="bili-muse-030-"))
        self._old_home = os.environ.get("BILI_MUSE_HOME")
        self._old_account = os.environ.get("BILI_MUSE_ACCOUNT")
        os.environ["BILI_MUSE_HOME"] = str(self.tmp / "home")
        os.environ.pop("BILI_MUSE_ACCOUNT", None)

    def tearDown(self):
        if self._old_home is None:
            os.environ.pop("BILI_MUSE_HOME", None)
        else:
            os.environ["BILI_MUSE_HOME"] = self._old_home
        if self._old_account is None:
            os.environ.pop("BILI_MUSE_ACCOUNT", None)
        else:
            os.environ["BILI_MUSE_ACCOUNT"] = self._old_account
        shutil.rmtree(self.tmp, ignore_errors=True)

    def setup_team(self):
        """Bob(10002,user,active) + Alice(10001,muse) + Carol(10003,user)。"""
        _save("10002", "Bob", tags=["user"], note="用户账号", activate=True, tag="bob")
        _save("10001", "Alice", tags=["muse"], note="自用账号", tag="alice")
        _save("10003", "Carol", tags=["user"], note="备用", tag="carol")


class TestMultiAccountConfig(Base):
    def test_save_multiple_does_not_steal_active_merges_tags_and_mirrors(self):
        p1 = _save("10001", "Alice", tags=["muse"], note="自用", tag="a")
        self.assertTrue(p1.is_file())
        self.assertEqual(config.load_accounts_store()["active"], "10001")
        self.assertEqual(config.load_creds()["cookies"]["SESSDATA"], "sess-a-10001")

        p2 = _save("10002", "Bob", site="intl", tags=["user"], note="用户", tag="b")
        store = config.load_accounts_store()
        self.assertEqual(store["active"], "10001")
        self.assertEqual(set(store["accounts"]), {"10001", "10002"})
        self.assertEqual(store["accounts"]["10002"]["site"], "intl")
        self.assertEqual(store["accounts"]["10002"]["cookies"]["user_site"], "OVERSEAS")
        # 新账号不抢占 active 与 credentials.json 镜像
        self.assertEqual(config.load_creds()["cookies"]["DedeUserID"], "10001")
        self.assertTrue(p2.is_file())

        # 重新登录同一 mid：更新 Cookie、合并标签、保留备注
        _save("10001", "Alice2", tags=["learning,学习"], tag="a2")
        alice = config.load_accounts_store()["accounts"]["10001"]
        self.assertEqual(alice["tags"], ["muse", "learning", "学习"])
        self.assertEqual(alice["note"], "自用")
        self.assertEqual(alice["cookies"]["SESSDATA"], "sess-a2-10001")
        self.assertEqual(alice["profile"]["uname"], "Alice2")

        # activate=True 才切换 active 与镜像
        _save("10003", "Carol", tags=["muse"], activate=True, tag="c")
        self.assertEqual(config.load_accounts_store()["active"], "10003")
        self.assertEqual(config.load_creds()["cookies"]["SESSDATA"], "sess-c-10003")
        self.assertNotIn("user_site", config.load_creds()["cookies"])

        out = ops_accounts.list_accounts()
        self.assertEqual(out["count"], 3)
        self.assertEqual(out["active"], "10003")
        self.assertEqual(out["account"]["id"], out["active"])
        self.assertEqual(out["site"], "cn")
        dumped = json.dumps(out, ensure_ascii=False)
        for secret in ("sess-a2-10001", "sess-b-10002", "sess-c-10003", "csrf-", "SESSDATA", "bili_jct", "cookies"):
            self.assertNotIn(secret, dumped)
        by_id = {a["id"]: a for a in out["accounts"]}
        self.assertTrue(by_id["10003"]["active"])
        self.assertFalse(by_id["10001"]["active"])
        self.assertEqual(by_id["10002"]["site"], "intl")

    def test_migrate_legacy_credentials_json(self):
        home = self.tmp / "home"
        home.mkdir(parents=True, exist_ok=True)
        legacy = {
            "version": 2, "saved_at": 1700000000, "site": "intl",
            "profile": {"mid": 20001, "uname": "旧号"},
            "cookies": {**_cookies("20001", "legacy"), "user_site": "OVERSEAS"},
        }
        (home / "credentials.json").write_text(json.dumps(legacy, ensure_ascii=False), encoding="utf-8")
        self.assertFalse(config.accounts_path().exists())

        store = config.load_accounts_store()
        self.assertTrue(config.accounts_path().exists())
        self.assertEqual(store["active"], "20001")
        acct = store["accounts"]["20001"]
        self.assertEqual(acct["uname"] if "uname" in acct else acct["profile"]["uname"], "旧号")
        self.assertEqual((acct["site"], acct["tags"], acct["note"]), ("intl", [], ""))
        self.assertEqual(acct["created_at"], 1700000000)
        creds = config.load_creds()
        self.assertEqual(creds["site"], "intl")
        self.assertEqual(creds["cookies"]["SESSDATA"], "sess-legacy-20001")

    def test_resolve_by_id_nickname_tag_env_and_ambiguous(self):
        self.setup_team()
        self.assertEqual(config.resolve_account("10001")["id"], "10001")
        self.assertEqual(config.resolve_account("alice")["id"], "10001")   # 昵称忽略大小写
        self.assertEqual(config.resolve_account("muse")["id"], "10001")
        with self.assertRaises(InputError) as ctx:
            config.resolve_account("user")  # Bob 和 Carol 都有 user 标签
        self.assertIn("10002", ctx.exception.message)
        self.assertIn("10003", ctx.exception.message)
        with self.assertRaises(InputError):
            config.resolve_account("nobody")

        os.environ["BILI_MUSE_ACCOUNT"] = "10003"
        self.assertEqual(config.resolve_account(None)["id"], "10003")
        self.assertEqual(config.load_creds()["cookies"]["DedeUserID"], "10003")
        self.assertEqual(config.resolve_account("10001")["id"], "10001")  # 显式参数优先于环境变量
        os.environ["BILI_MUSE_ACCOUNT"] = "missing"
        with self.assertRaises(InputError):
            config.resolve_account(None)

    def test_accounts_use_tag_remove_and_logout_semantics(self):
        self.setup_team()
        out = ops_accounts.use_account("Alice")
        self.assertEqual(out["active"], "10001")
        self.assertEqual(config.load_creds()["cookies"]["DedeUserID"], "10001")

        tagged = ops_accounts.tag_account("10001", add="muse,学习")
        self.assertEqual(tagged["tags"], ["muse", "学习"])
        tagged = ops_accounts.tag_account("10001", remove="学习")
        self.assertEqual(tagged["tags"], ["muse"])
        tagged = ops_accounts.tag_account("10001", set_tags="self, 推荐")
        self.assertEqual(tagged["tags"], ["self", "推荐"])
        with self.assertRaises(InputError):
            ops_accounts.tag_account("10001")
        with self.assertRaises(InputError):
            ops_accounts.tag_account("10001", add="x", set_tags="y")
        # 不能用已被替换掉的旧标签定位
        with self.assertRaises(InputError):
            ops_accounts.tag_account("学习", add="x")

        removed = ops_accounts.remove_account("Carol")  # 非 active
        self.assertEqual(removed["remaining"], 2)
        self.assertEqual(config.load_accounts_store()["active"], "10001")

        res = auth.logout()  # 无参移除 active Alice
        self.assertTrue(res["logged_out"])
        self.assertEqual(res["account"]["id"], "10001")
        self.assertFalse(config.creds_path().exists())
        self.assertEqual(config.load_accounts_store()["active"], None)
        self.assertEqual(set(config.load_accounts_store()["accounts"]), {"10002"})
        with self.assertRaises(AuthError):
            auth.whoami()
        # 显式指定剩下的 Bob 仍可用
        self.assertEqual(config.resolve_account("10002")["id"], "10002")

        res = auth.logout(all=True)
        self.assertTrue(res["all"])
        self.assertEqual(res["removed_count"], 1)
        self.assertEqual(config.load_accounts_store()["accounts"], {})
        with self.assertRaises(InputError):
            auth.logout(account="10002", all=True)
        with self.assertRaises(InputError):
            auth.logout(account="ghost")

    def test_account_brief_and_detail_never_include_cookies(self):
        _save("10001", "Alice", site="intl", tags=["muse"], note="n", tag="x")
        acct = config.resolve_account("10001")
        brief = config.account_brief(acct)
        self.assertEqual(set(brief), {"id", "uname", "site", "tags", "note"})
        self.assertEqual(brief["site"], "intl")
        self.assertNotIn("cookies", brief)
        self.assertNotIn("sess-x-10001", json.dumps(brief))


class TestAuthMultiAccount(Base):
    def test_login_cookie_new_account_nonactive_then_merge_and_activate(self):
        _save("10001", "Alice", tags=["muse"], activate=True, tag="a")
        raw = json.dumps({"SESSDATA": "s", "bili_jct": "j", "DedeUserID": "10002"})
        fake_info = {"mid": 10002, "uname": "Bob"}
        with mock.patch("bili_muse.auth.fetch_self_info", return_value=fake_info), \
                mock.patch("bili_muse.auth.enrich_cookies", side_effect=lambda c, cookies, info: cookies):
            res = auth.login_cookie(raw, site="intl", tags="user", note="用户号")
        self.assertEqual(res["site"], "intl")
        self.assertEqual(res["account"]["id"], "10002")
        self.assertEqual(res["account"]["tags"], ["user"])
        self.assertEqual(res["account"]["note"], "用户号")
        self.assertEqual(config.load_accounts_store()["active"], "10001")
        self.assertNotIn("sess", json.dumps(res).replace("SESSDATA", ""))
        bob = config.load_accounts_store()["accounts"]["10002"]
        self.assertEqual(bob["cookies"]["user_site"], "OVERSEAS")
        self.assertEqual(bob["note"], "用户号")

        with mock.patch("bili_muse.auth.fetch_self_info", return_value=fake_info), \
                mock.patch("bili_muse.auth.enrich_cookies", side_effect=lambda c, cookies, info: cookies):
            res2 = auth.login_cookie(raw, site="intl", tags="学习")
        self.assertEqual(res2["account"]["tags"], ["user", "学习"])
        self.assertEqual(res2["account"]["note"], "用户号")
        self.assertEqual(config.load_accounts_store()["active"], "10001")

        fake3 = {"mid": 10003, "uname": "Carol"}
        with mock.patch("bili_muse.auth.fetch_self_info", return_value=fake3), \
                mock.patch("bili_muse.auth.enrich_cookies", side_effect=lambda c, cookies, info: cookies):
            res3 = auth.login_cookie(
                json.dumps({"SESSDATA": "s3", "bili_jct": "j3", "DedeUserID": "10003"}),
                tags="user", activate=True,
            )
        self.assertEqual(res3["account"]["tags"], ["user"])
        self.assertEqual(config.load_accounts_store()["active"], "10003")
        self.assertEqual(config.load_creds()["cookies"]["DedeUserID"], "10003")

    def test_qr_generate_with_account_extras_saves_pending(self):
        gen_payload = {
            "code": 0, "message": "OK",
            "data": {"url": "https://account.bilibili.com/h5/account-h5/auth/scan-web?qrcode_key=K1", "qrcode_key": "K1"},
        }

        def fake_http(site="cn", cookies=None):
            class H:
                def __init__(self):
                    import httpx
                    self.cookies = httpx.Cookies()

                def __enter__(self):
                    return self

                def __exit__(self, *exc):
                    return False

                def get(self, *a, **kw):
                    return type("R", (), {"status_code": 200, "json": staticmethod(lambda: gen_payload)})()

            return H()

        with mock.patch("bili_muse.auth._new_session_cookies", return_value={"buvid3": "B3", "b_nut": "1"}), \
                mock.patch("bili_muse.auth._fresh_http", side_effect=fake_http):
            res = auth.qr_generate("cn", tags=["muse", "自用"], note="我的号", activate=True)
        self.assertEqual(res["pending_account"], {"tags": ["muse", "自用"], "note": "我的号", "activate": True})
        pending = config.load_pending_qr()
        self.assertEqual(pending["tags"], ["muse", "自用"])
        self.assertEqual(pending["note"], "我的号")
        self.assertIs(pending["activate"], True)
        self.assertEqual(pending["site"], "cn")

    def test_qr_poll_switch_site_preserves_pending_account_options(self):
        config.save_pending_qr(
            "key-cn", "https://example.invalid/qr", site="cn", session={"buvid3": "B3"},
            tags=["user"], note="给用户", activate=True,
        )
        fake_switch = {"state": "switch_site", "to_site": "intl", "message": "x"}
        fresh = {
            "ok": True, "action": "login_qr", "site": "intl",
            "login_url": "https://example.invalid/intl-qr", "qr_png_path": None, "expires_in_seconds": 180,
        }
        def fake_gen(site, **kw):
            # 模拟真实 qr_generate 的副作用：把新站点的 pending 状态写回磁盘
            config.save_pending_qr(
                "key-intl", "https://example.invalid/intl-qr", site=site,
                came_from=kw.get("came_from"), session=kw.get("session"),
                tags=kw.get("tags"), note=kw.get("note"), activate=kw.get("activate"),
            )
            return fresh

        with mock.patch("bili_muse.auth._poll_once", return_value=fake_switch) as m_poll, \
                mock.patch("bili_muse.auth.qr_generate", side_effect=fake_gen) as m_gen:
            res = auth.qr_poll(0)
        self.assertEqual(res["state"], "switch_site")
        m_poll.assert_called_once_with("key-cn", "cn", {"buvid3": "B3"})
        m_gen.assert_called_once_with(
            "intl", came_from="cn", session={"buvid3": "B3"},
            tags=["user"], note="给用户", activate=True,
        )
        self.assertEqual(res["pending_account"], {"tags": ["user"], "note": "给用户", "activate": True})
        pending = config.load_pending_qr()
        self.assertEqual((pending["site"], pending["tags"], pending["note"], pending["activate"]),
                         ("intl", ["user"], "给用户", True))

    def test_qr_poll_success_creates_tagged_account_and_activates(self):
        _save("10001", "Alice", tags=["muse"], activate=True, tag="a")
        config.save_pending_qr(
            "key-intl", "https://example.invalid/qr", site="intl",
            tags=["user"], note="用户号", activate=True,
        )
        url = (
            "https://passport.bilibili.com/x/passport-login/web/crossDomain?"
            "DedeUserID=10002&DedeUserID__ckMd5=md5b&SESSDATA=sessB&bili_jct=csrfB&user_site=OVERSEAS&gourl=x"
        )
        resp = type("R", (), {
            "status_code": 200,
            "json": staticmethod(lambda: {"code": 0, "data": {"code": 0, "url": url}}),
        })()
        with mock.patch("bili_muse.auth._fresh_http", return_value=type("H", (), {
                    "cookies": __import__("httpx").Cookies(),
                    "__enter__": lambda self: self, "__exit__": lambda self, *e: False,
                    "get": lambda self, *a, **kw: resp,
                })()), \
                mock.patch("bili_muse.auth.fetch_self_info", return_value={"mid": 10002, "uname": "Bob"}), \
                mock.patch("bili_muse.auth.enrich_cookies", side_effect=lambda c, cookies, info: cookies):
            res = auth.qr_poll(0)
        self.assertEqual(res["state"], "confirmed")
        self.assertEqual(res["site"], "intl")
        self.assertEqual(res["account"]["tags"], ["user"])
        self.assertEqual(res["account"]["note"], "用户号")
        store = config.load_accounts_store()
        self.assertEqual(store["active"], "10002")
        self.assertEqual(store["accounts"]["10001"]["tags"], ["muse"])  # 旧账号保留
        bob = store["accounts"]["10002"]
        self.assertEqual(bob["site"], "intl")
        self.assertEqual(bob["cookies"]["user_site"], "OVERSEAS")
        self.assertEqual(bob["cookies"]["SESSDATA"], "sessB")
        self.assertEqual(config.load_creds()["cookies"]["DedeUserID"], "10002")
        self.assertIsNone(config.load_pending_qr())
        self.assertNotIn("sessB", json.dumps(res, ensure_ascii=False))
        self.assertNotIn("csrfB", json.dumps(res, ensure_ascii=False))

    def test_whoami_selects_account_by_tag_or_id(self):
        self.setup_team()
        with mock.patch("bili_muse.auth.fetch_self_info", return_value={"mid": 10001, "uname": "Alice"}) as m:
            res = auth.whoami("muse")
        self.assertEqual(res["account"]["id"], "10001")
        self.assertEqual(res["site"], "cn")
        self.assertEqual(m.call_args[0][0].site, "cn")
        with mock.patch("bili_muse.auth.fetch_self_info", return_value={"mid": 10002, "uname": "Bob"}) as m:
            res = auth.whoami("10002")
        self.assertEqual(res["account"]["id"], "10002")
        self.assertEqual(m.call_args[0][0].cookies["DedeUserID"], "10002")
        with self.assertRaises(InputError):
            auth.whoami("user")  # Bob/Carol 重名标签


class TestHistory(Base):
    def _fake(self, pages):
        calls = []

        def handler(method, url, kwargs):
            calls.append((method, url, dict(kwargs.get("params") or {})))
            return pages[len(calls) - 1]

        fake = FakeClient(data_handler=handler)
        return fake, calls

    def test_history_cursor_pagination_and_normalization(self):
        _save("10002", "Bob", activate=True, tag="bob")
        pages = [
            {
                "list": [
                    {"history": {"oid": 170001, "bvid": BV1, "business": "archive"}, "title": "视频一",
                     "author_name": "UP1", "author_mid": 7, "cover": "c1", "duration": 120,
                     "progress": -1, "view_at": 3000, "uri": "u1"},
                    {"history": {"oid": 170002, "bvid": BV2, "business": "archive"}, "title": "视频二",
                     "author_name": "UP2", "duration": 60, "progress": 60, "view_at": 2900},
                    {"history": {"oid": 170003, "bvid": BV3, "business": "archive"}, "title": "视频三",
                     "author_name": "UP3", "duration": 90, "progress": 10, "view_at": 2800},
                ],
                "cursor": {"max": 170003, "view_at": 2800, "business": "archive", "ps": 3},
            },
            {
                "list": [
                    {"history": {"oid": 170004, "bvid": "BV1aaaaaaaaa", "business": "archive"},
                     "title": "视频四", "author_name": "UP4", "duration": 30, "progress": 5, "view_at": 2700},
                    {"history": {"oid": 170005, "bvid": "BV1bbbbbbbbb", "business": "live"},
                     "title": "直播（archive 过滤掉）", "view_at": 2600},
                    {"history": {"oid": 170006, "bvid": "BV1ccccccccc", "business": "archive"},
                     "title": "视频五", "author_name": "UP6", "duration": 50, "progress": 0, "view_at": 2500},
                ],
                "cursor": {"max": 170006, "view_at": 2500, "business": "archive", "ps": 3},
            },
        ]
        fake, calls = self._fake(pages)
        with mock.patch("bili_muse.ops_history.BiliClient", return_value=fake):
            res = ops_history.get_history(limit=5, history_type="archive", account="10002")
        self.assertEqual(res["action"], "history")
        self.assertEqual(res["site"], "cn")
        self.assertEqual(res["account"]["id"], "10002")
        self.assertEqual(res["count"], 5)
        self.assertEqual([i["bvid"] for i in res["items"]], [BV1, BV2, BV3, "BV1aaaaaaaaa", "BV1ccccccccc"])
        self.assertEqual([i["finished"] for i in res["items"]], [True, True, False, False, False])
        self.assertEqual(res["items"][0]["aid"], 170001)
        self.assertEqual(res["items"][0]["author"], "UP1")
        self.assertEqual(res["items"][0]["author_mid"], 7)
        self.assertEqual(res["items"][0]["view_at"], 3000)
        self.assertTrue(res["has_more"])
        self.assertEqual(res["cursor"], {"max": 170006, "view_at": 2500, "business": "archive"})
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0][2], {"type": "archive", "ps": 5})
        self.assertEqual(calls[1][2], {"type": "archive", "ps": 2, "max": 170003, "view_at": 2800, "business": "archive"})
        self.assertTrue(fake.closed)
        self.assertNotIn("sess-bob-10002", json.dumps(res, ensure_ascii=False))

    def test_history_validation_and_no_more_cursor(self):
        _save("10001", "Alice", activate=True)
        fake, calls = self._fake([{"list": [], "cursor": {"max": 0, "view_at": 0, "business": "all"}}])
        with mock.patch("bili_muse.ops_history.BiliClient", return_value=fake):
            res = ops_history.get_history(limit=30, history_type="all")
        self.assertEqual(res["count"], 0)
        self.assertFalse(res["has_more"])
        self.assertEqual(calls[0][2]["type"], "all")
        with self.assertRaises(InputError):
            ops_history.get_history(limit=101)
        with self.assertRaises(InputError):
            ops_history.get_history(limit=0)
        with self.assertRaises(InputError):
            ops_history.get_history(history_type="pgc")

    def test_history_requires_login(self):
        with self.assertRaises(AuthError):
            ops_history.get_history(limit=5)


def _video_view(bvid):
    v = VIDEOS[bvid]
    return {
        "bvid": v["bvid"], "aid": v["aid"], "title": v["title"],
        "owner": {"name": v["author"], "mid": v["author_mid"]},
        "pic": v["cover"], "desc": "", "duration": v["duration"],
    }


class _ApiData:
    """按 URL 路由的 FakeClient data_handler（收藏夹列表 / 用户名片 / 视频详情 / 稍后观看列表）。"""

    def __init__(self, *, folders=None, toview=None, card_name=None):
        self.folders = list(folders or [])
        self.toview = list(toview or [])
        self.card_name = card_name
        self.calls = []

    def __call__(self, method, url, kwargs):
        params = dict(kwargs.get("params") or {})
        self.calls.append((method, url, params))
        if url == ops_fav.LIST_URL:
            return {"list": list(self.folders)}
        if url == ops_im.CARD_URL:
            return {"card": {"name": self.card_name, "face": "http://face"} if self.card_name else {}}
        if url == ops_im.VIEW_URL:
            return _video_view(params["bvid"])
        if url == ops_toview.LIST_URL:
            return {"list": list(self.toview)}
        raise AssertionError(f"unexpected data url: {url}")


class _ApiForms:
    """按 URL 路由的 FakeClient request_handler：记录 POST 表单，可注入失败或自定义返回。"""

    def __init__(self, *, folder_id=555, fail=None, responses=None):
        self.folder_id = folder_id
        self.fail = fail  # callable(url, form, index) -> payload | None
        self.responses = dict(responses or {})
        self.calls = []

    def __call__(self, method, url, kwargs):
        form = dict(kwargs.get("data") or {})
        self.calls.append((method, url, form))
        if self.fail:
            payload = self.fail(url, form, len(self.calls))
            if payload is not None:
                return payload
        if url in self.responses:
            return self.responses[url]
        if url == ops_fav.ADD_FOLDER_URL:
            return {"code": 0, "data": {"id": self.folder_id}}
        return {"code": 0, "data": {}}

    def urls(self):
        return [c[1] for c in self.calls]


FOLDERS = [
    {"id": 881, "title": "默认收藏夹", "intro": "", "media_count": 3, "attr": 0},
    {"id": 882, "title": "学习", "intro": "学习资料", "media_count": 1, "attr": 1},
]


def _no_secrets(test, payload):
    dumped = json.dumps(payload, ensure_ascii=False)
    for secret in ("sess-", "csrf-", "SESSDATA", "bili_jct", "cookies"):
        test.assertNotIn(secret, dumped)
    return dumped


class TestFavorites(Base):
    def _client(self, data, forms=None, mid="10002", tag="bob"):
        return FakeClient(cookies=_cookies(mid, tag), data_handler=data, request_handler=forms)

    def test_list_favorites_normalizes_and_hides_cookies(self):
        _save("10002", "Bob", activate=True, tag="bob")
        data = _ApiData(folders=FOLDERS)
        fake = self._client(data)
        with mock.patch("bili_muse.ops_fav.BiliClient", return_value=fake) as m_cls:
            res = ops_fav.list_favorites()
        self.assertEqual(res["action"], "favorites_list")
        self.assertEqual(res["site"], "cn")
        self.assertEqual(res["account"]["id"], "10002")
        self.assertEqual(res["uid"], 10002)
        self.assertEqual(res["count"], 2)
        self.assertEqual(res["folders"][0], {
            "id": 881, "title": "默认收藏夹", "intro": "", "media_count": 3, "private": False,
        })
        self.assertEqual(res["folders"][1], {
            "id": 882, "title": "学习", "intro": "学习资料", "media_count": 1, "private": True,
        })
        self.assertEqual(data.calls, [("GET", ops_fav.LIST_URL, {
            "up_mid": 10002, "type": 2, "web_location": "333.1387",
        })])
        self.assertEqual(m_cls.call_args.kwargs["site"], "cn")
        self.assertTrue(fake.closed)
        _no_secrets(self, res)

    def test_find_folder_rules(self):
        folders = [ops_fav._normalize_folder(f) for f in FOLDERS]
        self.assertEqual(ops_fav.find_folder(folders, folder="学习")["id"], 882)
        self.assertEqual(ops_fav.find_folder(folders, folder="学习", folder_id=882)["id"], 882)
        self.assertEqual(ops_fav.find_folder(folders, folder_id="882")["id"], 882)
        self.assertIsNone(ops_fav.find_folder(folders, folder="学习资料"))  # 只按标题匹配，不匹配简介
        english = [ops_fav._normalize_folder({"id": 901, "title": "Learning Plan", "attr": 0})]
        self.assertEqual(ops_fav.find_folder(english, folder="learning plan")["id"], 901)

        dup = folders + [ops_fav._normalize_folder({"id": 883, "title": "学习", "attr": 0})]
        with self.assertRaises(InputError) as ctx:
            ops_fav.find_folder(dup, folder="学习")
        self.assertIn("882", ctx.exception.message)
        self.assertIn("883", ctx.exception.message)
        with self.assertRaises(InputError):
            ops_fav.find_folder(folders, folder_id=999)
        with self.assertRaises(InputError) as ctx:
            ops_fav.find_folder(folders, folder="别的名字", folder_id=882)
        self.assertIn("学习", ctx.exception.message)
        for bad in ("abc", "0", "-3", ""):
            with self.assertRaises(InputError):
                ops_fav.parse_folder_id(bad)
        self.assertEqual(ops_fav.parse_folder_id(" 882 "), 882)

    def test_create_favorite_dry_run_and_execute(self):
        _save("10002", "Bob", activate=True, tag="bob")
        with mock.patch("bili_muse.ops_fav.BiliClient", side_effect=AssertionError("dry-run 不应创建客户端")):
            res = ops_fav.create_favorite("学习计划", intro="每周学习", private=True)
        self.assertTrue(res["dry_run"])
        self.assertFalse(res["executed"])
        self.assertEqual(res["action"], "favorites_create")
        self.assertEqual(res["site"], "cn")
        self.assertEqual(res["account"]["id"], "10002")
        self.assertEqual(res["preview"]["folder"], {"title": "学习计划", "intro": "每周学习", "private": True})
        self.assertEqual(res["preview"]["owner"]["id"], "10002")
        self.assertIn("私有收藏夹《学习计划》", res["preview"]["summary"])
        _no_secrets(self, res)

        forms = _ApiForms(folder_id=555)
        fake = self._client(_ApiData(), forms)
        with mock.patch("bili_muse.ops_fav.BiliClient", return_value=fake):
            res = ops_fav.create_favorite("学习计划", intro="每周学习", private=True, yes=True)
        self.assertFalse(res["dry_run"])
        self.assertTrue(res["executed"])
        self.assertEqual(res["result"]["folder"], {
            "id": 555, "title": "学习计划", "intro": "每周学习", "media_count": 0, "private": True,
        })
        self.assertEqual(forms.urls(), [ops_fav.ADD_FOLDER_URL])
        self.assertEqual(forms.calls[0][2], {
            "title": "学习计划", "intro": "每周学习", "privacy": 1, "cover": "", "csrf": "csrf-bob-10002",
        })
        self.assertTrue(fake.closed)
        _no_secrets(self, res)

    def test_create_favorite_recovers_id_from_list_when_api_omits_it(self):
        _save("10002", "Bob", activate=True, tag="bob")
        data = _ApiData(folders=[{"id": 556, "title": "自动找回", "intro": "", "media_count": 0, "attr": 0}])
        forms = _ApiForms(responses={ops_fav.ADD_FOLDER_URL: {"code": 0, "data": {}}})
        fake = self._client(data, forms)
        with mock.patch("bili_muse.ops_fav.BiliClient", return_value=fake):
            res = ops_fav.create_favorite("自动找回", yes=True)
        self.assertEqual(res["result"]["folder"]["id"], 556)
        self.assertEqual(res["result"]["folder"]["title"], "自动找回")
        self.assertFalse(res["result"]["folder"]["private"])
        self.assertEqual(forms.urls(), [ops_fav.ADD_FOLDER_URL])
        self.assertTrue(any(url == ops_fav.LIST_URL for _, url, _ in data.calls))
        self.assertTrue(fake.closed)

    def test_add_favorites_dry_run_execute_and_partial_failure(self):
        _save("10003", "Carol", tags=["user"], tag="carol")
        data = _ApiData(folders=FOLDERS)
        forms = _ApiForms()
        fake = self._client(data, forms, mid="10003", tag="carol")
        with mock.patch("bili_muse.ops_fav.BiliClient", return_value=fake):
            res = ops_fav.add_favorites(f"{BV1},{BV2}", folder="学习", account="carol")
        self.assertTrue(res["dry_run"])
        self.assertFalse(res["executed"])
        self.assertEqual(res["action"], "favorites_add")
        self.assertEqual(res["account"]["id"], "10003")
        self.assertEqual(res["preview"]["folder"]["id"], 882)
        self.assertEqual(res["preview"]["count"], 2)
        self.assertEqual([v["bvid"] for v in res["preview"]["videos"]], [BV1, BV2])
        self.assertEqual(forms.calls, [])
        self.assertTrue(fake.closed)
        _no_secrets(self, res)

        data2 = _ApiData(folders=FOLDERS)
        forms2 = _ApiForms()
        fake2 = self._client(data2, forms2, mid="10003", tag="carol")
        with mock.patch("bili_muse.ops_fav.BiliClient", return_value=fake2), \
                mock.patch("time.sleep") as m_sleep:
            res = ops_fav.add_favorites([BV1, BV2], folder="学习", yes=True, account="carol")
        self.assertTrue(res["executed"])
        self.assertEqual(res["result"]["added_count"], 2)
        self.assertEqual([i["status"] for i in res["result"]["items"]], ["added", "added"])
        self.assertEqual(forms2.urls(), [ops_fav.DEAL_URL, ops_fav.DEAL_URL])
        self.assertEqual(forms2.calls[0][2], {
            "rid": 170001, "type": 2, "add_media_ids": "882", "del_media_ids": "", "csrf": "csrf-carol-10003",
        })
        self.assertEqual(forms2.calls[1][2]["rid"], 170002)
        m_sleep.assert_called_once_with(1.0)
        self.assertTrue(fake2.closed)
        _no_secrets(self, res)

        def fail_second(url, form, idx):
            if url == ops_fav.DEAL_URL and form.get("rid") == 170002:
                return {"code": -404, "message": "啥都木有"}
            return None

        data3 = _ApiData(folders=FOLDERS)
        forms3 = _ApiForms(fail=fail_second)
        fake3 = self._client(data3, forms3, mid="10003", tag="carol")
        with mock.patch("bili_muse.ops_fav.BiliClient", return_value=fake3), \
                mock.patch("time.sleep"):
            with self.assertRaises(ApiError) as ctx:
                ops_fav.add_favorites([BV1, BV2], folder="学习", yes=True, account="carol")
        exc = ctx.exception
        self.assertEqual(exc.code, -404)
        self.assertIn("已成功 1 项", exc.message)
        self.assertIn("《测试视频一》（BV1xx411c7mD）", exc.message)
        self.assertIn("失败在：《测试视频二》（BV1GJ411x7h7）", exc.message)
        self.assertIn("不要重发已成功的项", exc.message)
        self.assertTrue(exc.hint.startswith("先核对账号里的实际状态"))
        self.assertEqual(exc.detail["succeeded"], [f"《测试视频一》（{BV1}）"])
        self.assertEqual(exc.detail["failed"], f"《测试视频二》（{BV2}）")
        self.assertIn("succeeded", exc.to_dict()["error"]["detail"])
        self.assertEqual(forms3.urls(), [ops_fav.DEAL_URL, ops_fav.DEAL_URL])
        self.assertTrue(fake3.closed)

    def test_remove_favorites_dry_run_and_execute(self):
        _save("10003", "Carol", tags=["user"], tag="carol")
        forms = _ApiForms()
        fake = self._client(_ApiData(folders=FOLDERS), forms, mid="10003", tag="carol")
        with mock.patch("bili_muse.ops_fav.BiliClient", return_value=fake):
            res = ops_fav.remove_favorites([BV1], folder_id="882", account="carol")
        self.assertTrue(res["dry_run"])
        self.assertEqual(res["action"], "favorites_remove")
        self.assertEqual(forms.calls, [])
        self.assertTrue(fake.closed)

        forms2 = _ApiForms()
        fake2 = self._client(_ApiData(folders=FOLDERS), forms2, mid="10003", tag="carol")
        with mock.patch("bili_muse.ops_fav.BiliClient", return_value=fake2):
            res = ops_fav.remove_favorites([BV1, BV2], folder="学习", yes=True, account="carol")
        self.assertTrue(res["executed"])
        self.assertEqual(res["result"]["removed_count"], 2)
        self.assertEqual([i["status"] for i in res["result"]["items"]], ["removed", "removed"])
        self.assertEqual(forms2.urls(), [ops_fav.BATCH_DEL_URL])
        self.assertEqual(forms2.calls[0][2], {
            "media_id": 882, "resources": "170001:2,170002:2", "csrf": "csrf-carol-10003",
        })
        self.assertTrue(fake2.closed)
        _no_secrets(self, res)

    def test_validation_errors(self):
        _save("10002", "Bob", activate=True, tag="bob")
        with self.assertRaises(InputError):
            ops_fav.create_favorite("   ")
        with self.assertRaises(InputError):
            ops_fav.create_favorite("长" * 41)
        with self.assertRaises(InputError):
            ops_fav.create_favorite("正常", intro="长" * 201)
        with self.assertRaises(InputError):
            ops_fav.add_favorites([BV1])
        with self.assertRaises(InputError):
            ops_fav.add_favorites([], folder="学习")
        too_many = [f"BV{i:010d}" for i in range(21)]
        with self.assertRaises(InputError):
            ops_fav.add_favorites(too_many, folder="学习")
        with self.assertRaises(InputError):
            ops_fav.remove_favorites([BV1])
        with self.assertRaises(InputError):
            ops_fav.add_favorites([BV1], folder="学习", folder_id="abc")
        # 没有登录凭据
        config.clear_all_creds()
        with self.assertRaises(AuthError):
            ops_fav.list_favorites()
        with self.assertRaises(AuthError):
            ops_fav._csrf(FakeClient(cookies={"DedeUserID": "1"}))


TV_ITEMS = [
    {"bvid": BV1, "aid": 170001, "title": "视频一", "owner": {"name": "UP主A", "mid": 7}, "pic": "p1",
     "duration": 120, "progress": -1, "add_at": 3000, "cid": 111},
    {"bvid": BV2, "aid": 170002, "title": "视频二", "owner": {"name": "UP主B", "mid": 8}, "cover": "c2",
     "duration": 60, "progress": 30, "add_at": 2900},
    {"bvid": BV3, "aid": 170003, "title": "视频三", "owner": {"name": "UP主C"}, "duration": 90,
     "progress": 90, "add_at": 2800},
]


class TestWatchLater(Base):
    def _client(self, data, forms=None, mid="10002", tag="bob"):
        return FakeClient(cookies=_cookies(mid, tag), data_handler=data, request_handler=forms)

    def test_list_watch_later_normalizes(self):
        _save("10002", "Bob", activate=True, tag="bob")
        data = _ApiData(toview=TV_ITEMS)
        fake = self._client(data)
        with mock.patch("bili_muse.ops_toview.BiliClient", return_value=fake):
            res = ops_toview.list_watch_later()
        self.assertEqual(res["action"], "watch_later_list")
        self.assertEqual(res["site"], "cn")
        self.assertEqual(res["account"]["id"], "10002")
        self.assertEqual(res["count"], 3)
        self.assertEqual([i["finished"] for i in res["items"]], [True, False, True])
        self.assertEqual(res["items"][0], {
            "bvid": BV1, "aid": 170001, "title": "视频一", "author": "UP主A", "author_mid": 7,
            "cover": "p1", "duration": 120, "progress": -1, "finished": True, "add_at": 3000, "cid": 111,
        })
        self.assertEqual(res["items"][1]["cover"], "c2")
        self.assertEqual(res["items"][1]["author"], "UP主B")
        self.assertEqual(data.calls, [("GET", ops_toview.LIST_URL, {})])
        self.assertTrue(fake.closed)
        _no_secrets(self, res)

    def test_add_watch_later_dry_run_and_execute(self):
        _save("10002", "Bob", activate=True, tag="bob")
        forms = _ApiForms()
        fake = self._client(_ApiData(), forms)
        with mock.patch("bili_muse.ops_toview.BiliClient", return_value=fake):
            res = ops_toview.add_watch_later([BV1, BV2])
        self.assertTrue(res["dry_run"])
        self.assertEqual(res["action"], "watch_later_add")
        self.assertEqual(res["preview"]["count"], 2)
        self.assertEqual(forms.calls, [])
        self.assertTrue(fake.closed)
        _no_secrets(self, res)

        forms2 = _ApiForms()
        fake2 = self._client(_ApiData(), forms2)
        with mock.patch("bili_muse.ops_toview.BiliClient", return_value=fake2), \
                mock.patch("time.sleep") as m_sleep:
            res = ops_toview.add_watch_later(f"{BV1},{BV2}", yes=True)
        self.assertTrue(res["executed"])
        self.assertEqual(res["result"]["added_count"], 2)
        self.assertEqual([i["status"] for i in res["result"]["items"]], ["added", "added"])
        self.assertEqual(forms2.urls(), [ops_toview.ADD_URL, ops_toview.ADD_URL])
        self.assertEqual(forms2.calls[0][2], {"aid": 170001, "csrf": "csrf-bob-10002", "viewed": "false"})
        self.assertEqual(forms2.calls[1][2]["aid"], 170002)
        m_sleep.assert_called_once_with(1.0)
        self.assertTrue(fake2.closed)
        _no_secrets(self, res)

    def test_remove_watch_later_and_partial_failure_keeps_error_type(self):
        _save("10002", "Bob", activate=True, tag="bob")
        forms = _ApiForms()
        fake = self._client(_ApiData(), forms)
        with mock.patch("bili_muse.ops_toview.BiliClient", return_value=fake), \
                mock.patch("time.sleep"):
            res = ops_toview.remove_watch_later([BV1, BV2], yes=True)
        self.assertTrue(res["executed"])
        self.assertEqual(res["result"]["removed_count"], 2)
        self.assertEqual(forms.urls(), [ops_toview.DEL_URL, ops_toview.DEL_URL])
        self.assertEqual(forms.calls[0][2], {"aid": 170001, "csrf": "csrf-bob-10002", "viewed": "false"})
        self.assertTrue(fake.closed)

        def fail_second(url, form, idx):
            if url == ops_toview.ADD_URL and form.get("aid") == 170002:
                return {"code": -509, "message": "请求过于频繁"}
            return None

        forms2 = _ApiForms(fail=fail_second)
        fake2 = self._client(_ApiData(), forms2)
        with mock.patch("bili_muse.ops_toview.BiliClient", return_value=fake2), \
                mock.patch("time.sleep"):
            with self.assertRaises(RiskControlError) as ctx:
                ops_toview.add_watch_later([BV1, BV2], yes=True)
        exc = ctx.exception
        self.assertEqual(exc.code, -509)
        self.assertIn("加入稍后观看已成功 1 项", exc.message)
        self.assertIn("失败在：《测试视频二》（BV1GJ411x7h7）", exc.message)
        self.assertIn("不要重发已成功的项", exc.message)
        self.assertEqual(exc.detail["succeeded"], [f"《测试视频一》（{BV1}）"])
        self.assertEqual(forms2.urls(), [ops_toview.ADD_URL, ops_toview.ADD_URL])
        self.assertTrue(fake2.closed)

    def test_validation_errors_and_login_required(self):
        _save("10002", "Bob", activate=True, tag="bob")
        with self.assertRaises(InputError):
            ops_toview.add_watch_later([])
        with self.assertRaises(InputError):
            ops_toview.remove_watch_later([f"BV{i:010d}" for i in range(21)])
        self.assertEqual(ops_toview.list_watch_later, ops_toview.watch_later_list)
        self.assertEqual(ops_toview.add_watch_later, ops_toview.watch_later_add)
        self.assertEqual(ops_toview.remove_watch_later, ops_toview.watch_later_remove)
        config.clear_all_creds()
        with self.assertRaises(AuthError):
            ops_toview.list_watch_later()


class TestPushDm(Base):
    def _fake(self, mid="10001", tag="alice"):
        return FakeClient(cookies=_cookies(mid, tag))

    def _dry_dm(self, sender_mid, sender_tag, *, target_uid=10002, target_name="Bob", to="bob", **kwargs):
        fake = self._fake(sender_mid, sender_tag)
        target = {"uid": target_uid, "name": target_name, "face": None}
        with mock.patch("bili_muse.ops_im.lookup_user", return_value=target) as m_lookup, \
                mock.patch("bili_muse.ops_im.fetch_video", side_effect=lambda client, bvid: dict(VIDEOS[bvid])), \
                mock.patch("bili_muse.ops_push.BiliClient", return_value=fake) as m_cls:
            res = ops_push.push_videos([BV1], to, "dm", **kwargs)
        return res, fake, m_lookup, m_cls

    def test_dm_dry_run_uses_unique_muse_sender_and_previews(self):
        self.setup_team()  # active=Bob(10002,user), Alice(10001,muse), Carol(10003,user)
        with mock.patch("bili_muse.ops_im.lookup_user", return_value={"uid": 10002, "name": "Bob", "face": None}) as m_lookup, \
                mock.patch("bili_muse.ops_im.fetch_video", side_effect=lambda client, bvid: dict(VIDEOS[bvid])) as m_fetch, \
                mock.patch("bili_muse.ops_im.send_im") as m_send:
            fake = self._fake("10001", "alice")
            with mock.patch("bili_muse.ops_push.BiliClient", return_value=fake) as m_cls:
                res = ops_push.push_videos(
                    [BV1, f"{BV2},{BV3}"], "bob", "dm", text="今晚看这两个", card_note="学习计划",
                )
        self.assertEqual(res["action"], "push_videos")
        self.assertTrue(res["dry_run"])
        self.assertFalse(res["executed"])
        self.assertEqual(res["site"], "cn")
        self.assertEqual(res["account"]["id"], "10001")
        preview = res["preview"]
        self.assertEqual(preview["via"], "dm")
        self.assertEqual(preview["sender"], config.account_brief(config.find_account("10001")))
        self.assertEqual(preview["target"], {"uid": 10002, "name": "Bob", "face": None})
        self.assertEqual([v["bvid"] for v in preview["videos"]], [BV1, BV2, BV3])
        self.assertEqual(preview["text"], "今晚看这两个")
        self.assertEqual(preview["card_note"], "学习计划")
        self.assertEqual(preview["message_count"], 4)
        self.assertEqual(len(preview["cards"]), 3)
        self.assertEqual(preview["cards"][0], {
            "id": 170001, "source": 5, "bvid": BV1, "title": "测试视频一", "author": "UP主A",
            "thumb": "http://i0.hdslb.com/c1.jpg", "url": f"https://www.bilibili.com/video/{BV1}",
            "headline": "学习计划",
        })
        self.assertIn("学习计划", res["preview"]["summary"])
        self.assertIn("文字私信「今晚看这两个」", res["preview"]["summary"])
        self.assertIn("--yes", res["next"])
        self.assertEqual(m_cls.call_args.kwargs["site"], "cn")
        self.assertEqual(fake.cookies["DedeUserID"], "10001")
        m_lookup.assert_called_once_with(fake, 10002)
        self.assertEqual(m_fetch.call_count, 3)
        m_send.assert_not_called()
        self.assertTrue(fake.closed)
        _no_secrets(self, res)

    def test_dm_execute_sends_text_then_cards_with_interval(self):
        self.setup_team()
        fake = self._fake("10001", "alice")
        sends = []
        keys = iter(["key-text", "key-v1", "key-v2"])

        def fake_send(client, receiver, msg_type, content):
            sends.append((client.cookies["DedeUserID"], receiver, msg_type, json.loads(json.dumps(content))))
            return {"msg_key": next(keys)}

        with mock.patch("bili_muse.ops_im.lookup_user", return_value={"uid": 10002, "name": "Bob", "face": None}), \
                mock.patch("bili_muse.ops_im.fetch_video", side_effect=lambda client, bvid: dict(VIDEOS[bvid])), \
                mock.patch("bili_muse.ops_im.send_im", side_effect=fake_send), \
                mock.patch("bili_muse.ops_push.BiliClient", return_value=fake), \
                mock.patch("time.sleep") as m_sleep:
            res = ops_push.push_videos(
                f"{BV1},{BV2}", "10002", "message", text="  你好  ", card_note="附言", yes=True,
            )
        self.assertFalse(res["dry_run"])
        self.assertTrue(res["executed"])
        self.assertEqual(res["site"], "cn")
        self.assertEqual(res["account"]["id"], "10001")
        result = res["result"]
        self.assertEqual(result["via"], "dm")
        self.assertEqual(result["sender"]["id"], "10001")
        self.assertEqual(result["target"]["uid"], 10002)
        self.assertEqual(result["total_videos"], 2)
        self.assertEqual(result["succeeded_videos"], 2)
        self.assertTrue(result["text_sent"])
        self.assertEqual(result["text_msg_key"], "key-text")
        self.assertEqual(result["msg_keys"], ["key-v1", "key-v2"])
        self.assertEqual([v["msg_key"] for v in result["videos"]], ["key-v1", "key-v2"])
        self.assertEqual([v["title"] for v in result["videos"]], ["测试视频一", "测试视频二"])

        self.assertEqual(len(sends), 3)
        self.assertEqual(sends[0][:3], ("10001", 10002, ops_im.MSG_TYPE_TEXT))
        self.assertEqual(sends[0][3], {"content": "你好"})
        self.assertEqual(sends[1][:3], ("10001", 10002, ops_im.MSG_TYPE_SHARE_VIDEO))
        self.assertEqual(sends[1][3]["bvid"], BV1)
        self.assertEqual(sends[1][3]["id"], 170001)
        self.assertEqual(sends[1][3]["source"], 5)
        self.assertEqual(sends[1][3]["headline"], "附言")
        self.assertEqual(sends[1][3]["url"], f"https://www.bilibili.com/video/{BV1}")
        self.assertEqual(sends[2][3]["bvid"], BV2)
        self.assertEqual(m_sleep.call_args_list, [mock.call(1.0), mock.call(1.0)])
        self.assertTrue(fake.closed)
        _no_secrets(self, res)

    def test_dm_execute_without_text_sends_cards_only(self):
        self.setup_team()
        fake = self._fake("10001", "alice")
        sends = []

        def fake_send(client, receiver, msg_type, content):
            sends.append((msg_type, content["bvid"]))
            return {"msg_key": f"k{len(sends)}"}

        with mock.patch("bili_muse.ops_im.lookup_user", return_value={"uid": 999999, "name": "路人", "face": None}), \
                mock.patch("bili_muse.ops_im.fetch_video", side_effect=lambda client, bvid: dict(VIDEOS[bvid])), \
                mock.patch("bili_muse.ops_im.send_im", side_effect=fake_send), \
                mock.patch("bili_muse.ops_push.BiliClient", return_value=fake), \
                mock.patch("time.sleep") as m_sleep:
            res = ops_push.push_videos(BV1, "999999", "dm", yes=True)
        self.assertEqual(sends, [(ops_im.MSG_TYPE_SHARE_VIDEO, BV1)])
        self.assertFalse(res["result"]["text_sent"])
        self.assertIsNone(res["result"]["text_msg_key"])
        self.assertEqual(res["result"]["msg_keys"], ["k1"])
        self.assertEqual(res["result"]["target"]["uid"], 999999)
        self.assertEqual(res["result"]["total_videos"], 1)
        self.assertEqual(m_sleep.call_args_list, [])
        self.assertTrue(fake.closed)
        _no_secrets(self, res)

    def test_dm_sender_selection_from_env_and_fallback_to_active(self):
        self.setup_team()
        # 1) 显式 --from 优先于默认 muse 与 active
        res, fake, m_lookup, _ = self._dry_dm("10003", "carol", from_account="carol")
        self.assertEqual(res["preview"]["sender"]["id"], "10003")
        self.assertEqual(m_lookup.call_args[0][0].cookies["DedeUserID"], "10003")
        self.assertTrue(fake.closed)

        # 2) BILI_MUSE_ACCOUNT 覆盖默认（即使存在唯一 muse 标签账号）
        os.environ["BILI_MUSE_ACCOUNT"] = "10003"
        try:
            res, fake, _, _ = self._dry_dm("10003", "carol", to="bob")
        finally:
            os.environ.pop("BILI_MUSE_ACCOUNT", None)
        self.assertEqual(res["preview"]["sender"]["id"], "10003")

        # 3) 多个 muse 账号时回退到 active（Bob 10002）
        config.add_account_tags("10003", "muse")
        res, fake, _, _ = self._dry_dm("10002", "bob", to="carol", target_uid=10003, target_name="Carol")
        self.assertEqual(res["preview"]["sender"]["id"], "10002")

        # 4) 没有 muse 标签时回退到 active
        config.remove_account_tags("10001", "muse")
        config.remove_account_tags("10003", "muse")
        res, fake, _, _ = self._dry_dm("10002", "bob", to="alice", target_uid=10001, target_name="Alice")
        self.assertEqual(res["preview"]["sender"]["id"], "10002")

    def test_dm_partial_failure_preserves_type_and_lists_succeeded(self):
        self.setup_team()
        fake = self._fake("10001", "alice")
        calls = []

        def fake_send(client, receiver, msg_type, content):
            calls.append((msg_type, content))
            if len(calls) == 3:
                raise ApiError("B 站接口返回错误（12025：发送过于频繁）", code=12025)
            return {"msg_key": f"k{len(calls)}"}

        with mock.patch("bili_muse.ops_im.lookup_user", return_value={"uid": 10002, "name": "Bob", "face": None}), \
                mock.patch("bili_muse.ops_im.fetch_video", side_effect=lambda client, bvid: dict(VIDEOS[bvid])), \
                mock.patch("bili_muse.ops_im.send_im", side_effect=fake_send), \
                mock.patch("bili_muse.ops_push.BiliClient", return_value=fake), \
                mock.patch("time.sleep") as m_sleep:
            with self.assertRaises(ApiError) as ctx:
                ops_push.push_videos([BV1, BV2], "bob", "dm", text="今晚看", yes=True)
        exc = ctx.exception
        self.assertEqual(exc.code, 12025)
        self.assertIn("发送过于频繁", exc.message)
        self.assertIn("推送视频私信已成功 2 项", exc.message)
        self.assertIn("文字私信", exc.message)
        self.assertIn(f"《测试视频一》（{BV1}）", exc.message)
        self.assertIn(f"失败在：《测试视频二》（{BV2}）", exc.message)
        self.assertIn("不要重发已成功的项", exc.message)
        self.assertTrue(exc.hint.startswith("先核对账号里的实际状态"))
        self.assertEqual(exc.detail["succeeded"], ["文字私信", f"《测试视频一》（{BV1}）"])
        self.assertEqual(exc.detail["failed"], f"《测试视频二》（{BV2}）")
        detail_text = exc.to_dict()["error"]["detail"]
        self.assertIn("succeeded", detail_text)
        self.assertIn("文字私信", detail_text)
        self.assertIn(f"《测试视频一》（{BV1}）", detail_text)
        self.assertEqual(len(calls), 3)  # 不重试、不重发
        self.assertEqual(m_sleep.call_args_list, [mock.call(1.0), mock.call(1.0)])
        self.assertTrue(fake.closed)

    def test_dm_failure_on_first_item_is_not_wrapped(self):
        self.setup_team()
        fake = self._fake("10001", "alice")
        send = mock.Mock(side_effect=RiskControlError("触发 B 站风控/限流（-352：x）", code=-352))
        with mock.patch("bili_muse.ops_im.lookup_user", return_value={"uid": 10002, "name": "Bob", "face": None}), \
                mock.patch("bili_muse.ops_im.fetch_video", side_effect=lambda client, bvid: dict(VIDEOS[bvid])), \
                mock.patch("bili_muse.ops_im.send_im", send), \
                mock.patch("bili_muse.ops_push.BiliClient", return_value=fake), \
                mock.patch("time.sleep"):
            with self.assertRaises(RiskControlError) as ctx:
                ops_push.push_videos([BV1], "bob", "dm", yes=True)
        self.assertEqual(ctx.exception.message, "触发 B 站风控/限流（-352：x）")
        self.assertNotIn("已成功", ctx.exception.message)
        self.assertIsNone(ctx.exception.detail)
        self.assertEqual(send.call_count, 1)
        self.assertTrue(fake.closed)

    def test_push_validation_errors(self):
        self.setup_team()
        with self.assertRaises(InputError):
            ops_push.push_videos([], "bob")
        with self.assertRaises(InputError):
            ops_push.push_videos([BV1], "  ")
        with self.assertRaises(InputError):
            ops_push.push_videos([BV1], "nobody")
        with self.assertRaises(InputError) as ctx:
            ops_push.push_videos([BV1], "user")  # Bob 和 Carol 重名标签
        self.assertIn("10002", ctx.exception.message)
        self.assertIn("10003", ctx.exception.message)
        with self.assertRaises(InputError):
            ops_push.push_videos([BV1], "bob", "telepathy")
        with self.assertRaises(InputError):
            ops_push.push_videos([f"BV{i:010d}" for i in range(21)], "bob")
        with self.assertRaises(InputError) as ctx:
            ops_push.push_videos([BV1], "bob", "dm", folder="学习")
        self.assertIn("--via favorite", ctx.exception.message)
        with self.assertRaises(InputError):
            ops_push.push_videos([BV1], "bob", "favorite", folder="学习", text="hi")
        with self.assertRaises(InputError):
            ops_push.push_videos([BV1], "bob", "favorite")
        with self.assertRaises(InputError):
            ops_push.push_videos([BV1], "bob", "favorite", folder="学习", from_account="alice")
        with self.assertRaises(InputError) as ctx:
            ops_push.push_videos([BV1], "999999", "favorite", folder="学习")
        self.assertIn("本机登录", ctx.exception.message)
        with self.assertRaises(InputError):
            ops_push.push_videos([BV1], "bob", "watch-later", intro="x")
        with self.assertRaises(InputError) as ctx:
            ops_push.push_videos([BV1], "999999", "watch-later")
        self.assertIn("本机登录", ctx.exception.message)
        # 无凭据：纯 UID 私信目标可解析，但发送账号未登录 → AuthError
        config.clear_all_creds()
        with self.assertRaises(AuthError):
            ops_push.push_videos([BV1], "999999", "dm")


class TestPushFavoriteAndWatchLater(Base):
    def _fake(self, data, forms=None, mid="10003", tag="carol"):
        return FakeClient(cookies=_cookies(mid, tag), data_handler=data, request_handler=forms)

    def test_favorite_dry_run_new_folder(self):
        self.setup_team()  # active Bob；目标 Carol 10003
        data = _ApiData(folders=[], card_name="Carol")
        fake = self._fake(data)
        forms = _ApiForms()
        fake.request_handler = forms
        with mock.patch("bili_muse.ops_push.BiliClient", return_value=fake) as m_cls:
            res = ops_push.push_videos(
                [BV1, BV2], "carol", "favorite", folder="学习计划", intro="每周学习", private=True,
            )
        self.assertEqual(res["action"], "push_videos")
        self.assertTrue(res["dry_run"])
        self.assertEqual(res["site"], "cn")
        self.assertEqual(res["account"]["id"], "10003")  # 使用目标账号自己的凭据
        preview = res["preview"]
        self.assertEqual(preview["via"], "favorite")
        self.assertEqual(preview["owner"]["id"], "10003")
        self.assertEqual(preview["target"], {"uid": 10003, "name": "Carol", "face": "http://face"})
        self.assertEqual(preview["folder"], {
            "id": None, "title": "学习计划", "intro": "每周学习", "media_count": 0, "private": True,
        })
        self.assertFalse(preview["folder_exists"])
        self.assertTrue(preview["will_create_folder"])
        self.assertEqual([v["bvid"] for v in preview["videos"]], [BV1, BV2])
        self.assertIn("创建收藏夹《学习计划》（私有）", preview["summary"])
        self.assertIn("加入 2 个视频", preview["summary"])
        self.assertEqual(forms.calls, [])  # 预演不发任何 POST
        self.assertEqual(m_cls.call_args[0][0]["DedeUserID"], "10003")
        self.assertEqual(m_cls.call_args.kwargs["site"], "cn")
        self.assertTrue(any(url == ops_fav.LIST_URL and params.get("up_mid") == 10003 for _, url, params in data.calls))
        self.assertTrue(fake.closed)
        _no_secrets(self, res)

    def test_favorite_dry_run_existing_folder_is_reused(self):
        self.setup_team()
        data = _ApiData(folders=[{"id": 880, "title": "学习计划", "intro": "旧简介", "media_count": 5, "attr": 0}], card_name="Carol")
        forms = _ApiForms()
        fake = self._fake(data, forms)
        with mock.patch("bili_muse.ops_push.BiliClient", return_value=fake):
            res = ops_push.push_videos([BV1], "carol", "favorite", folder="学习计划")
        preview = res["preview"]
        self.assertEqual(preview["folder"], {
            "id": 880, "title": "学习计划", "intro": "旧简介", "media_count": 5, "private": False,
        })
        self.assertTrue(preview["folder_exists"])
        self.assertFalse(preview["will_create_folder"])
        self.assertIn("把 1 个视频加入账号 Carol（UID 10003）的收藏夹《学习计划》（ID 880）", preview["summary"])
        self.assertNotIn("创建", preview["summary"])
        self.assertEqual(forms.calls, [])
        self.assertTrue(fake.closed)

    def test_favorite_execute_creates_folder_and_adds_videos(self):
        self.setup_team()
        data = _ApiData(folders=[], card_name="Carol")
        forms = _ApiForms(folder_id=555)
        fake = self._fake(data, forms)
        with mock.patch("bili_muse.ops_push.BiliClient", return_value=fake), \
                mock.patch("time.sleep") as m_sleep:
            res = ops_push.push_videos(
                [BV1, BV2], "carol", "favorite", folder="学习计划", intro="每周学习", private=True, yes=True,
            )
        self.assertFalse(res["dry_run"])
        self.assertTrue(res["executed"])
        self.assertEqual(res["site"], "cn")
        self.assertEqual(res["account"]["id"], "10003")
        result = res["result"]
        self.assertEqual(result["via"], "favorite")
        self.assertEqual(result["owner"]["id"], "10003")
        self.assertEqual(result["target"]["uid"], 10003)
        self.assertEqual(result["folder"], {
            "id": 555, "title": "学习计划", "intro": "每周学习", "media_count": 0, "private": True,
        })
        self.assertTrue(result["folder_created"])
        self.assertEqual(result["total_videos"], 2)
        self.assertEqual(result["succeeded_videos"], 2)
        self.assertEqual([v["status"] for v in result["videos"]], ["added", "added"])
        self.assertEqual(forms.urls(), [ops_fav.ADD_FOLDER_URL, ops_fav.DEAL_URL, ops_fav.DEAL_URL])
        self.assertEqual(forms.calls[0][2], {
            "title": "学习计划", "intro": "每周学习", "privacy": 1, "cover": "", "csrf": "csrf-carol-10003",
        })
        self.assertEqual(forms.calls[1][2], {
            "rid": 170001, "type": 2, "add_media_ids": "555", "del_media_ids": "", "csrf": "csrf-carol-10003",
        })
        self.assertEqual(forms.calls[2][2]["rid"], 170002)
        self.assertEqual(m_sleep.call_args_list, [mock.call(1.0)])
        self.assertTrue(fake.closed)
        _no_secrets(self, res)

    def test_favorite_execute_reuses_existing_folder_by_id(self):
        self.setup_team()
        data = _ApiData(folders=[{"id": 880, "title": "学习计划", "intro": "旧", "media_count": 5, "attr": 0}], card_name="Carol")
        forms = _ApiForms()
        fake = self._fake(data, forms)
        with mock.patch("bili_muse.ops_push.BiliClient", return_value=fake), \
                mock.patch("time.sleep"):
            res = ops_push.push_videos(
                [BV1, BV2], "carol", "favorite", folder="学习计划", folder_id="880", yes=True,
            )
        result = res["result"]
        self.assertFalse(result["folder_created"])
        self.assertEqual(result["folder"]["id"], 880)
        self.assertEqual(result["succeeded_videos"], 2)
        self.assertEqual(forms.urls(), [ops_fav.DEAL_URL, ops_fav.DEAL_URL])
        self.assertEqual(forms.calls[0][2]["add_media_ids"], "880")
        self.assertEqual(forms.calls[1][2]["add_media_ids"], "880")
        self.assertTrue(fake.closed)

    def test_favorite_partial_failure_keeps_created_folder(self):
        self.setup_team()

        def fail_second_deal(url, form, idx):
            if url == ops_fav.DEAL_URL and form.get("rid") == 170002:
                return {"code": -404, "message": "啥都木有"}
            return None

        data = _ApiData(folders=[], card_name="Carol")
        forms = _ApiForms(folder_id=555, fail=fail_second_deal)
        fake = self._fake(data, forms)
        with mock.patch("bili_muse.ops_push.BiliClient", return_value=fake), \
                mock.patch("time.sleep") as m_sleep:
            with self.assertRaises(ApiError) as ctx:
                ops_push.push_videos([BV1, BV2], "carol", "favorite", folder="学习计划", yes=True)
        exc = ctx.exception
        self.assertEqual(exc.code, -404)
        self.assertIn("推送视频到收藏夹已成功 2 项", exc.message)
        self.assertIn("创建收藏夹《学习计划》（ID 555）", exc.message)
        self.assertIn(f"《测试视频一》（{BV1}）", exc.message)
        self.assertIn(f"失败在：《测试视频二》（{BV2}）", exc.message)
        self.assertIn("不要重发已成功的项", exc.message)
        self.assertEqual(exc.detail["succeeded"], ["创建收藏夹《学习计划》（ID 555）", f"《测试视频一》（{BV1}）"])
        self.assertEqual(forms.urls(), [ops_fav.ADD_FOLDER_URL, ops_fav.DEAL_URL, ops_fav.DEAL_URL])
        self.assertEqual(m_sleep.call_args_list, [mock.call(1.0)])
        self.assertTrue(fake.closed)

    def test_watch_later_dry_run_execute_and_partial_failure(self):
        self.setup_team()
        data = _ApiData(card_name="Carol")
        forms = _ApiForms()
        fake = self._fake(data, forms)
        with mock.patch("bili_muse.ops_push.BiliClient", return_value=fake) as m_cls:
            res = ops_push.push_videos([BV1, BV2], "carol", "watch-later")
        self.assertTrue(res["dry_run"])
        self.assertEqual(res["site"], "cn")
        self.assertEqual(res["account"]["id"], "10003")
        preview = res["preview"]
        self.assertEqual(preview["via"], "watch-later")
        self.assertEqual(preview["owner"]["id"], "10003")
        self.assertEqual(preview["target"], {"uid": 10003, "name": "Carol", "face": "http://face"})
        self.assertEqual([v["bvid"] for v in preview["videos"]], [BV1, BV2])
        self.assertIn("加入账号 Carol（UID 10003）的稍后观看", preview["summary"])
        self.assertEqual(forms.calls, [])
        self.assertEqual(m_cls.call_args[0][0]["DedeUserID"], "10003")
        self.assertTrue(fake.closed)
        _no_secrets(self, res)

        data2 = _ApiData(card_name="Carol")
        forms2 = _ApiForms()
        fake2 = self._fake(data2, forms2)
        with mock.patch("bili_muse.ops_push.BiliClient", return_value=fake2), \
                mock.patch("time.sleep") as m_sleep:
            res = ops_push.push_videos(f"{BV1},{BV2}", "10003", "watch-later", yes=True)
        self.assertTrue(res["executed"])
        result = res["result"]
        self.assertEqual(result["via"], "watch-later")
        self.assertEqual(result["owner"]["id"], "10003")
        self.assertEqual(result["total_videos"], 2)
        self.assertEqual(result["succeeded_videos"], 2)
        self.assertEqual([v["status"] for v in result["videos"]], ["added", "added"])
        self.assertEqual(forms2.urls(), [ops_toview.ADD_URL, ops_toview.ADD_URL])
        self.assertEqual(forms2.calls[0][2], {"aid": 170001, "csrf": "csrf-carol-10003", "viewed": "false"})
        self.assertEqual(forms2.calls[1][2]["aid"], 170002)
        self.assertEqual(m_sleep.call_args_list, [mock.call(1.0)])
        self.assertTrue(fake2.closed)
        _no_secrets(self, res)

        def fail_second(url, form, idx):
            if url == ops_toview.ADD_URL and form.get("aid") == 170002:
                return {"code": -352, "message": "风控校验"}
            return None

        data3 = _ApiData(card_name="Carol")
        forms3 = _ApiForms(fail=fail_second)
        fake3 = self._fake(data3, forms3)
        with mock.patch("bili_muse.ops_push.BiliClient", return_value=fake3), \
                mock.patch("time.sleep"):
            with self.assertRaises(RiskControlError) as ctx:
                ops_push.push_videos([BV1, BV2], "carol", "watch-later", yes=True)
        exc = ctx.exception
        self.assertEqual(exc.code, -352)
        self.assertIn("推送视频到稍后观看已成功 1 项", exc.message)
        self.assertIn(f"失败在：《测试视频二》（{BV2}）", exc.message)
        self.assertIn("不要重发已成功的项", exc.message)
        self.assertEqual(exc.detail["succeeded"], [f"《测试视频一》（{BV1}）"])
        self.assertEqual(forms3.urls(), [ops_toview.ADD_URL, ops_toview.ADD_URL])
        self.assertTrue(fake3.closed)

    def test_favorite_target_account_must_be_logged_in(self):
        self.setup_team()
        # Bob 的本机凭据缺少 bili_jct → require_creds 报 AuthError
        store = config.load_accounts_store()
        bob = store["accounts"]["10002"]
        bob["cookies"].pop("bili_jct")
        (config.home_dir() / "accounts.json").write_text(json.dumps(store, ensure_ascii=False), encoding="utf-8")
        with self.assertRaises(AuthError):
            ops_push.push_videos([BV1], "bob", "watch-later")
        with self.assertRaises(AuthError):
            ops_push.push_videos([BV1], "bob", "favorite", folder="学习")


def _run_cli(argv):
    buf = io.StringIO()
    with redirect_stdout(buf):
        code = cli.main(argv)
    text = buf.getvalue()
    return code, json.loads(text), text


class TestCliNewCommands(Base):
    def test_accounts_and_logout_local_commands(self):
        self.setup_team()
        code, out, _ = _run_cli(["accounts", "list"])
        self.assertEqual(code, 0)
        self.assertEqual(out["action"], "accounts_list")
        self.assertEqual(out["count"], 3)
        self.assertEqual(out["active"], "10002")

        code, out, _ = _run_cli(["accounts", "use", "alice"])
        self.assertEqual(code, 0)
        self.assertEqual(out["active"], "10001")
        self.assertEqual(config.load_accounts_store()["active"], "10001")

        code, out, _ = _run_cli(["accounts", "tag", "alice", "--add", "学习,self", "--remove", "muse"])
        self.assertEqual(code, 0)
        self.assertEqual(out["tags"], ["学习", "self"])
        code, out, _ = _run_cli(["accounts", "tag", "10001", "--set", ""])
        self.assertEqual(code, 0)
        self.assertEqual(out["tags"], [])

        code, out, text = _run_cli(["accounts", "use", "ghost"])
        self.assertEqual(code, 2)
        self.assertFalse(out["ok"])
        self.assertEqual(out["error"]["type"], "input")
        self.assertEqual(text.count("\n{"), 0)

        code, out, _ = _run_cli(["accounts", "tag", "alice"])
        self.assertEqual(code, 2)
        self.assertEqual(out["error"]["type"], "input")

        code, out, _ = _run_cli(["accounts", "remove", "carol"])
        self.assertEqual(code, 0)
        self.assertEqual(out["remaining"], 2)

        code, out, _ = _run_cli(["logout", "--account", "bob"])
        self.assertEqual(code, 0)
        self.assertEqual(out["account"]["id"], "10002")
        self.assertEqual(out["remaining"], 1)
        self.assertEqual(out["active"], "10001")

        code, out, _ = _run_cli(["logout", "--all"])
        self.assertEqual(code, 0)
        self.assertTrue(out["all"])
        self.assertEqual(out["removed_count"], 1)
        self.assertEqual(config.load_accounts_store()["accounts"], {})

    def test_login_qr_and_cookie_extras_forwarded(self):
        fake_qr = {"ok": True, "action": "login_qr"}
        with mock.patch("bili_muse.auth.qr_generate", return_value=fake_qr) as m:
            code, out, _ = _run_cli([
                "login", "qr", "--site", "intl", "--tag", "muse,自用", "--tag", "学习",
                "--note", "我的号", "--use",
            ])
        self.assertEqual(code, 0)
        m.assert_called_once_with("intl", tags=["muse", "自用", "学习"], note="我的号", activate=True)
        with mock.patch("bili_muse.auth.qr_generate", return_value=fake_qr) as m:
            code, _, _ = _run_cli(["login", "qr", "--site", "intl"])
        self.assertEqual(code, 0)
        m.assert_called_once_with("intl")

        raw = '{"SESSDATA":"s","bili_jct":"j","DedeUserID":"10002"}'
        fake_cookie = {"ok": True, "action": "login_cookie"}
        with mock.patch("bili_muse.cli._read_stdin_text", return_value=raw), \
                mock.patch("bili_muse.auth.login_cookie", return_value=fake_cookie) as m:
            code, _, _ = _run_cli([
                "login", "cookie", "--site", "intl", "--tag", "user", "--note", "用户号", "--use",
            ])
        self.assertEqual(code, 0)
        m.assert_called_once_with(raw, site="intl", tags=["user"], note="用户号", activate=True)
        with mock.patch("bili_muse.cli._read_stdin_text", return_value=raw), \
                mock.patch("bili_muse.auth.login_cookie", return_value=fake_cookie) as m:
            code, _, _ = _run_cli(["login", "cookie"])
        self.assertEqual(code, 0)
        m.assert_called_once_with(raw, site=None)

    def test_read_commands_dispatch(self):
        with mock.patch("bili_muse.ops_history.get_history", return_value={"ok": True}) as m:
            code, _, _ = _run_cli(["history", "--limit", "5", "--type", "all", "--account", "bob"])
        self.assertEqual(code, 0)
        m.assert_called_once_with(limit=5, history_type="all", account="bob")
        with mock.patch("bili_muse.ops_history.get_history", return_value={"ok": True}) as m:
            code, _, _ = _run_cli(["history"])
        self.assertEqual(code, 0)
        m.assert_called_once_with(limit=30, history_type="archive", account=None)

        with mock.patch("bili_muse.ops_fav.list_favorites", return_value={"ok": True}) as m:
            code, _, _ = _run_cli(["favorites", "list", "--account", "carol"])
        self.assertEqual(code, 0)
        m.assert_called_once_with(account="carol")
        with mock.patch("bili_muse.ops_toview.list_watch_later", return_value={"ok": True}) as m:
            code, _, _ = _run_cli(["watch-later", "list"])
        self.assertEqual(code, 0)
        m.assert_called_once_with(account=None)
        with mock.patch("bili_muse.auth.whoami", return_value={"ok": True}) as m:
            code, _, _ = _run_cli(["whoami", "--account", "muse"])
        self.assertEqual(code, 0)
        m.assert_called_once_with(account="muse")
        with mock.patch("bili_muse.auth.logout", return_value={"ok": True}) as m:
            code, _, _ = _run_cli(["logout", "--account", "bob"])
        self.assertEqual(code, 0)
        m.assert_called_once_with(account="bob", all=False)
        with mock.patch("bili_muse.auth.logout", return_value={"ok": True}) as m:
            code, _, _ = _run_cli(["logout", "--all"])
        self.assertEqual(code, 0)
        m.assert_called_once_with(account=None, all=True)

    def test_write_commands_dispatch(self):
        with mock.patch("bili_muse.ops_fav.create_favorite", return_value={"ok": True}) as m:
            code, _, _ = _run_cli([
                "favorites", "create", "--title", "T", "--intro", "I", "--private", "--yes", "--account", "carol",
            ])
        self.assertEqual(code, 0)
        m.assert_called_once_with("T", "I", private=True, yes=True, account="carol")
        with mock.patch("bili_muse.ops_fav.add_favorites", return_value={"ok": True}) as m:
            code, _, _ = _run_cli([
                "favorites", "add", "--bvid", BV1, "--bvid", f"{BV2},{BV3}",
                "--folder", "学习", "--yes", "--account", "carol",
            ])
        self.assertEqual(code, 0)
        m.assert_called_once_with([BV1, f"{BV2},{BV3}"], folder="学习", folder_id=None, yes=True, account="carol")
        with mock.patch("bili_muse.ops_fav.remove_favorites", return_value={"ok": True}) as m:
            code, _, _ = _run_cli(["favorites", "remove", "--bvid", BV1, "--folder-id", "880", "--yes"])
        self.assertEqual(code, 0)
        m.assert_called_once_with([BV1], folder=None, folder_id="880", yes=True, account=None)
        with mock.patch("bili_muse.ops_toview.add_watch_later", return_value={"ok": True}) as m:
            code, _, _ = _run_cli(["watch-later", "add", "--bvid", f"{BV1},{BV2}", "--account", "bob"])
        self.assertEqual(code, 0)
        m.assert_called_once_with([f"{BV1},{BV2}"], yes=False, account="bob")
        with mock.patch("bili_muse.ops_toview.remove_watch_later", return_value={"ok": True}) as m:
            code, _, _ = _run_cli(["watch-later", "remove", "--bvid", BV1, "--yes", "--account", "bob"])
        self.assertEqual(code, 0)
        m.assert_called_once_with([BV1], yes=True, account="bob")

        with mock.patch("bili_muse.ops_push.push_videos", return_value={"ok": True}) as m:
            code, _, _ = _run_cli([
                "push-videos", "--to", "bob", "--bvid", BV1, "--bvid", f"{BV2},{BV3}", "--via", "dm",
                "--from", "alice", "--text", "hi", "--card-note", "note", "--yes",
            ])
        self.assertEqual(code, 0)
        m.assert_called_once_with(
            [BV1, f"{BV2},{BV3}"], "bob", "dm", from_account="alice", text="hi", card_note="note",
            folder=None, folder_id=None, intro=None, private=False, yes=True,
        )
        with mock.patch("bili_muse.ops_push.push_videos", return_value={"ok": True}) as m:
            code, _, _ = _run_cli([
                "recommend", "--to", "carol", "--bvid", BV1, "--via", "favorite",
                "--folder", "学习计划", "--intro", "每周", "--private",
            ])
        self.assertEqual(code, 0)
        m.assert_called_once_with(
            [BV1], "carol", "favorite", from_account=None, text=None, card_note=None,
            folder="学习计划", folder_id=None, intro="每周", private=True, yes=False,
        )
        with mock.patch("bili_muse.ops_push.push_videos", return_value={"ok": True}) as m:
            code, _, _ = _run_cli(["recommend", "--to", "bob", "--bvid", BV1, "--via", "watch-later", "--yes"])
        self.assertEqual(code, 0)
        self.assertEqual(m.call_args[0][2], "watch-later")
        self.assertTrue(m.call_args[1]["yes"])

    def test_old_commands_accept_account_option(self):
        with mock.patch("bili_muse.ops_im.send_dm", return_value={"ok": True}) as m:
            code, _, _ = _run_cli(["send-dm", "--to", "10002", "--text", "hi", "--account", "alice"])
        self.assertEqual(code, 0)
        m.assert_called_once_with("10002", "hi", yes=False, account="alice")
        with mock.patch("bili_muse.ops_im.share_video", return_value={"ok": True}) as m:
            code, _, _ = _run_cli([
                "share-video", "--bvid", BV1, "--to", "10002", "--text", "note", "--account", "alice", "--yes",
            ])
        self.assertEqual(code, 0)
        m.assert_called_once_with(BV1, "10002", "note", yes=True, account="alice")
        with mock.patch("bili_muse.ops_comment.reply_comment", return_value={"ok": True}) as m:
            code, _, _ = _run_cli(["reply-comment", "--bvid", BV1, "--text", "c", "--account", "alice"])
        self.assertEqual(code, 0)
        m.assert_called_once_with(BV1, "c", parent=None, root=None, yes=False, account="alice")
        with mock.patch("bili_muse.ops_video.upload_video", return_value={"ok": True}) as m:
            code, _, _ = _run_cli([
                "upload-video", "--file", "v.mp4", "--title", "t", "--cover", "c.jpg",
                "--tid", "160", "--tags", "a,b", "--account", "muse",
            ])
        self.assertEqual(code, 0)
        m.assert_called_once_with(
            "v.mp4", "t", "c.jpg", "160", "a,b", desc="", page_title=None, reprint_source=None,
            no_reprint=False, yes=False, account="muse",
        )

    def test_cli_errors_are_single_json(self):
        code, out, _ = _run_cli(["push-videos", "--to", "bob"])
        self.assertEqual(code, 2)
        self.assertEqual(out["error"]["type"], "input")
        self.assertFalse(out["ok"])

        self.setup_team()
        code, out, text = _run_cli(["recommend", "--bvid", BV1, "--to", "user", "--via", "dm"])
        self.assertEqual(code, 2)
        self.assertEqual(out["error"]["type"], "input")
        self.assertIn("10002", out["error"]["message"])
        self.assertIn("10003", out["error"]["message"])
        self.assertTrue(text.lstrip().startswith("{"))

        code, out, _ = _run_cli(["push-videos", "--to", "bob", "--bvid", "not-a-bv"])
        self.assertEqual(code, 2)
        self.assertIn("BV", out["error"]["message"])


class TestMcpNewTools(Base):
    EXPECTED = {
        "whoami", "login_qr_start", "login_qr_poll",
        "login_captcha", "login_password", "login_sms_send", "login_sms_verify",
        "accounts_list", "accounts_use", "accounts_tag", "accounts_remove", "logout",
        "history",
        "favorites_list", "favorites_create", "favorites_add", "favorites_remove",
        "watch_later_list", "watch_later_add", "watch_later_remove",
        "push_videos", "watch_video",
        "im_sessions", "im_messages", "im_send_image", "im_revoke",
        "send_dm", "share_video", "reply_comment", "upload_video",
    }

    def test_tool_schemas_complete_and_backwards_compatible(self):
        names = [t["name"] for t in mcp_server.TOOLS]
        self.assertEqual(len(names), len(set(names)))
        self.assertEqual(set(names), self.EXPECTED)
        by_name = {t["name"]: t for t in mcp_server.TOOLS}
        confirmed_tools = set()
        for name, tool in by_name.items():
            schema = tool["inputSchema"]
            self.assertEqual(schema.get("type"), "object", name)
            self.assertIs(schema.get("additionalProperties"), False, name)
            self.assertTrue(tool.get("description"), name)
            props = schema.get("properties") or {}
            if "confirmed" in props:
                confirmed_tools.add(name)
                self.assertIs(props["confirmed"]["default"], False, name)
        self.assertEqual(confirmed_tools, {
            "favorites_create", "favorites_add", "favorites_remove",
            "watch_later_add", "watch_later_remove", "push_videos",
            "im_send_image", "im_revoke",
            "send_dm", "share_video", "reply_comment", "upload_video",
            "login_sms_send",
        })
        for old in ("whoami", "send_dm", "share_video", "reply_comment", "upload_video"):
            self.assertIn("account", by_name[old]["inputSchema"]["properties"], old)
        qr_props = by_name["login_qr_start"]["inputSchema"]["properties"]
        for key in ("site", "tags", "tag", "note", "use"):
            self.assertIn(key, qr_props)
        push_props = by_name["push_videos"]["inputSchema"]["properties"]
        for key in ("to", "bvids", "bvid", "via", "from_account", "from", "text", "card_note",
                    "folder", "folder_id", "intro", "private", "confirmed"):
            self.assertIn(key, push_props)
        self.assertEqual(by_name["push_videos"]["inputSchema"]["required"], ["to"])
        self.assertEqual(push_props["via"]["enum"], ["dm", "favorite", "watch-later"])
        self.assertEqual(by_name["history"]["inputSchema"]["properties"]["type"]["enum"],
                         ["archive", "all", "live", "article"])

    def test_call_tool_dispatches_new_tools(self):
        calls = [
            ("accounts_list", {}, "bili_muse.ops_accounts.list_accounts", (), {}),
            ("accounts_use", {"account": "muse"}, "bili_muse.ops_accounts.use_account", ("muse",), {}),
            ("accounts_tag", {"account": "muse", "add": "学习", "remove": "x", "set": "y"},
             "bili_muse.ops_accounts.tag_account", ("muse",), {"add": "学习", "remove": "x", "set_tags": "y"}),
            ("accounts_remove", {"account": "bob"}, "bili_muse.ops_accounts.remove_account", ("bob",), {}),
            ("logout", {"all": True}, "bili_muse.auth.logout", (), {"account": None, "all": True}),
            ("logout", {"account": "bob"}, "bili_muse.auth.logout", (), {"account": "bob", "all": False}),
            ("history", {}, "bili_muse.ops_history.get_history", (),
             {"limit": 30, "history_type": "archive", "account": None}),
            ("history", {"limit": 5, "type": "all", "account": "bob"}, "bili_muse.ops_history.get_history", (),
             {"limit": 5, "history_type": "all", "account": "bob"}),
            ("favorites_list", {"account": "carol"}, "bili_muse.ops_fav.list_favorites", (), {"account": "carol"}),
            ("favorites_create", {"title": "T", "intro": "I", "private": True, "confirmed": True, "account": "carol"},
             "bili_muse.ops_fav.create_favorite", ("T",), {"intro": "I", "private": True, "yes": True, "account": "carol"}),
            ("favorites_create", {"title": "T"}, "bili_muse.ops_fav.create_favorite", ("T",),
             {"intro": "", "private": False, "yes": False, "account": None}),
            ("favorites_add", {"bvids": [BV1, BV2], "folder": "学习", "confirmed": True, "account": "carol"},
             "bili_muse.ops_fav.add_favorites", ([BV1, BV2],),
             {"folder": "学习", "folder_id": None, "yes": True, "account": "carol"}),
            ("favorites_remove", {"bvid": BV1, "folder_id": "880", "account": "carol"},
             "bili_muse.ops_fav.remove_favorites", (BV1,),
             {"folder": None, "folder_id": "880", "yes": False, "account": "carol"}),
            ("watch_later_list", {"account": "bob"}, "bili_muse.ops_toview.list_watch_later", (), {"account": "bob"}),
            ("watch_later_add", {"bvid": f"{BV1},{BV2}", "confirmed": True, "account": "bob"},
             "bili_muse.ops_toview.add_watch_later", (f"{BV1},{BV2}",), {"yes": True, "account": "bob"}),
            ("watch_later_remove", {"bvids": [BV1], "account": "bob"},
             "bili_muse.ops_toview.remove_watch_later", ([BV1],), {"yes": False, "account": "bob"}),
            ("push_videos", {"to": "bob", "bvid": BV1, "via": "favorite", "from": "alice", "folder": "F",
                             "folder_id": "9", "intro": "I", "private": True, "confirmed": True},
             "bili_muse.ops_push.push_videos", (BV1, "bob", "favorite"),
             {"from_account": "alice", "text": None, "card_note": None, "folder": "F", "folder_id": "9",
              "intro": "I", "private": True, "yes": True}),
            ("push_videos", {"to": "bob", "bvids": [BV1, BV2]}, "bili_muse.ops_push.push_videos",
             ([BV1, BV2], "bob", "dm"),
             {"from_account": None, "text": None, "card_note": None, "folder": None, "folder_id": None,
              "intro": None, "private": False, "yes": False}),
            ("whoami", {"account": "muse"}, "bili_muse.auth.whoami", (), {"account": "muse"}),
            ("send_dm", {"to": "10002", "text": "hi", "account": "alice", "confirmed": True},
             "bili_muse.ops_im.send_dm", ("10002", "hi"), {"yes": True, "account": "alice"}),
            ("share_video", {"bvid": BV1, "to": "10002", "text": "n", "account": "muse"},
             "bili_muse.ops_im.share_video", (BV1, "10002", "n"), {"yes": False, "account": "muse"}),
            ("reply_comment", {"bvid": BV1, "text": "c", "parent": "1", "root": "2", "account": "muse"},
             "bili_muse.ops_comment.reply_comment", (BV1, "c"),
             {"parent": "1", "root": "2", "yes": False, "account": "muse"}),
            ("upload_video", {"file": "v.mp4", "title": "t", "cover": "c.jpg", "tid": "160", "tags": "a,b",
                              "desc": "d", "page_title": "p", "reprint_source": "r", "no_reprint": True,
                              "account": "muse", "confirmed": True},
             "bili_muse.ops_video.upload_video", ("v.mp4", "t", "c.jpg", "160", "a,b"),
             {"desc": "d", "page_title": "p", "reprint_source": "r", "no_reprint": True, "yes": True,
              "account": "muse"}),
        ]
        for tool, args, target, pos, kw in calls:
            with self.subTest(tool=tool, args=args):
                with mock.patch(target, return_value={"ok": True}) as m:
                    self.assertEqual(mcp_server.call_tool(tool, args), {"ok": True})
                m.assert_called_once_with(*pos, **kw)

    def test_login_qr_start_extras_forwarded_but_old_call_unchanged(self):
        with mock.patch("bili_muse.auth.qr_generate", return_value={"ok": True}) as m:
            mcp_server.call_tool("login_qr_start", {"site": "intl"})
        m.assert_called_once_with("intl")
        with mock.patch("bili_muse.auth.qr_generate", return_value={"ok": True}) as m:
            mcp_server.call_tool("login_qr_start", {
                "site": "intl", "tags": ["muse", "自用"], "note": "我的号", "use": True,
            })
        m.assert_called_once_with("intl", tags=["muse", "自用"], note="我的号", activate=True)
        with mock.patch("bili_muse.auth.qr_generate", return_value={"ok": True}) as m:
            mcp_server.call_tool("login_qr_start", {"tag": "user, 学习", "note": "n"})
        m.assert_called_once_with("cn", tags=["user", "学习"], note="n")
        with mock.patch("bili_muse.auth.qr_generate", return_value={"ok": True}) as m:
            mcp_server.call_tool("login_qr_start", {"use": True})
        m.assert_called_once_with("cn", activate=True)
        with mock.patch("bili_muse.auth.qr_poll", return_value={"ok": True}) as m:
            mcp_server.call_tool("login_qr_poll", {"wait_seconds": 30})
        m.assert_called_once_with(wait_seconds=30.0)

    def test_handle_message_initialize_list_and_errors(self):
        init = mcp_server.handle_message({
            "jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2024-11-05"},
        })
        self.assertEqual(init["id"], 1)
        self.assertEqual(init["result"]["serverInfo"], {"name": "bili-muse", "version": "0.5.1"})
        self.assertIn("push_videos", init["result"]["instructions"])
        self.assertIn("accounts_list", init["result"]["instructions"])
        self.assertIn("login_password", init["result"]["instructions"])
        self.assertIn("login_captcha", init["result"]["instructions"])
        self.assertIsNone(mcp_server.handle_message({"jsonrpc": "2.0", "method": "notifications/initialized"}))

        listed = mcp_server.handle_message({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        tools = listed["result"]["tools"]
        self.assertEqual({t["name"] for t in tools}, self.EXPECTED)
        self.assertNotIn("sess-", json.dumps(listed, ensure_ascii=False))

        # 未登录时调用 history：工具错误放进 isError 结果里
        resp = mcp_server.handle_message({
            "jsonrpc": "2.0", "id": 3, "method": "tools/call",
            "params": {"name": "history", "arguments": {"limit": 5}},
        })
        self.assertTrue(resp["result"]["isError"])
        payload = json.loads(resp["result"]["content"][0]["text"])
        self.assertEqual(payload["error"]["type"], "auth")

        # 参数错误（缺 bvid）
        resp = mcp_server.handle_message({
            "jsonrpc": "2.0", "id": 4, "method": "tools/call",
            "params": {"name": "push_videos", "arguments": {"to": "bob"}},
        })
        self.assertTrue(resp["result"]["isError"])
        payload = json.loads(resp["result"]["content"][0]["text"])
        self.assertEqual(payload["error"]["type"], "input")

        # 未知工具
        resp = mcp_server.handle_message({
            "jsonrpc": "2.0", "id": 5, "method": "tools/call",
            "params": {"name": "no_such_tool", "arguments": {}},
        })
        self.assertTrue(resp["result"]["isError"])
        payload = json.loads(resp["result"]["content"][0]["text"])
        self.assertEqual(payload["error"]["type"], "input")
        self.assertIn("no_such_tool", payload["error"]["message"])

        # 已登录账号：accounts_list 正常返回且不含 Cookie
        self.setup_team()
        resp = mcp_server.handle_message({
            "jsonrpc": "2.0", "id": 6, "method": "tools/call",
            "params": {"name": "accounts_list", "arguments": {}},
        })
        self.assertFalse(resp["result"]["isError"])
        text = resp["result"]["content"][0]["text"]
        payload = json.loads(text)
        self.assertEqual(payload["count"], 3)
        _no_secrets(self, payload)
        self.assertNotIn("sess-", text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
