"""0.5.1 login captcha 辅助页防 old challenge 与本地 HTTP 服务离线/回环测试。"""

from __future__ import annotations

import io
import json
import os
import re
import shutil
import sys
import tempfile
import threading
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

import httpx

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from bili_muse import auth, cli, config


def _html_cfg(html: str) -> dict:
    m = re.search(
        r'<script id="bili-muse-cfg" type="application/json">(.*?)</script>',
        html,
        re.S,
    )
    assert m, "missing bili-muse-cfg script"
    return json.loads(m.group(1))


class CaptchaFixBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="bili-muse-captcha-fix-")
        self._old_home = os.environ.get("BILI_MUSE_HOME")
        os.environ["BILI_MUSE_HOME"] = self.tmp

    def tearDown(self):
        if self._old_home is None:
            os.environ.pop("BILI_MUSE_HOME", None)
        else:
            os.environ["BILI_MUSE_HOME"] = self._old_home
        shutil.rmtree(self.tmp, ignore_errors=True)


class TestStaticCaptchaHelperSafety(CaptchaFixBase):
    def test_static_html_requires_start_click_and_warns_same_host(self):
        fake_got = {
            "site": "cn",
            "captcha_type": "geetest",
            "token": "tok-1",
            "gt": "gt-1",
            "challenge": "ch-1",
            "image_url": None,
            "session": {"buvid3": "secret-b3"},
        }
        with mock.patch("bili_muse.auth._fetch_captcha_challenge", return_value=fake_got):
            out = auth.login_captcha("cn")

        self.assertTrue(out["ok"])
        self.assertIs(out["same_host_required"], True)
        self.assertIn("同一台机器", out["warning"])
        self.assertIn("old challenge", out["warning"])
        self.assertIn("login qr", out["warning"])

        html = Path(out["helper_html_path"]).read_text(encoding="utf-8")
        # 手动触发按钮 + 单次初始化守卫，避免聊天软件预览预加载提前消耗 challenge
        self.assertIn('id="start"', html)
        self.assertIn("开始验证", html)
        self.assertIn("var started = false;", html)
        self.assertIn("if (started) return;", html)
        self.assertIn("startBtn.disabled = true;", html)
        # 绝不误导用户刷新旧静态页
        self.assertNotIn("可刷新本页重试", html)
        self.assertIn("不要刷新旧页", html)
        self.assertIn("同一台机器、同一个浏览器", html)
        self.assertNotIn("secret-b3", html)

        cfg = _html_cfg(html)
        self.assertFalse(cfg["server_mode"])
        self.assertEqual(cfg["challenge"], "ch-1")


class TestCaptchaHelperServer(CaptchaFixBase):
    def test_server_refresh_updates_pending_and_submit_completes(self):
        seq = {"n": 0}

        def fake_fetch(site_norm: str) -> dict:
            seq["n"] += 1
            n = seq["n"]
            config.save_pending_captcha(
                site=site_norm,
                captcha_type="geetest",
                token=f"tok-{n}",
                gt="gt-server",
                challenge=f"ch-{n}",
                session={"buvid3": f"b3-secret-{n}"},
            )
            return {
                "site": site_norm,
                "captcha_type": "geetest",
                "token": f"tok-{n}",
                "gt": "gt-server",
                "challenge": f"ch-{n}",
                "image_url": None,
                "session": {"buvid3": f"b3-secret-{n}"},
            }

        srv = auth.CaptchaHelperServer("cn", host="127.0.0.1", port=0)
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        try:
            base = srv.url.rstrip("/")
            with mock.patch("bili_muse.auth._fetch_captcha_challenge", side_effect=fake_fetch):
                # 1) /health
                r_health = httpx.get(f"{base}/health", timeout=5.0)
                self.assertEqual(r_health.status_code, 200)
                self.assertEqual(r_health.json(), {"ok": True})

                # 2) GET / 不静态嵌入 challenge 或 cookie
                r_index = httpx.get(f"{base}/", timeout=5.0)
                self.assertEqual(r_index.status_code, 200)
                html = r_index.text
                cfg = _html_cfg(html)
                self.assertTrue(cfg["server_mode"])
                self.assertEqual(cfg["challenge"], "")
                self.assertEqual(cfg["token"], "")
                self.assertNotIn("b3-secret", html)

                # 3) 连续两次 refresh 返回不同 challenge，且 pending_login.json 同步更新
                r1 = httpx.post(f"{base}/api/captcha/refresh", timeout=5.0)
                self.assertEqual(r1.status_code, 200)
                d1 = r1.json()
                self.assertTrue(d1["ok"])
                self.assertEqual((d1["token"], d1["challenge"]), ("tok-1", "ch-1"))
                self.assertNotIn("session", d1)

                r2 = httpx.post(f"{base}/api/captcha/refresh", timeout=5.0)
                self.assertEqual(r2.status_code, 200)
                d2 = r2.json()
                self.assertTrue(d2["ok"])
                self.assertEqual((d2["token"], d2["challenge"]), ("tok-2", "ch-2"))
                self.assertNotEqual(d1["challenge"], d2["challenge"])

                pending = config.load_pending_login()
                self.assertEqual((pending["token"], pending["challenge"]), ("tok-2", "ch-2"))

                # 4) 未知路径返回 404
                r_404 = httpx.get(f"{base}/nope", timeout=5.0)
                self.assertEqual(r_404.status_code, 404)

                # 5) submit 缺参返回 400
                r_bad = httpx.post(
                    f"{base}/api/captcha/submit",
                    json={"captcha_type": "geetest", "captcha_token": "tok-2"},
                    timeout=5.0,
                )
                self.assertEqual(r_bad.status_code, 400)
                self.assertFalse(r_bad.json()["ok"])
                self.assertFalse(srv.submitted_event.is_set())

                # 6) submit 完整参数成功并唤醒事件
                valid = {
                    "captcha_type": "geetest",
                    "captcha_token": "tok-2",
                    "captcha_validate": "val-ok",
                    "captcha_seccode": "sec-ok",
                    "captcha_challenge": "ch-2",
                }
                r_ok = httpx.post(f"{base}/api/captcha/submit", json=valid, timeout=5.0)
                self.assertEqual(r_ok.status_code, 200)
                self.assertTrue(r_ok.json()["ok"])
                self.assertTrue(srv.submitted_event.is_set())
                self.assertEqual(srv.submitted, valid)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_cli_login_captcha_serve_dispatch(self):
        buf = io.StringIO()
        with (
            mock.patch("bili_muse.auth.serve_login_captcha", return_value={"ok": True, "mode": "server"}) as m,
            redirect_stdout(buf),
        ):
            code = cli.main([
                "login", "captcha", "--site", "intl", "--serve",
                "--host", "127.0.0.1", "--port", "0", "--timeout", "12",
            ])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(buf.getvalue())["mode"], "server")
        m.assert_called_once_with("intl", host="127.0.0.1", port=0, timeout=12.0)


if __name__ == "__main__":
    unittest.main()
