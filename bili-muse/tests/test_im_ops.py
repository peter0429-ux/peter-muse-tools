"""0.5.0 私信增强（im sessions / messages / send-image / revoke）与 HTTP 层扩展离线单元测试。

全部离线 mock，不访问网络、不碰真实 ~/.bili-muse。
"""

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

import httpx
from PIL import Image

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from bili_muse import cli, config, mcp_server, ops_im
from bili_muse.errors import InputError, NetworkError, RiskControlError
from bili_muse.http import BiliClient


def _run_cli(argv: list[str]) -> tuple[int, dict, str]:
    buf = io.StringIO()
    with redirect_stdout(buf):
        code = cli.main(argv)
    text = buf.getvalue()
    return code, json.loads(text), text


class ImBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="bili-muse-im-test-")
        self._old_home = os.environ.get("BILI_MUSE_HOME")
        self._old_acct = os.environ.get("BILI_MUSE_ACCOUNT")
        os.environ["BILI_MUSE_HOME"] = self.tmp
        os.environ.pop("BILI_MUSE_ACCOUNT", None)
        config.save_creds(
            {
                "SESSDATA": "sess-me-secret",
                "bili_jct": "jct-me-secret",
                "DedeUserID": "10001",
            },
            profile={"mid": 10001, "uname": "Alice"},
            site="cn",
            activate=True,
        )

    def tearDown(self):
        if self._old_home is None:
            os.environ.pop("BILI_MUSE_HOME", None)
        else:
            os.environ["BILI_MUSE_HOME"] = self._old_home
        if self._old_acct is None:
            os.environ.pop("BILI_MUSE_ACCOUNT", None)
        else:
            os.environ["BILI_MUSE_ACCOUNT"] = self._old_acct
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _make_img(self, name: str = "pic.png", fmt: str = "PNG", size=(320, 240)) -> Path:
        p = Path(self.tmp) / name
        Image.new("RGB", size, (100, 150, 200)).save(p, format=fmt)
        return p


class TestHttpExtensions(ImBase):
    def test_request_passes_files_and_get_bytes_normalizes_errors(self):
        client = BiliClient({"SESSDATA": "s", "bili_jct": "j"})
        try:
            fake_resp = mock.Mock(status_code=200)
            fake_resp.json.return_value = {"code": 0, "data": {"ok": 1}}
            with mock.patch.object(client._http, "request", return_value=fake_resp) as m:
                out = client.request("POST", "https://example.com/up", data={"biz": "im"}, files={"file_up": ("a.png", b"123", "image/png")})
            self.assertEqual(out["code"], 0)
            self.assertEqual(m.call_args.kwargs["files"], {"file_up": ("a.png", b"123", "image/png")})

            raw_resp = mock.Mock(status_code=200, content=b"hello-bytes")
            with mock.patch.object(client._http, "request", return_value=raw_resp):
                self.assertEqual(client.get_bytes("https://example.com/raw"), b"hello-bytes")

            resp_412 = mock.Mock(status_code=412, content=b"")
            with mock.patch.object(client._http, "request", return_value=resp_412):
                with self.assertRaises(RiskControlError):
                    client.get_bytes("https://example.com/raw")

            resp_502 = mock.Mock(status_code=502, content=b"")
            with mock.patch.object(client._http, "request", return_value=resp_502):
                with self.assertRaises(NetworkError):
                    client.get_bytes("https://example.com/raw")

            with mock.patch.object(client._http, "request", side_effect=httpx.ReadTimeout("t")):
                with self.assertRaises(NetworkError):
                    client.get_bytes("https://example.com/raw")
        finally:
            client.close()


