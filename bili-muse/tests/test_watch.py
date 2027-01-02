"""0.5.0 视频链接解析、AI 字幕提取与按需截帧（ops_watch）离线单元测试。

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

from PIL import Image

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from bili_muse import bridge, cli, config, mcp_server, ops_watch
from bili_muse.errors import ApiError, InputError, NetworkError

BV1 = "BV1GJ411x7h7"


def _make_sprite_bytes(x_len=10, y_len=10, x_size=160, y_size=90, color=(20, 80, 160)) -> bytes:
    im = Image.new("RGB", (x_len * x_size, y_len * y_size), color)
    buf = io.BytesIO()
    im.save(buf, format="JPEG")
    return buf.getvalue()


def _run_cli(argv: list[str]) -> tuple[int, dict, str]:
    buf = io.StringIO()
    with redirect_stdout(buf):
        code = cli.main(argv)
    text = buf.getvalue()
    return code, json.loads(text), text


class WatchBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="bili-muse-watch-test-")
        self._old_home = os.environ.get("BILI_MUSE_HOME")
        self._old_acct = os.environ.get("BILI_MUSE_ACCOUNT")
        self._old_ff = os.environ.get("BILI_MUSE_FFMPEG")
        os.environ["BILI_MUSE_HOME"] = self.tmp
        os.environ.pop("BILI_MUSE_ACCOUNT", None)
        os.environ.pop("BILI_MUSE_FFMPEG", None)

    def tearDown(self):
        for k, v in (
            ("BILI_MUSE_HOME", self._old_home),
            ("BILI_MUSE_ACCOUNT", self._old_acct),
            ("BILI_MUSE_FFMPEG", self._old_ff),
        ):
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.tmp, ignore_errors=True)

    def save_user(self, mid: int = 10001, uname: str = "tester"):
        config.save_creds(
            {
                "SESSDATA": f"sess-{mid}",
                "bili_jct": f"jct-{mid}",
                "DedeUserID": str(mid),
            },
            profile={"mid": mid, "uname": uname},
            site="cn",
            activate=True,
        )


class TestParseVideoRef(WatchBase):
    def test_bvid_and_url_with_page_and_amp(self):
        r = bridge.parse_video_ref(BV1)
        self.assertEqual(r["kind"], "bvid")
        self.assertEqual(r["bvid"], BV1)
        self.assertIsNone(r["page"])

        share = f"【标题-哔哩哔哩】 https://www.bilibili.com/video/{BV1}/?share_source=copy_web&amp;p=3】"
        r2 = bridge.parse_video_ref(share)
        self.assertEqual(r2["kind"], "bvid")
        self.assertEqual(r2["bvid"], BV1)
        self.assertEqual(r2["page"], 3)
        self.assertTrue(r2["source_url"].startswith("https://www.bilibili.com/video/"))
        self.assertFalse(r2["source_url"].endswith("】"))

    def test_av_and_word_boundary(self):
        r = bridge.parse_video_ref("https://m.bilibili.com/video/av80433022?p=2")
        self.assertEqual(r["kind"], "aid")
        self.assertEqual(r["aid"], 80433022)
        self.assertEqual(r["page"], 2)

        with self.assertRaises(InputError):
            bridge.parse_video_ref("I have123 apples")

        # 确认 extract_bvid 旧语义未被修改
        with self.assertRaises(InputError):
            bridge.extract_bvid("https://www.bilibili.com/video/av80433022")

    def test_short_links_and_share_text(self):
        with mock.patch(
            "bili_muse.bridge._resolve_short_link",
            return_value=f"https://www.bilibili.com/video/{BV1}?p=4",
        ) as m:
            r = bridge.parse_video_ref("快看这个视频 【测试】 https://b23.tv/abcXYZ）")
        m.assert_called_once_with("https://b23.tv/abcXYZ")
        self.assertEqual(r["kind"], "bvid")
        self.assertEqual(r["bvid"], BV1)
        self.assertEqual(r["page"], 4)
        self.assertEqual(r["short_link"], "https://b23.tv/abcXYZ")

        with mock.patch(
            "bili_muse.bridge._resolve_short_link",
            return_value="https://www.bilibili.com/video/av80433022",
        ) as m2:
            r2 = bridge.parse_video_ref("bili2233.cn/xyz123")
        m2.assert_called_once_with("https://bili2233.cn/xyz123")
        self.assertEqual(r2["kind"], "aid")
        self.assertEqual(r2["aid"], 80433022)

    def test_b23_with_bvid_hits_directly_without_network(self):
        with mock.patch("bili_muse.bridge._resolve_short_link") as m:
            r = bridge.parse_video_ref(f"https://b23.tv/{BV1}")
        m.assert_not_called()
        self.assertEqual(r["bvid"], BV1)

    def test_rejects_bangumi_and_invalid(self):
        with self.assertRaises(InputError) as ctx:
            bridge.parse_video_ref("https://www.bilibili.com/bangumi/play/ep123456")
        self.assertIn("番剧", ctx.exception.message)

        with mock.patch(
            "bili_muse.bridge._resolve_short_link",
            return_value="https://www.bilibili.com/bangumi/play/ss9999",
        ):
            with self.assertRaises(InputError):
                bridge.parse_video_ref("https://b23.tv/epShort")

        with self.assertRaises(InputError):
            bridge.parse_video_ref("")
        with self.assertRaises(InputError):
            bridge.parse_video_ref("纯文本没有链接")

    def test_short_link_network_error(self):
        with mock.patch("bili_muse.bridge._resolve_short_link", side_effect=NetworkError("timeout")):
            with self.assertRaises(NetworkError):
                bridge.parse_video_ref("https://b23.tv/timeout1")


class TestTimestampAndFfmpeg(WatchBase):
    def test_parse_timestamps_formats_and_dedup(self):
        ts = ops_watch.parse_timestamps(at="12.5, 01:30, 1:00:05, 90", duration=4000)
        self.assertEqual(ts, [12.5, 90.0, 3605.0])

        ts_list = ops_watch.parse_timestamps(at=[0, "00:10"], duration=100)
        self.assertEqual(ts_list, [0.0, 10.0])

        ts_uniform = ops_watch.parse_timestamps(frames=4, duration=100)
        self.assertEqual(ts_uniform, [12.5, 37.5, 62.5, 87.5])

        self.assertEqual(ops_watch.parse_timestamps(at=None, frames=0, duration=100), [])

    def test_parse_timestamps_errors(self):
        with self.assertRaises(InputError):
            ops_watch.parse_timestamps(at="10", frames=2, duration=100)
        with self.assertRaises(InputError):
            ops_watch.parse_timestamps(frames=9, duration=100)
        with self.assertRaises(InputError):
            ops_watch.parse_timestamps(at="1,2,3,4,5,6,7,8,9", duration=100)
        with self.assertRaises(InputError):
            ops_watch.parse_timestamps(at="150", duration=100)
        with self.assertRaises(InputError):
            ops_watch.parse_timestamps(at="-5", duration=100)
        with self.assertRaises(InputError):
            ops_watch.parse_timestamps(at="01:75", duration=500)
        with self.assertRaises(InputError):
            ops_watch.parse_timestamps(frames=True, duration=100)

    def test_find_ffmpeg_invalid_env_raises(self):
        os.environ["BILI_MUSE_FFMPEG"] = str(Path(self.tmp) / "no-such-ffmpeg.exe")
        with self.assertRaises(InputError):
            ops_watch.find_ffmpeg()


class TestWatchVideo(WatchBase):
    def _sample_view(self):
        return {
            "bvid": BV1,
            "aid": 80433022,
            "cid": 137649199,
            "title": "测试视频",
            "duration": 213,
            "pic": "https://i0.hdslb.com/cover.jpg",
            "desc": "简介",
            "owner": {"mid": 999, "name": "测试UP"},
            "pages": [
                {"page": 1, "cid": 137649199, "part": "P1", "duration": 213, "dimension": {"width": 1920, "height": 1080}},
                {"page": 2, "cid": 137649200, "part": "P2", "duration": 120, "dimension": {"width": 1280, "height": 720}},
            ],
        }

    def test_anonymous_watch_returns_login_required_subtitle(self):
        def fake_data(self_client, method, url, **kw):
            if url == ops_watch.VIEW_URL:
                return self._sample_view()
            if url == ops_watch.PLAYER_V2_URL:
                return {"need_login_subtitle": True, "subtitle": {"subtitles": []}}
            raise AssertionError(f"unexpected url: {url}")

        with mock.patch("bili_muse.http.BiliClient.data", autospec=True, side_effect=fake_data):
            res = ops_watch.watch_video(BV1)

        self.assertTrue(res["ok"])
        self.assertEqual(res["action"], "watch_video")
        self.assertEqual(res["video"]["bvid"], BV1)
        self.assertEqual(res["video"]["page"], 1)
        self.assertFalse(res["subtitle"]["available"])
        self.assertEqual(res["subtitle"]["reason"], "login_required")
        self.assertTrue(res["subtitle"]["need_login"])
        self.assertIsNone(res["frames"])
        self.assertNotIn("account", res)

    def test_logged_in_subtitle_priority_and_lang_selection(self):
        self.save_user()
        sub_body = json.dumps({
            "body": [
                {"from": 0.0, "to": 2.5, "content": "大家好"},
                {"from": 2.5, "to": 5.0, "content": "   "},
                {"from": 5.0, "to": 8.0, "content": "欢迎看视频"},
            ]
        }).encode("utf-8")

        def fake_data(self_client, method, url, **kw):
            if url == ops_watch.VIEW_URL:
                return self._sample_view()
            if url == ops_watch.PLAYER_V2_URL:
                self.assertTrue(kw.get("use_cookies"))
                self.assertEqual(kw["params"]["cid"], 137649200)
                return {
                    "need_login_subtitle": False,
                    "subtitle": {
                        "subtitles": [
                            {"lan": "en-US", "lan_doc": "English", "subtitle_url": "//aisubtitle.hdslb.com/en.json"},
                            {"lan": "ai-zh", "lan_doc": "中文（自动生成）", "subtitle_url": "//aisubtitle.hdslb.com/zh.json"},
                        ]
                    },
                }
            raise AssertionError(url)

        with (
            mock.patch("bili_muse.http.BiliClient.data", autospec=True, side_effect=fake_data),
            mock.patch("bili_muse.http.BiliClient.get_bytes", return_value=sub_body) as m_get,
        ):
            res = ops_watch.watch_video(f"https://www.bilibili.com/video/{BV1}?p=2")

        m_get.assert_called_once()
        self.assertEqual(m_get.call_args[0][0], "https://aisubtitle.hdslb.com/zh.json")
        self.assertTrue(res["subtitle"]["available"])
        self.assertEqual(res["subtitle"]["language"], "ai-zh")
        self.assertTrue(res["subtitle"]["is_ai"])
        self.assertEqual(res["subtitle"]["source"], "ai")
        self.assertEqual(res["subtitle"]["segment_count"], 2)
        self.assertEqual(res["subtitle"]["text"], "大家好\n欢迎看视频")
        self.assertEqual(res["video"]["page"], 2)
        self.assertEqual(res["video"]["duration"], 120)
        self.assertEqual(res["account"]["id"], "10001")

        # 指定不存在语言报错并列出可用语言
        with mock.patch("bili_muse.http.BiliClient.data", autospec=True, side_effect=fake_data):
            with self.assertRaises(InputError) as ctx:
                ops_watch.watch_video(f"https://www.bilibili.com/video/{BV1}?p=2", lang="ja")
        self.assertIn("ai-zh", ctx.exception.hint)

    def test_page_out_of_range_raises(self):
        with mock.patch("bili_muse.http.BiliClient.data", return_value=self._sample_view()):
            with self.assertRaises(InputError):
                ops_watch.watch_video(BV1, page=5)

    def test_videoshot_crop_multi_sheet(self):
        sprite0 = _make_sprite_bytes(10, 10, 160, 90, color=(200, 10, 10))
        sprite1 = _make_sprite_bytes(10, 10, 160, 90, color=(10, 200, 10))
        index_vals = [i * 2 for i in range(105)]  # 0..208s，第 102 格落到 sheet 1

        def fake_data(self_client, method, url, **kw):
            if url == ops_watch.VIEW_URL:
                return self._sample_view()
            if url == ops_watch.PLAYER_V2_URL:
                return {"need_login_subtitle": True, "subtitle": {"subtitles": []}}
            if url == ops_watch.VIDEOSHOT_URL:
                self.assertEqual(kw["params"]["index"], 1)
                return {
                    "img_x_len": 10,
                    "img_y_len": 10,
                    "img_x_size": 160,
                    "img_y_size": 90,
                    "image": ["//i0.hdslb.com/s0.jpg", "//i0.hdslb.com/s1.jpg"],
                    "index": index_vals,
                }
            raise AssertionError(url)

        def fake_bytes(self_client, url, **kw):
            if url.endswith("s0.jpg"):
                return sprite0
            if url.endswith("s1.jpg"):
                return sprite1
            raise AssertionError(url)

        out_dir = Path(self.tmp) / "custom_frames"
        with (
            mock.patch("bili_muse.http.BiliClient.data", autospec=True, side_effect=fake_data),
            mock.patch("bili_muse.http.BiliClient.get_bytes", autospec=True, side_effect=fake_bytes),
            mock.patch("bili_muse.ops_watch.find_ffmpeg", return_value=None),
        ):
            res = ops_watch.watch_video(BV1, at="00:05,03:24", out_dir=str(out_dir))

        frames = res["frames"]
        self.assertEqual(frames["method"], "videoshot")
        self.assertTrue(frames["low_res"])
        self.assertEqual(len(frames["items"]), 2)
        for item in frames["items"]:
            p = Path(item["path"])
            self.assertTrue(p.is_file())
            self.assertEqual(item["width"], 160)
            self.assertEqual(item["height"], 90)
        # 5s -> index 4 或 6；204s -> index 204（在 sheet 1，绿色为主）
        with Image.open(frames["items"][1]["path"]) as im:
            r, g, b = im.getpixel((10, 10))
            self.assertGreater(g, r + 100)

    def test_ffmpeg_failure_cleans_up_and_falls_back_to_videoshot(self):
        sprite = _make_sprite_bytes(10, 10, 160, 90)

        def fake_data(self_client, method, url, **kw):
            if url == ops_watch.VIEW_URL:
                return self._sample_view()
            if url == ops_watch.PLAYER_V2_URL:
                return {"need_login_subtitle": True, "subtitle": {"subtitles": []}}
            if url == ops_watch.PLAYURL_URL:
                return {
                    "dash": {
                        "video": [
                            {"id": 32, "codecs": "avc1.64001f", "height": 480, "bandwidth": 500000,
                             "baseUrl": "https://cdn.example/v1.m4s", "backupUrl": ["https://cdn.example/v2.m4s"]},
                        ]
                    }
                }
            if url == ops_watch.VIDEOSHOT_URL:
                return {
                    "img_x_len": 10, "img_y_len": 10, "img_x_size": 160, "img_y_size": 90,
                    "image": ["//i0.hdslb.com/s0.jpg"], "index": [0, 10, 20, 30],
                }
            raise AssertionError(url)

        call_count = {"n": 0}

        def fake_run(cmd, **kw):
            call_count["n"] += 1
            out_path = Path(cmd[-1])
            # 第 1 帧成功生成 852x480 图，第 2 帧全部 URL 失败 -> 触发整批回退
            if call_count["n"] == 1:
                Image.new("RGB", (852, 480), (0, 0, 255)).save(out_path, format="JPEG")
                return mock.Mock(returncode=0)
            return mock.Mock(returncode=1)

        with (
            mock.patch("bili_muse.http.BiliClient.data", autospec=True, side_effect=fake_data),
            mock.patch("bili_muse.http.BiliClient.get_bytes", return_value=sprite),
            mock.patch("bili_muse.ops_watch.find_ffmpeg", return_value="/usr/bin/ffmpeg"),
            mock.patch("bili_muse.ops_watch.subprocess.run", side_effect=fake_run),
        ):
            res = ops_watch.watch_video(BV1, at="00:10,00:20")

        self.assertEqual(res["frames"]["method"], "videoshot")
        self.assertTrue(res["frames"]["fallback_from_ffmpeg"])
        self.assertTrue(res["frames"]["low_res"])
        # 确认两张图都是回退后的 160x90（而非残留第一张 852x480）
        for item in res["frames"]["items"]:
            self.assertEqual((item["width"], item["height"]), (160, 90))

    def test_cli_and_mcp_dispatch_watch_video(self):
        with mock.patch("bili_muse.ops_watch.watch_video", return_value={"ok": True, "action": "watch_video"}) as m:
            code, out, _ = _run_cli([
                "watch-video", BV1, "--lang", "ai-zh", "--page", "2", "--frames", "3",
                "--out-dir", self.tmp, "--account", "muse",
            ])
        self.assertEqual(code, 0)
        self.assertTrue(out["ok"])
        m.assert_called_once_with(
            BV1, lang="ai-zh", page=2, at=None, frames=3, out_dir=self.tmp, account="muse",
        )

        with mock.patch("bili_muse.ops_watch.watch_video", return_value={"ok": True}) as m2:
            res = mcp_server.call_tool("watch_video", {"video": BV1, "at": ["00:05", "00:10"], "page": 1})
        self.assertEqual(res, {"ok": True})
        m2.assert_called_once_with(
            BV1, lang=None, page=1, at=["00:05", "00:10"], frames=0, out_dir=None, account=None,
        )


if __name__ == "__main__":
    unittest.main()