class TestImRead(ImBase):
    def test_list_sessions_parses_and_sorts_desc(self):
        payload = {
            "has_more": 1,
            "session_list": [
                {
                    "talker_id": 20002,
                    "session_type": 1,
                    "unread_count": 0,
                    "session_ts": 1000,
                    "max_seqno": 5,
                    "account_info": {"name": "Bob", "pic_url": "//i0.hdslb.com/bob.jpg"},
                    "last_msg": {
                        "msg_key": 9001, "msg_seqno": 5, "msg_type": 1, "msg_status": 0,
                        "sender_uid": 20002, "timestamp": 1000,
                        "content": json.dumps({"content": "早安"}),
                    },
                },
                {
                    "talker_id": 30003,
                    "session_type": 1,
                    "unread_count": 2,
                    "session_ts": 2000,
                    "max_seqno": 9,
                    "account_info": {"name": "Carol"},
                    "last_msg": {
                        "msg_key": 9002, "msg_seqno": 9, "msg_type": 2, "msg_status": 0,
                        "sender_uid": 30003, "timestamp": 2000,
                        "content": json.dumps({"url": "//i0.hdslb.com/img.png", "width": 100, "height": 80}),
                    },
                },
            ],
        }
        with mock.patch("bili_muse.http.BiliClient.data", return_value=payload) as m:
            res = ops_im.list_sessions(limit=10)
        self.assertTrue(res["ok"])
        self.assertEqual(res["action"], "im_sessions")
        self.assertEqual(res["count"], 2)
        self.assertTrue(res["has_more"])
        self.assertEqual(res["sessions"][0]["talker_id"], 30003)
        self.assertEqual(res["sessions"][0]["last_message"]["summary"], "[图片]")
        self.assertEqual(res["sessions"][1]["talker_id"], 20002)
        self.assertEqual(res["sessions"][1]["face"], "https://i0.hdslb.com/bob.jpg")
        self.assertEqual(m.call_args.kwargs["params"]["size"], 10)
        self.assertNotIn("sess-me-secret", json.dumps(res, ensure_ascii=False))

    def test_fetch_messages_decodes_all_types_and_sorts_asc(self):
        payload = {
            "has_more": 0,
            "min_seqno": 1,
            "max_seqno": 6,
            "messages": [
                {
                    "msg_key": 7000000000000000006, "msg_seqno": 6, "timestamp": 106,
                    "sender_uid": 20002, "receiver_id": 10001, "msg_type": 99, "msg_status": 0,
                    "content": "raw-unknown-content",
                },
                {
                    "msg_key": 7000000000000000005, "msg_seqno": 5, "timestamp": 105,
                    "sender_uid": 10001, "receiver_id": 20002, "msg_type": 1, "msg_status": 1,
                    "content": json.dumps({"content": "撤回前文本"}),
                },
                {
                    "msg_key": 7000000000000000004, "msg_seqno": 4, "timestamp": 104,
                    "sender_uid": 10001, "receiver_id": 20002, "msg_type": 5, "msg_status": 0,
                    "content": "7000000000000000001",
                },
                {
                    "msg_key": 7000000000000000003, "msg_seqno": 3, "timestamp": 103,
                    "sender_uid": 20002, "receiver_id": 10001, "msg_type": 7, "msg_status": 0,
                    "content": json.dumps({"id": 80433022, "bvid": "BV1GJ411x7h7", "title": "好视频", "author": "UP"}),
                },
                {
                    "msg_key": 7000000000000000002, "msg_seqno": 2, "timestamp": 102,
                    "sender_uid": 0, "receiver_id": 10001, "msg_type": 10, "msg_status": 0,
                    "content": json.dumps({"title": "系统", "text": "提醒"}),
                },
                {
                    "msg_key": 7000000000000000001, "msg_seqno": 1, "timestamp": 101,
                    "sender_uid": 10001, "receiver_id": 20002, "msg_type": 1, "msg_status": 0,
                    "content": json.dumps({"content": "你好"}),
                },
            ],
        }
        with mock.patch("bili_muse.http.BiliClient.data", return_value=payload) as m:
            res = ops_im.fetch_messages("20002", limit=10, begin_seqno=0)
        self.assertTrue(m.call_args.kwargs["wbi"])
        msgs = res["messages"]
        self.assertEqual([x["msg_seqno"] for x in msgs], [1, 2, 3, 4, 5, 6])
        self.assertEqual(msgs[0]["msg_key"], "7000000000000000001")
        self.assertEqual(msgs[0]["direction"], "sent")
        self.assertEqual(msgs[0]["type"], "text")
        self.assertEqual(msgs[0]["text"], "你好")
        self.assertEqual(msgs[1]["direction"], "system")
        self.assertEqual(msgs[1]["type"], "notice")
        self.assertEqual(msgs[2]["direction"], "received")
        self.assertEqual(msgs[2]["type"], "video_card")
        self.assertEqual(msgs[2]["card"]["bvid"], "BV1GJ411x7h7")
        self.assertEqual(msgs[3]["type"], "recalled")
        self.assertEqual(msgs[3]["recalled_msg_key"], "7000000000000000001")
        self.assertEqual(msgs[4]["type"], "recalled")
        self.assertEqual(msgs[4]["summary"], "[已撤回]")
        self.assertEqual(msgs[5]["type"], "unknown")


class TestImWrite(ImBase):
    def test_send_image_dry_run_does_not_upload_or_send(self):
        img = self._make_img("test.png", "PNG", (320, 240))
        with (
            mock.patch("bili_muse.ops_im.lookup_user", return_value={"uid": 20002, "name": "Bob", "face": None}),
            mock.patch("bili_muse.http.BiliClient.request") as m_req,
        ):
            res = ops_im.send_image("20002", str(img), yes=False)
        m_req.assert_not_called()
        self.assertTrue(res["ok"])
        self.assertTrue(res["dry_run"])
        self.assertFalse(res["executed"])
        self.assertEqual(res["action"], "im_send_image")
        self.assertEqual(res["preview"]["image"]["format"], "png")
        self.assertEqual(res["preview"]["image"]["width"], 320)
        self.assertEqual(res["preview"]["image"]["height"], 240)

    def test_send_image_yes_uploads_bfs_and_sends_type_2(self):
        img = self._make_img("photo.jpg", "JPEG", (640, 480))
        calls = []

        def fake_request(self_client, method, url, **kw):
            calls.append((method, url, kw))
            if url == ops_im.UPLOAD_BFS_URL:
                return {
                    "code": 0,
                    "data": {
                        "image_url": "//i0.hdslb.com/bfs/im/abc.jpg",
                        "image_width": 640,
                        "image_height": 480,
                    },
                }
            if url == ops_im.SEND_MSG_URL:
                return {"code": 0, "data": {"msg_key": 888999}}
            raise AssertionError(url)

        with (
            mock.patch("bili_muse.ops_im.lookup_user", return_value={"uid": 20002, "name": "Bob", "face": None}),
            mock.patch("bili_muse.http.BiliClient.request", autospec=True, side_effect=fake_request),
        ):
            res = ops_im.send_image("20002", str(img), yes=True)

        self.assertTrue(res["ok"])
        self.assertTrue(res["executed"])
        self.assertEqual(res["result"]["msg_key"], 888999)
        self.assertEqual(res["result"]["image"]["url"], "https://i0.hdslb.com/bfs/im/abc.jpg")
        # 验证 upload_bfs 表单字段与文件字段
        up_kw = calls[0][2]
        self.assertEqual(up_kw["data"]["biz"], "im")
        self.assertEqual(up_kw["data"]["csrf"], "jct-me-secret")
        self.assertEqual(up_kw["data"]["csrf_token"], "jct-me-secret")
        self.assertIn("file_up", up_kw["files"])
        self.assertEqual(up_kw["files"]["file_up"][2], "image/jpeg")
        # 验证 send_msg msg_type=2 与 content JSON
        send_form = calls[1][2]["data"]
        self.assertEqual(send_form["msg[msg_type]"], "2")
        content = json.loads(send_form["msg[content]"])
        self.assertEqual(content["url"], "https://i0.hdslb.com/bfs/im/abc.jpg")
        self.assertEqual(content["imageType"], "jpeg")
        self.assertEqual(content["original"], 1)
        self.assertEqual(content["width"], 640)
        self.assertEqual(content["height"], 480)

    def test_send_image_rejects_invalid_and_oversized(self):
        with self.assertRaises(InputError):
            ops_im.send_image("20002", str(Path(self.tmp) / "missing.png"))

        bad = Path(self.tmp) / "not_img.png"
        bad.write_bytes(b"not an image")
        with self.assertRaises(InputError):
            ops_im.send_image("20002", str(bad))

        bmp = Path(self.tmp) / "pic.bmp"
        Image.new("RGB", (10, 10)).save(bmp, format="BMP")
        with self.assertRaises(InputError):
            ops_im.send_image("20002", str(bmp))

    def test_revoke_dry_run_and_yes_raw_msg_key(self):
        with (
            mock.patch("bili_muse.ops_im.lookup_user", return_value={"uid": 20002, "name": "Bob", "face": None}),
            mock.patch("bili_muse.http.BiliClient.request") as m_req,
        ):
            dry = ops_im.revoke("20002", "7000123456", yes=False, canal_token="secret-ct")
        m_req.assert_not_called()
        self.assertTrue(dry["dry_run"])
        self.assertNotIn("secret-ct", json.dumps(dry, ensure_ascii=False))

        captured = {}

        def fake_request(self_client, method, url, **kw):
            captured["url"] = url
            captured["data"] = kw["data"]
            return {"code": 0, "data": {"msg_key": 7000123457}}

        with (
            mock.patch("bili_muse.ops_im.lookup_user", return_value={"uid": 20002, "name": "Bob", "face": None}),
            mock.patch("bili_muse.http.BiliClient.request", autospec=True, side_effect=fake_request),
        ):
            res = ops_im.revoke("20002", "7000123456", yes=True, canal_token="secret-ct")

        self.assertTrue(res["executed"])
        self.assertEqual(captured["url"], ops_im.SEND_MSG_URL)
        self.assertEqual(captured["data"]["msg[msg_type]"], "5")
        # 撤回的 content 必须是原始 msg_key 字符串，而非 JSON 对象
        self.assertEqual(captured["data"]["msg[content]"], "7000123456")
        self.assertEqual(captured["data"]["msg[canal_token]"], "secret-ct")
        self.assertNotIn("secret-ct", json.dumps(res, ensure_ascii=False))

    def test_cli_and_mcp_dispatch_im_commands(self):
        with mock.patch("bili_muse.ops_im.list_sessions", return_value={"ok": True}) as m:
            code, _, _ = _run_cli(["im", "sessions", "--limit", "5", "--account", "Alice"])
        self.assertEqual(code, 0)
        m.assert_called_once_with(limit=5, account="Alice")

        with mock.patch("bili_muse.ops_im.fetch_messages", return_value={"ok": True}) as m:
            code, _, _ = _run_cli(["im", "messages", "--uid", "20002", "--limit", "15", "--begin-seqno", "3"])
        self.assertEqual(code, 0)
        m.assert_called_once_with("20002", limit=15, begin_seqno=3, account=None)

        with mock.patch("bili_muse.ops_im.send_image", return_value={"ok": True}) as m:
            code, _, _ = _run_cli(["im", "send-image", "--to", "20002", "--image", "a.png", "--yes"])
        self.assertEqual(code, 0)
        m.assert_called_once_with("20002", "a.png", yes=True, account=None)

        with mock.patch("bili_muse.ops_im.revoke", return_value={"ok": True}) as m:
            code, _, _ = _run_cli(["im", "revoke", "--to", "20002", "--msg-key", "999"])
        self.assertEqual(code, 0)
        m.assert_called_once_with("20002", "999", yes=False, account=None, canal_token=None)

        # MCP dispatch
        with mock.patch("bili_muse.ops_im.list_sessions", return_value={"ok": True}) as m:
            mcp_server.call_tool("im_sessions", {"limit": 8})
        m.assert_called_once_with(limit=8, account=None)

        with mock.patch("bili_muse.ops_im.fetch_messages", return_value={"ok": True}) as m:
            mcp_server.call_tool("im_messages", {"uid": "20002", "limit": 12, "begin_seqno": 4})
        m.assert_called_once_with("20002", limit=12, begin_seqno=4, account=None)

        with mock.patch("bili_muse.ops_im.send_image", return_value={"ok": True}) as m:
            mcp_server.call_tool("im_send_image", {"to": "20002", "image": "a.png", "confirmed": True})
        m.assert_called_once_with("20002", "a.png", yes=True, account=None)

        with mock.patch("bili_muse.ops_im.revoke", return_value={"ok": True}) as m:
            mcp_server.call_tool("im_revoke", {"to": "20002", "msg_key": "999"})
        m.assert_called_once_with("20002", "999", yes=False, account=None, canal_token=None)


if __name__ == "__main__":
    unittest.main()
