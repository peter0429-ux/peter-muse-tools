"""登录态管理：扫码登录（生成 / 轮询 / 自动切换国内版与国际版）、Cookie 导入、whoami、退出。

国际版说明（2026-08 重启的国际版 App，不是 bilibili.tv / Bstation）：
  - 国际版与国内版共用 passport.bilibili.com 与 www.bilibili.com；
  - 站点用 Cookie `user_site=OVERSEAS`（以及页面参数 site=OVERSEAS）标识；
  - 国内版二维码用国际版账号扫，或反过来，会返回业务码 48007（当前账号暂不支持在本版本登录）；
    前端此时写入 user_site Cookie 并跳到另一站点的登录页重新出码。
    本工具在 poll 里遇到 48007 会自动按对方站点重新出码并返回 state=switch_site，
    让用户再扫一次，复刻网页上的“扫两次”流程。
"""

from __future__ import annotations

import base64
import http.server
import json
import os
import re
import sys
import threading
import time
import urllib.parse

import httpx

from . import config
from .common import cred_site, require_creds
from .config import SITE_CN, SITE_INTL, normalize_site
from .errors import (
    ApiError,
    AuthError,
    BiliMuseError,
    CaptchaRequiredError,
    InputError,
    NetworkError,
    RiskControlError,
)
from .http import BiliClient, NAV_URL, SPI_URL, UA

PASSPORT = "https://passport.bilibili.com"
QR_GENERATE_URL = f"{PASSPORT}/x/passport-login/web/qrcode/generate"
QR_POLL_URL = f"{PASSPORT}/x/passport-login/web/qrcode/poll"
CAPTCHA_URL = f"{PASSPORT}/x/passport-login/captcha"
LOGIN_KEY_URL = f"{PASSPORT}/x/passport-login/web/key"
LOGIN_URL = f"{PASSPORT}/x/passport-login/web/login"
SMS_SEND_URL = f"{PASSPORT}/x/passport-login/web/sms/send"
SMS_LOGIN_URL = f"{PASSPORT}/x/passport-login/web/login/sms"
PASSPORT_LOGIN_PAGE = f"{PASSPORT}/pc/passport/login"
BILI_HOME = "https://www.bilibili.com"
LOGIN_SOURCE = "main_web"
CAPTCHA_SOURCE = "main-fe"
SMS_VALID_SECONDS = 300
SMS_RESEND_SECONDS = 60

# 业务码：当前账号暂不支持在本版本登录（账号属于另一个站点：国内版 ↔ 国际版）
SWITCH_SITE_CODE = 48007
CAPTCHA_ERROR_CODE = -105

_REQUIRED_COOKIES = ("SESSDATA", "bili_jct", "DedeUserID")
_SITE_LABEL = {SITE_CN: "国内版", SITE_INTL: "国际版"}

# 人工验证码参数（CLI / MCP / 本地辅助页使用同一组名字，绝不包含 Cookie）
CAPTCHA_KEYS = (
    "captcha_type",
    "captcha_token",
    "captcha_validate",
    "captcha_seccode",
    "captcha_challenge",
    "captcha_lot_number",
    "captcha_output",
    "captcha_pass_token",
    "captcha_gen_time",
    "captcha_image_code",
)
_CAPTCHA_FIELDS = {
    "geetest": ("captcha_token", "captcha_validate", "captcha_seccode", "captcha_challenge"),
    "geetest4": ("captcha_token", "captcha_lot_number", "captcha_output", "captcha_pass_token", "captcha_gen_time"),
    "img": ("captcha_token", "captcha_image_code"),
}


def _site_or_input(value: str | None) -> str:
    try:
        return normalize_site(value)
    except ValueError as exc:
        raise InputError(str(exc), hint="--site 只支持 cn（国内版）或 intl（国际版）") from exc


def _other_site(site: str) -> str:
    return SITE_CN if site == SITE_INTL else SITE_INTL


def _passport_referer(site: str) -> str:
    if site == SITE_INTL:
        return f"{PASSPORT_LOGIN_PAGE}?site=OVERSEAS&lang=en"
    return f"{PASSPORT_LOGIN_PAGE}?lang=zh-Hans"


def _passport_headers(site: str) -> dict:
    """扫码登录阶段发给 passport 接口的请求头（Cookie 走 _fresh_http 的 cookie jar）。"""
    return {
        "User-Agent": UA,
        "Referer": _passport_referer(site),
        "Accept": "application/json, text/plain, */*",
    }


def _passport_params(site: str) -> dict:
    """真实登录页（passport.bilibili.com/pc/passport/login）发 generate / poll 时带的固定参数。

    2026-12 实测（无头浏览器抓真实页面）：
      国际版：x-bili-device-req-json.mobi_app = "web_i"，locale = en，
              Cookie 带 user_site=OVERSEAS；
      国内版：x-bili-device-req-json.mobi_app = "web_cn"，locale = zh-Hans，
              Cookie 带 user_site=CN。
    **mobi_app（web_i / web_cn）才是 B 站判定“哪个版本登录”的关键**；
    之前只带 user_site Cookie、不带这组参数时，国际版二维码仍被当成国内版，
    扫码后两边都返回 48007，出现来回切站的死循环。
    """
    is_intl = site == SITE_INTL
    locale = (
        {"c_locale": {"language": "en"}, "always_translate": True}
        if is_intl
        else {"c_locale": {"language": "zh", "script": "Hans"}, "always_translate": False}
    )
    device = {
        "platform": "web",
        "device": "pc",
        "spmid": "333.1228",
        "mobi_app": "web_i" if is_intl else "web_cn",
    }
    return {
        "source": "main_web",
        "web_location": "333.1228",
        "x-bili-redirect": "1",
        "x-bili-locale-json": json.dumps(locale, ensure_ascii=False, separators=(",", ":")),
        "x-bili-device-req-json": json.dumps(device, ensure_ascii=False, separators=(",", ":")),
    }


# ---------- Cookie 导入 ----------

def parse_cookie_input(raw: str) -> dict:
    """接受两种输入：Cookie 的 JSON 对象，或浏览器里复制的 `a=b; c=d` 字符串。"""
    text = (raw or "").strip()
    if not text:
        raise InputError("标准输入为空", hint="通过 stdin 传入 Cookie：JSON 对象或 `SESSDATA=...; bili_jct=...` 字符串")
    if text.startswith("{"):
        import json
        try:
            obj = json.loads(text)
        except ValueError as exc:
            raise InputError(f"Cookie JSON 解析失败：{exc}") from exc
        if not isinstance(obj, dict):
            raise InputError("Cookie JSON 必须是对象，例如 {\"SESSDATA\":\"...\",\"bili_jct\":\"...\",\"DedeUserID\":\"...\"}")
        return {str(k).strip(): str(v).strip() for k, v in obj.items() if v is not None and str(v).strip()}

    if text.lower().startswith("cookie:"):
        text = text[len("cookie:"):].strip()
    cookies: dict[str, str] = {}
    for line in text.replace("\r", "\n").split("\n"):
        for part in line.split(";"):
            part = part.strip()
            if not part or "=" not in part:
                continue
            k, v = part.split("=", 1)
            if k.strip():
                cookies[k.strip()] = v.strip()
    if not cookies:
        raise InputError("没能从输入里解析出 Cookie", hint="格式示例：SESSDATA=xxx; bili_jct=yyy; DedeUserID=123")
    return cookies


def fetch_self_info(client: BiliClient) -> dict:
    """调用 nav 校验当前 Cookie 是否有效，返回精简的用户信息。"""
    payload = client.request("GET", NAV_URL, use_cookies=True)
    code = payload.get("code")
    data = payload.get("data") or {}
    if code == -101 or not isinstance(data, dict) or not data.get("isLogin"):
        raise AuthError(
            "登录态无效或已过期",
            code=code if code not in (0, None) else "not_logged_in",
            hint="重新执行 bili-muse login qr 扫码，或 bili-muse login cookie 重新导入 Cookie",
        )
    if code != 0:
        raise ApiError(f"校验登录态失败（{code}：{payload.get('message')}）", code=code)
    return {
        "mid": data.get("mid"),
        "uname": data.get("uname"),
        "level": (data.get("level_info") or {}).get("current_level"),
        "vip": data.get("vipStatus") == 1,
        "money": data.get("money"),
    }


def enrich_cookies(client: BiliClient, cookies: dict, info: dict | None = None) -> dict:
    """补齐 buvid3 / buvid4 / DedeUserID 等辅助 Cookie（拿不到不致命）。"""
    out = dict(cookies)
    if not out.get("buvid3") or not out.get("buvid4"):
        try:
            payload = client.request("GET", SPI_URL, use_cookies=False)
            data = payload.get("data") or {}
            if data.get("b_3"):
                out["buvid3"] = str(data["b_3"])
                out.setdefault("b_nut", str(int(time.time())))
            if data.get("b_4"):
                out["buvid4"] = str(data["b_4"])
        except BiliMuseError:
            pass
    if info and info.get("mid") and not out.get("DedeUserID"):
        out["DedeUserID"] = str(info["mid"])
    return out


def login_cookie(
    raw: str,
    site: str | None = None,
    *,
    tags=None,
    note: str | None = None,
    activate: bool = False,
) -> dict:
    """
    导入 Cookie。站点判定：显式 --site 优先；否则看输入里有没有 user_site=OVERSEAS（国际版）；
    都没有则按国内版。国际版会自动补上 user_site=OVERSEAS 并持久化。
    多账号：同一 mid 重新登录会更新 Cookie/site 并合并标签；新账号默认不抢占 active（activate=True 才切换）。
    """
    explicit = _site_or_input(site) if site is not None else None
    tags_norm = config.normalize_tags(tags) if tags is not None else None
    cookies = parse_cookie_input(raw)
    missing = [k for k in _REQUIRED_COOKIES if not cookies.get(k)]
    if missing:
        raise InputError(
            "Cookie 缺少必要字段：" + "、".join(missing),
            hint="至少需要 SESSDATA、bili_jct、DedeUserID；建议把 DedeUserID__ckMd5 也一起带上",
        )
    cookies = {k: v for k, v in cookies.items() if k in config.COOKIE_WHITELIST}

    if explicit is not None:
        site_norm = explicit
    else:
        site_norm = config.site_from_cookies(cookies)

    if site_norm == SITE_INTL:
        cookies["user_site"] = config.SITE_COOKIE_VALUE[SITE_INTL]
    else:
        cookies.pop("user_site", None)

    client = BiliClient(cookies, site=site_norm)
    try:
        info = fetch_self_info(client)
        cookies = enrich_cookies(client, cookies, info)
    finally:
        client.close()
    if site_norm == SITE_INTL:
        cookies["user_site"] = config.SITE_COOKIE_VALUE[SITE_INTL]
    path = config.save_creds(
        cookies, info, site=site_norm, tags=tags_norm, note=note, activate=bool(activate),
    )
    aid = config.account_id_of(info, cookies)
    acct = config.find_account(aid)
    out = {
        "ok": True,
        "action": "login_cookie",
        "logged_in": True,
        "site": site_norm,
        "user": info,
        "credential_file": str(path),
    }
    if acct:
        out["account"] = config.account_brief(acct)
    return out


# ---------- 扫码登录 ----------

def _new_session_cookies() -> dict:
    """预登录会话：像浏览器打开登录页那样先拿 buvid3 / buvid4 / b_nut 等设备 Cookie。

    拿不到不致命（返回只有 b_nut 的会话）；不涉及账号凭证。
    """
    cookies = {"b_nut": str(int(time.time()))}
    try:
        with httpx.Client(timeout=15.0, headers={"User-Agent": UA, "Referer": "https://www.bilibili.com/"}) as c:
            resp = c.get(SPI_URL)
            data = resp.json().get("data") or {}
            if data.get("b_3"):
                cookies["buvid3"] = str(data["b_3"])
            if data.get("b_4"):
                cookies["buvid4"] = str(data["b_4"])
    except Exception:
        pass
    return cookies


def _fresh_http(site: str = SITE_CN, cookies: dict | None = None) -> httpx.Client:
    """创建带站点标识的 passport 会话。

    Cookie 必须走 cookie jar（会被 httpx 正确合并/发送）：
      - user_site=OVERSEAS（国际版）/ CN（国内版）
      - 预登录会话的 buvid3 / buvid4 / b_nut 等
    """
    jar = dict(cookies or {})
    jar["user_site"] = config.SITE_COOKIE_VALUE[SITE_INTL if site == SITE_INTL else SITE_CN]
    return httpx.Client(timeout=20.0, follow_redirects=True, headers=_passport_headers(site), cookies=jar)


def qr_generate(
    site: str = SITE_CN,
    *,
    came_from: str | None = None,
    session: dict | None = None,
    tags=None,
    note: str | None = None,
    activate: bool = False,
) -> dict:
    """生成登录二维码：返回给用户扫的登录链接和二维码 PNG 路径，并记下待轮询状态。

    came_from：由哪个站切过来的（防 48007 来回切）；session：复用的预登录会话 Cookie。
    tags/note/activate：扫码成功后写入账号的标签、备注，以及是否设为 active。
    """
    site_norm = _site_or_input(site)
    tags_norm = config.normalize_tags(tags) if tags is not None else []
    note_text = str(note or "").strip()
    extras_given = tags is not None or note is not None or bool(activate)
    if session is None:
        session = _new_session_cookies()
    try:
        with _fresh_http(site_norm, session) as c:
            resp = c.get(QR_GENERATE_URL, params=_passport_params(site_norm))
    except httpx.HTTPError as exc:
        raise NetworkError(f"生成登录二维码失败：{type(exc).__name__}: {exc}",
                           hint="检查网络后重试") from exc
    if resp.status_code == 412:
        raise RiskControlError("生成登录二维码触发风控（HTTP 412）", code=412, hint="稍后再试")
    if resp.status_code >= 400:
        raise NetworkError(f"生成登录二维码失败：HTTP {resp.status_code}", code=resp.status_code)
    try:
        payload = resp.json()
    except ValueError as exc:
        raise ApiError("登录二维码接口返回了非 JSON 内容") from exc
    if payload.get("code") != 0:
        raise ApiError(f"生成登录二维码失败（{payload.get('code')}：{payload.get('message')}）",
                       code=payload.get("code"), detail=payload)
    data = payload.get("data") or {}
    key = data.get("qrcode_key")
    url = data.get("url")
    if not key or not url:
        raise ApiError("登录二维码接口返回缺少 qrcode_key / url")

    config.save_pending_qr(
        key, url, site=site_norm, came_from=came_from, session=session,
        tags=tags_norm, note=note_text, activate=bool(activate),
    )

    png_path_str = None
    try:
        import qrcode  # 延迟导入：只有扫码登录才需要
        png_path = config.qr_png_path()
        img = qrcode.make(url)
        img.save(str(png_path))
        try:
            import os
            os.chmod(png_path, 0o600)
        except OSError:
            pass
        png_path_str = str(png_path)
    except Exception:
        png_path_str = None

    label = _SITE_LABEL[site_norm]
    out = {
        "ok": True,
        "action": "login_qr",
        "site": site_norm,
        "login_url": url,
        "qr_png_path": png_path_str,
        "expires_in_seconds": 180,
        "next": (
            f"把 login_url（或 qr_png_path 图片）发给用户，用「{label}」B 站 App 扫码并在手机上确认；"
            "然后执行 bili-muse login poll --wait 120。"
            "如果账号其实属于另一个版本（国际版/国内版），poll 会返回 state=switch_site 并自动生成新二维码，"
            "把新码发给用户再扫一次即可"
        ),
    }
    if extras_given:
        out["pending_account"] = {"tags": tags_norm, "note": note_text, "activate": bool(activate)}
    return out


def _poll_once(qrcode_key: str, site: str = SITE_CN, session: dict | None = None) -> dict:
    try:
        with _fresh_http(site, session) as c:
            # poll 与 generate 带同一组站点参数（mobi_app=web_i/web_cn 等）+ 同一个会话
            resp = c.get(QR_POLL_URL, params={**_passport_params(site), "qrcode_key": qrcode_key})
            if resp.status_code == 412:
                raise RiskControlError("轮询登录状态触发风控（HTTP 412）", code=412, hint="稍后再试")
            if resp.status_code >= 400:
                raise NetworkError(f"轮询登录状态失败：HTTP {resp.status_code}", code=resp.status_code)
            try:
                payload = resp.json()
            except ValueError as exc:
                raise ApiError("登录轮询接口返回了非 JSON 内容") from exc

            code = payload.get("code")
            # 错误码 48007：账号属于另一个站点（国内版 ↔ 国际版），前端会切站重新出码
            if code == SWITCH_SITE_CODE:
                return {
                    "state": "switch_site",
                    "to_site": _other_site(site),
                    "message": payload.get("message") or "当前账号暂不支持在本版本登录",
                }
            if code != 0:
                raise ApiError(
                    f"轮询登录状态失败（{code}：{payload.get('message')}）",
                    code=code,
                )
            data = payload.get("data") or {}
            state_code = data.get("code")

            if state_code == SWITCH_SITE_CODE:
                return {
                    "state": "switch_site",
                    "to_site": _other_site(site),
                    "message": data.get("message") or "当前账号暂不支持在本版本登录",
                }
            if state_code == 86101:
                return {"state": "pending_scan", "message": "二维码尚未扫描"}
            if state_code == 86090:
                return {"state": "scanned_wait_confirm", "message": "已扫码，请在手机上确认登录"}
            if state_code == 86038:
                config.clear_pending_qr()
                return {"state": "expired", "message": "二维码已过期，请重新执行 login qr"}
            if state_code != 0:
                raise ApiError(f"未知的扫码登录状态码：{state_code}", code=state_code)

            # 成功：从回调 url 的 query 和本次响应的 Set-Cookie 里汇总 Cookie
            cookies: dict[str, str] = {}
            parsed = urllib.parse.urlparse(data.get("url") or "")
            for k, vals in urllib.parse.parse_qs(parsed.query).items():
                if vals:
                    cookies[k] = vals[0]
            for ck in c.cookies.jar:
                if ck.value:
                    cookies[ck.name] = ck.value
            cookies = {k: v for k, v in cookies.items() if k in config.COOKIE_WHITELIST and v}
            missing = [k for k in _REQUIRED_COOKIES if not cookies.get(k)]
            if missing:
                raise ApiError(
                    "扫码成功但未拿到完整的登录 Cookie（缺少 " + "、".join(missing) + "）",
                    hint="B 站登录流程可能已调整，可改用 login cookie 导入浏览器 Cookie",
                )
            # 关键：国际版登录态必须保留 user_site=OVERSEAS，后续接口请求都会带上它
            if site == SITE_INTL:
                cookies["user_site"] = config.SITE_COOKIE_VALUE[SITE_INTL]
            else:
                cookies.pop("user_site", None)
            client = BiliClient(cookies, site=site)
            try:
                info = fetch_self_info(client)
                cookies = enrich_cookies(client, cookies, info)
            finally:
                client.close()
            if site == SITE_INTL:
                cookies["user_site"] = config.SITE_COOKIE_VALUE[SITE_INTL]
            pending = config.load_pending_qr() or {}
            pending_tags = pending.get("tags") or None
            pending_note = pending.get("note")
            pending_note = pending_note if pending_note not in (None, "") else None
            pending_activate = bool(pending.get("activate"))
            path = config.save_creds(
                cookies, info, site=site,
                tags=pending_tags, note=pending_note, activate=pending_activate,
            )
            config.clear_pending_qr()
            aid = config.account_id_of(info, cookies)
            acct = config.find_account(aid)
            out = {
                "state": "confirmed",
                "message": "登录成功",
                "site": site,
                "user": info,
                "credential_file": str(path),
            }
            if acct:
                out["account"] = config.account_brief(acct)
            return out
    except httpx.HTTPError as exc:
        raise NetworkError(f"轮询登录状态失败：{type(exc).__name__}: {exc}",
                           hint="检查网络后重试") from exc


def _pending_login_extras(pending: dict | None) -> dict:
    pending = pending or {}
    extras: dict = {}
    if pending.get("tags"):
        extras["tags"] = list(pending.get("tags") or [])
    if pending.get("note") not in (None, ""):
        extras["note"] = str(pending.get("note"))
    if pending.get("activate"):
        extras["activate"] = True
    return extras


def _switch_site_result(
    current_site: str,
    to_site: str,
    session: dict | None = None,
    extras: dict | None = None,
) -> dict:
    """收到 48007 后，按对方站点自动重新出码（保留预登录会话与待写入的账号选项），让用户再扫一次。"""
    if extras:
        fresh = qr_generate(to_site, came_from=current_site, session=session, **extras)
    else:
        fresh = qr_generate(to_site, came_from=current_site, session=session)
    from_label = _SITE_LABEL[current_site]
    to_label = _SITE_LABEL[to_site]
    out = {
        "ok": True,
        "action": "login_poll",
        "state": "switch_site",
        "from_site": current_site,
        "to_site": to_site,
        "message": (
            f"该账号属于{to_label}，{from_label}页面不支持（48007：当前账号暂不支持在本版本登录）；"
            f"已自动切到{to_label}登录二维码，请用户用「{to_label}」App 再扫一次并确认"
        ),
        "login_url": fresh["login_url"],
        "qr_png_path": fresh["qr_png_path"],
        "expires_in_seconds": fresh["expires_in_seconds"],
        "next": (
            "把新的 login_url / qr_png_path 发给用户再扫一次并确认；"
            "然后重新执行 bili-muse login poll --wait 120"
        ),
    }
    if extras:
        out["pending_account"] = {
            "tags": list(extras.get("tags") or []),
            "note": extras.get("note") or "",
            "activate": bool(extras.get("activate")),
        }
    return out


def qr_poll(wait_seconds: float = 0.0, interval: float = 2.0) -> dict:
    pending = config.load_pending_qr()
    if not pending or not pending.get("qrcode_key"):
        raise InputError("没有待完成的扫码登录，请先执行 bili-muse login qr")

    key = pending["qrcode_key"]
    try:
        site = normalize_site(pending.get("site") or SITE_CN)
    except ValueError:
        site = SITE_CN
    came_from = pending.get("came_from")
    session = pending.get("session") or None
    extras = _pending_login_extras(pending)
    deadline = time.time() + max(0.0, float(wait_seconds or 0))
    last: dict = {"state": "pending_scan", "message": "等待扫码"}
    while True:
        last = _poll_once(key, site, session)
        if last["state"] == "switch_site":
            to_site = last["to_site"]
            if came_from and to_site == came_from:
                # 已经切过一次站、又被 48007 打回原站：停止自动切换，避免死循环
                config.clear_pending_qr()
                return {
                    "ok": True,
                    "action": "login_poll",
                    "state": "site_loop",
                    "site": site,
                    "message": (
                        f"已从{_SITE_LABEL[came_from]}切到{_SITE_LABEL[site]}并重新出码，"
                        "但 B 站仍返回 48007（当前账号暂不支持在本版本登录）；"
                        "自动切站已停止，避免来回跳。当前未登录。"
                    ),
                    "hint": (
                        "① 确认用户扫码用的 App 版本与账号匹配（国际版账号用国际版 App，国内版账号用国内版 App）；"
                        "② 如果该国际版账号无法通过扫码登录网页版，请在浏览器打开 "
                        "https://www.bilibili.com/?site=OVERSEAS&lang=en 手动登录后，"
                        "导出 .bilibili.com 下的 Cookie（SESSDATA、bili_jct、DedeUserID、DedeUserID__ckMd5、user_site=OVERSEAS），"
                        "用 bili-muse login cookie --site intl 导入；"
                        "③ Cookie 导入仍不行就说明该账号暂不支持网页/接口登录。"
                    ),
                }
            # 国内版码被国际版账号扫到（或反过来）：自动换站重新出码，立即返回让用户再扫
            return _switch_site_result(site, to_site, session, extras)
        if last["state"] in ("confirmed", "expired"):
            break
        if time.time() >= deadline:
            break
        time.sleep(max(0.2, min(float(interval), deadline - time.time())))

    out = {"ok": True, "action": "login_poll", "site": site}
    out.update(last)
    if last["state"] in ("pending_scan", "scanned_wait_confirm"):
        if float(wait_seconds or 0) > 0:
            out["timed_out"] = True
            out["message"] = last.get("message", "") + "（等待超时，尚未完成登录；可再次执行 login poll）"
    return out


# ---------- 人工验证码 / 密码登录 / 手机短信验证码登录 ----------
#
# 说明（2026-12 对 passport.bilibili.com/pc/passport/login 前端与真实接口的核对）：
#   - 官方网页登录页只有「密码登录」(pwd) 与「短信验证码登录」(sms) 两个标签，不存在邮箱验证码登录；
#   - 国际版（site=OVERSEAS）密码登录的 username 字段文案是 “Please enter email or phone”，
#     与国内版共用同一个 POST /x/passport-login/web/login；密码需用 /x/passport-login/web/key
#     返回的 hash + RSA 公钥（PKCS#1 v1.5）加密后再提交；
#   - 短信发码 POST /x/passport-login/web/sms/send，返回一次性 captcha_key；
#     短信登录 POST /x/passport-login/web/login/sms；
#   - 两个入口都强制极验（geetest）；本工具不自动破解、不绕过验证码，只把用户在本地辅助页
#     人工完成后得到的参数原样透传；缺少参数或接口返回 -105 时抛 CaptchaRequiredError。

_CN_MOBILE_RE = re.compile(r"^1[3-9]\d{9}$")
_CID_RE = re.compile(r"^\d{1,4}$")
_TEL_RE = re.compile(r"^\d{1,15}$")
_SMS_CODE_RE = re.compile(r"^\d{6}$")


def _redact(text, *secrets) -> str:
    """把服务端返回消息里可能回显的敏感值替换掉（输出/错误里绝不出现密码、邮箱、手机号、验证码）。"""
    out = str(text or "")
    for secret in secrets:
        s = str(secret or "")
        if len(s) >= 2:
            out = out.replace(s, "***")
        quoted = urllib.parse.quote(s, safe="")
        if len(quoted) >= 2 and quoted != s:
            out = out.replace(quoted, "***")
    return out


def mask_phone(tel: str, cid: str = "86") -> str:
    """手机号脱敏展示；任何输出/错误都只能出现这个形式。"""
    text = str(tel or "")
    if len(text) >= 7:
        return text[:3] + "*" * (len(text) - 7) + text[-4:]
    if len(text) >= 3:
        return text[:1] + "*" * (len(text) - 2) + text[-1:]
    return "*" * len(text)


def _normalize_cid(cid: str | None) -> str:
    text = str(cid if cid is not None else "86").strip().lstrip("+")
    if not text:
        text = "86"
    if not _CID_RE.fullmatch(text):
        raise InputError(
            "区号格式不正确",
            hint="--cid 只填国家/地区区号数字（不含 +），例如 86（中国大陆，默认）、852（香港）、1（美国）",
        )
    return text


def _validate_phone(tel: str | None, cid: str) -> str:
    text = str(tel or "").strip()
    if not text or not _TEL_RE.fullmatch(text):
        raise InputError(
            "手机号格式不正确",
            hint="只填数字（不含 +、空格、横线），最长 15 位",
        )
    if cid == "86" and not _CN_MOBILE_RE.fullmatch(text):
        raise InputError(
            "手机号格式不正确",
            hint="区号 86 时需为 11 位中国大陆手机号（1[3-9] 开头）；非大陆号码请传对应 --cid",
        )
    return text


def _encrypt_password(password: str, hash_prefix: str, public_key_pem: str) -> str:
    """复刻官方前端：RSA PKCS#1 v1.5 加密 (hash + 明文密码)，再 base64。"""
    from Cryptodome.Cipher import PKCS1_v1_5
    from Cryptodome.PublicKey import RSA

    key = RSA.import_key(public_key_pem)
    cipher = PKCS1_v1_5.new(key)
    ciphertext = cipher.encrypt((str(hash_prefix) + str(password)).encode("utf-8"))
    return base64.b64encode(ciphertext).decode("ascii")


def _captcha_required_error(
    site: str,
    *,
    missing: list[str] | None = None,
    server_message: str | None = None,
    code=None,
) -> CaptchaRequiredError:
    label = _SITE_LABEL.get(site, site)
    if server_message:
        msg = f"B 站要求完成人工验证码后才能继续（{server_message}）"
        why = f"服务端拒绝了当前验证码参数（{server_message}）；验证码一次性有效，可能已过期或已被使用。"
    else:
        msg = f"需要先完成人工验证码（{label}）"
        names = "、".join(missing or []) or "captcha_* 参数"
        why = f"缺少 {names}。本工具不自动破解、不绕过验证码。"
    hint = (
        f"{why}请先执行 bili-muse login captcha --site {site}（MCP 工具 login_captcha），"
        "让用户在浏览器打开返回的 helper_html_path，人工完成极验/图形验证码，"
        "再把页面给出的 captcha_* 参数传给本命令（login password 或 login sms-send --yes）。"
    )
    return CaptchaRequiredError(msg, code=code, hint=hint)


def _clean_opt(value) -> str:
    return str(value).strip() if value is not None else ""


def _infer_captcha_type(captcha: dict) -> str:
    ctype = _clean_opt(captcha.get("captcha_type")).lower()
    if ctype:
        return ctype
    if _clean_opt(captcha.get("captcha_lot_number")) or _clean_opt(captcha.get("captcha_pass_token")):
        return "geetest4"
    if _clean_opt(captcha.get("captcha_image_code")):
        return "img"
    return "geetest"


def _captcha_form_fields(captcha: dict | None, site: str) -> tuple[dict, str]:
    """把统一的 captcha_* 参数映射成 B 站登录/发码表单里的验证码字段。

    缺少参数时抛 CaptchaRequiredError（不发起网络请求）；类型非法抛 InputError。
    """
    c = captcha if isinstance(captcha, dict) else {}
    ctype = _infer_captcha_type(c)
    if ctype not in _CAPTCHA_FIELDS:
        raise InputError(
            f"不支持的验证码类型：{ctype}",
            hint="--captcha-type 只支持 geetest / geetest4 / img",
        )
    token = _clean_opt(c.get("captcha_token"))
    if not token:
        raise _captcha_required_error(site, missing=["captcha_token"])
    missing = [
        key for key in _CAPTCHA_FIELDS[ctype]
        if not _clean_opt(c.get(key))
    ]
    if missing:
        raise _captcha_required_error(site, missing=missing)
    values = {key: _clean_opt(c.get(key)) for key in CAPTCHA_KEYS}
    if ctype == "geetest":
        return {
            "token": token,
            "validate": values["captcha_validate"],
            "seccode": values["captcha_seccode"],
            "challenge": values["captcha_challenge"],
        }, ctype
    if ctype == "geetest4":
        return {
            "token": token,
            "lot_number": values["captcha_lot_number"],
            "captcha_output": values["captcha_output"],
            "pass_token": values["captcha_pass_token"],
            "gen_time": values["captcha_gen_time"],
        }, ctype
    return {"token": token, "captcha": values["captcha_image_code"]}, ctype


def _session_cookies_from_client(client, fallback: dict | None = None) -> dict:
    """把 passport 会话里服务端新下发的辅助 Cookie（buvid3/buvid4/b_nut 等）写回预登录会话。

    不保存 user_site（由 _fresh_http 按站点统一注入），也不含任何账号凭证。
    """
    out: dict[str, str] = {}
    try:
        jar = client.cookies.jar
        for ck in jar:
            name = getattr(ck, "name", None)
            value = getattr(ck, "value", None)
            if name and value and name != "user_site":
                out[str(name)] = str(value)
    except AttributeError:
        return dict(fallback or {})
    return out or dict(fallback or {})


def _session_for_captcha(token: str, site: str) -> dict | None:
    """同一次预请求保存的会话（buvid3/buvid4/b_nut）优先复用，尽量贴近官方页面行为。"""
    pending = config.load_pending_login() or {}
    if (
        pending.get("kind") == "captcha"
        and pending.get("token") == token
        and pending.get("site") == site
        and isinstance(pending.get("session"), dict)
    ):
        return dict(pending["session"])
    return None


def _clear_pending_captcha(token: str) -> None:
    pending = config.load_pending_login() or {}
    if pending.get("kind") == "captcha" and pending.get("token") == token:
        config.clear_pending_login()


def _check_captcha_site(token: str, site: str) -> None:
    """明显拿另一个站点预请求的 token 时直接提示，不浪费一次性验证码。"""
    pending = config.load_pending_login() or {}
    if (
        pending.get("kind") == "captcha"
        and pending.get("token") == token
        and pending.get("site")
        and pending.get("site") != site
    ):
        issued_for = pending.get("site")
        raise InputError(
            f"该验证码是为{_SITE_LABEL.get(issued_for, issued_for)}预请求的，不能用于{_SITE_LABEL.get(site, site)}",
            hint=f"请重新执行 bili-muse login captcha --site {site}（MCP 工具 login_captcha site={site}）后再完成验证",
        )


def _reject_phone_in_account_extras(tel: str, tags, note: str | None) -> None:
    """标签/备注会被写入 accounts.json：误把完整手机号写进去时直接拒绝（避免落盘敏感值）。"""
    for tag in tags or []:
        if tel and tel in str(tag):
            raise InputError(
                "标签里不能包含完整手机号",
                hint="请去掉标签里的手机号，或改用脱敏写法（如 138****8000）",
            )
    if note and tel and tel in str(note):
        raise InputError(
            "备注里不能包含完整手机号",
            hint="请去掉备注里的手机号，或改用脱敏写法（如 138****8000）",
        )


def _passport_json(resp, what: str) -> dict:
    if resp.status_code == 412:
        raise RiskControlError(f"{what}触发风控（HTTP 412）", code=412, hint="稍后再试；不要连续重试")
    if resp.status_code >= 400:
        raise NetworkError(f"{what}失败：HTTP {resp.status_code}", code=resp.status_code)
    try:
        payload = resp.json()
    except ValueError as exc:
        raise ApiError(f"{what}接口返回了非 JSON 内容（可能被风控页面拦截或接口已变更）") from exc
    if not isinstance(payload, dict):
        raise ApiError(f"{what}接口返回了无法识别的数据结构")
    return payload


def _login_data_or_error(payload: dict, what: str) -> dict:
    data = payload.get("data")
    if not isinstance(data, dict) or not data:
        raise ApiError(
            f"{what}返回异常（code=0 但 data 为空）",
            code=0,
            hint="可能账号、密码或验证码不正确，或 B 站调整了登录接口；请核对后重试，不要连续重试",
        )
    return data


def _verification_result(action: str, site: str, data: dict) -> dict:
    """data.status != 0：B 站要求二次验证（不落 Cookie、不保存任何凭据）。"""
    url = data.get("url")
    if url:
        message = (
            "B 站要求进一步安全验证，当前未登录、未保存任何 Cookie；"
            "请在浏览器打开 verification_url 完成安全验证。本工具不会自动完成二次验证，"
            "验证后可用 login cookie 导入浏览器里的 Cookie。"
        )
    else:
        message = (
            "B 站登录返回了需要进一步处理的 state（data.status 不为 0），当前未登录、未保存任何 Cookie；"
            "B 站未返回 verification_url，请稍后在官方登录页重试，或改用 login cookie 导入。"
        )
    return {
        "ok": True,
        "action": action,
        "site": site,
        "logged_in": False,
        "state": "verification_required",
        "verification_url": str(url) if url else None,
        "status": data.get("status"),
        "message": message,
    }


def _collect_login_cookies(client, data: dict) -> dict:
    """从成功回调 data.url 的 query 与本次 HTTP 会话的 Set-Cookie 汇总登录 Cookie（与扫码一致）。"""
    cookies: dict[str, str] = {}
    parsed = urllib.parse.urlparse(str(data.get("url") or ""))
    for k, vals in urllib.parse.parse_qs(parsed.query).items():
        if vals:
            cookies[k] = vals[0]
    for ck in client.cookies.jar:
        if ck.value:
            cookies[ck.name] = ck.value
    return {k: v for k, v in cookies.items() if k in config.COOKIE_WHITELIST and v}


def _finish_login(
    cookies: dict,
    site: str,
    *,
    action: str,
    tags=None,
    note: str | None = None,
    activate: bool = False,
) -> dict:
    cookies = {k: v for k, v in (cookies or {}).items() if k in config.COOKIE_WHITELIST and v}
    missing = [k for k in _REQUIRED_COOKIES if not cookies.get(k)]
    if missing:
        raise ApiError(
            "登录成功但未拿到完整的登录 Cookie（缺少 " + "、".join(missing) + "）",
            hint="B 站登录流程可能已调整，可改用 login cookie 导入浏览器 Cookie",
        )
    if site == SITE_INTL:
        cookies["user_site"] = config.SITE_COOKIE_VALUE[SITE_INTL]
    else:
        cookies.pop("user_site", None)
    client = BiliClient(cookies, site=site)
    try:
        info = fetch_self_info(client)
        cookies = enrich_cookies(client, cookies, info)
    finally:
        client.close()
    if site == SITE_INTL:
        cookies["user_site"] = config.SITE_COOKIE_VALUE[SITE_INTL]
    path = config.save_creds(cookies, info, site=site, tags=tags, note=note, activate=bool(activate))
    aid = config.account_id_of(info, cookies)
    acct = config.find_account(aid)
    out = {
        "ok": True,
        "action": action,
        "logged_in": True,
        "site": site,
        "user": info,
        "credential_file": str(path),
    }
    if acct:
        out["account"] = config.account_brief(acct)
    return out


def _html_json(obj) -> str:
    return (
        json.dumps(obj, ensure_ascii=False)
        .replace("&", "\\u0026")
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
    )


_CAPTCHA_HTML_TEMPLATE = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>bili-muse 人工验证码 · __SITE_LABEL__</title>
<style>
  body { font-family: system-ui, -apple-system, "Segoe UI", "Microsoft YaHei", sans-serif; background: #f5f6f8; color: #1f2329; margin: 0; padding: 24px; }
  main { max-width: 720px; margin: 0 auto; background: #fff; border-radius: 10px; padding: 22px 24px; box-shadow: 0 2px 12px rgba(0,0,0,.06); }
  h1 { font-size: 20px; margin: 0 0 10px; }
  p { line-height: 1.6; font-size: 14px; }
  .warn { background: #fff8e6; border: 1px solid #f0c36d; color: #734d00; border-radius: 8px; padding: 10px 14px; margin: 12px 0; font-size: 13px; line-height: 1.5; }
  #actions { margin: 14px 0; display: flex; gap: 10px; flex-wrap: wrap; }
  #widget { margin: 14px 0; min-height: 44px; }
  #imgbox { margin: 14px 0; }
  #capimg { display: block; max-width: 100%; border: 1px solid #d0d7de; border-radius: 6px; margin-bottom: 10px; background: #fafbfc; }
  input { font-size: 16px; padding: 6px 10px; width: 160px; }
  button { font-size: 14px; padding: 7px 14px; border-radius: 6px; border: 1px solid #1e80ff; background: #1e80ff; color: #fff; cursor: pointer; }
  button:disabled { opacity: 0.6; cursor: not-allowed; }
  button.secondary { background: #fff; color: #1e80ff; }
  button#copy { margin-top: 8px; }
  #status { color: #57606a; }
  pre { background: #0d1117; color: #d6e2f0; padding: 14px; border-radius: 8px; overflow: auto; font-size: 13px; line-height: 1.5; user-select: all; }
</style>
</head>
<body>
<main>
  <h1>bili-muse 人工验证码 · __SITE_LABEL__</h1>
  <div class="warn">
    <strong>注意：</strong>本页必须在运行 <code>bili-muse</code> 的<strong>同一台机器、同一个浏览器</strong>打开，切勿作为附件转发到手机或其他设备（跨 IP 或聊天软件预览预加载会提前消耗一次性 challenge，触发 <code>old challenge</code>）。如需在手机端完成登录，请改用 <code>bili-muse login qr</code> 扫码登录。
  </div>
  <p>本页只用于人工完成 B 站登录所需的极验/图形验证码。完成验证后，复制下方 JSON 里的 <code>captcha_*</code> 参数传回给 bili-muse（本地服务模式下会自动回传）；本页不会读取或发送任何 Cookie。验证码一次性有效。</p>
  <div id="actions">
    <button id="start" type="button">开始验证</button>
    <button id="refresh" type="button" class="secondary" hidden>重新获取新验证码</button>
  </div>
  <div id="widget"></div>
  <div id="imgbox" hidden>
    <img id="capimg" alt="图形验证码">
    <div>
      <input id="capcode" type="text" inputmode="text" autocomplete="off" maxlength="5" placeholder="输入图中 5 位字符">
      <button id="imgsubmit" type="button">生成参数</button>
    </div>
  </div>
  <p id="status">请点击「开始验证」加载验证码组件（避免预览预加载提前消耗 challenge）。</p>
  <pre id="out" hidden></pre>
  <button id="copy" type="button" hidden>复制参数 JSON</button>
  <noscript><p>需要启用 JavaScript 才能加载验证码组件；也可直接在浏览器登录官方登录页后导出 Cookie，用 login cookie 导入。</p></noscript>
</main>
<script id="bili-muse-cfg" type="application/json">__CFG_JSON__</script>
<script>
(function () {
  var cfg = JSON.parse(document.getElementById("bili-muse-cfg").textContent);
  var out = document.getElementById("out");
  var status = document.getElementById("status");
  var copyBtn = document.getElementById("copy");
  var startBtn = document.getElementById("start");
  var refreshBtn = document.getElementById("refresh");
  var box = document.getElementById("imgbox");
  var img = document.getElementById("capimg");
  var input = document.getElementById("capcode");
  var imgSubmitBtn = document.getElementById("imgsubmit");
  var started = false;
  var activeToken = cfg.token || "";
  var scriptPromises = {};

  function show(obj) {
    var text = JSON.stringify(obj, null, 2);
    out.textContent = text;
    out.hidden = false;
    copyBtn.hidden = false;
    if (cfg.server_mode) {
      status.textContent = "验证完成，正在自动回传给 bili-muse…";
      fetch("/api/captcha/submit", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: text
      }).then(function (r) {
        return r.json().then(function (data) { return { ok: r.ok, data: data }; });
      }).then(function (res) {
        if (res.ok && res.data && res.data.ok) {
          status.textContent = "验证完成：参数已自动回传给 bili-muse（一次性有效），可关闭本页。";
        } else {
          var msg = (res.data && res.data.error) || "回传失败";
          status.textContent = "验证完成，但自动回传失败（" + msg + "）：请手动复制下方 JSON 传回给 bili-muse。";
        }
      }).catch(function () {
        status.textContent = "验证完成，但自动回传失败：请手动复制下方 JSON 传回给 bili-muse。";
      });
    } else {
      status.textContent = "验证完成：请复制下面的参数 JSON，传回给 bili-muse（一次性有效）。";
    }
  }

  copyBtn.addEventListener("click", function () {
    var text = out.textContent || "";
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(text).then(function () { copyBtn.textContent = "已复制"; });
    } else {
      var range = document.createRange();
      range.selectNodeContents(out);
      var sel = window.getSelection();
      sel.removeAllRanges();
      sel.addRange(range);
      try { document.execCommand("copy"); copyBtn.textContent = "已复制"; } catch (e) {}
    }
  });

  function loadScript(src) {
    if (scriptPromises[src]) return scriptPromises[src];
    scriptPromises[src] = new Promise(function (resolve, reject) {
      var s = document.createElement("script");
      s.src = src;
      s.async = true;
      s.onload = resolve;
      s.onerror = function () {
        delete scriptPromises[src];
        reject(new Error("脚本加载失败：" + src));
      };
      document.head.appendChild(s);
    });
    return scriptPromises[src];
  }

  function errorHint(msg) {
    if (cfg.server_mode) {
      return "极验出错：" + msg + "（可点击「重新获取新验证码」拉取新 challenge 重试）";
    }
    return "极验出错：" + msg + "（challenge 已失效，请重新执行 bili-muse login captcha 生成新页，不要刷新旧页）";
  }

  function fetchNewChallenge() {
    return fetch("/api/captcha/refresh", { method: "POST" }).then(function (r) {
      return r.json().then(function (data) {
        if (!r.ok || !data || !data.ok) {
          throw new Error((data && data.error) || ("HTTP " + r.status));
        }
        return data;
      });
    });
  }

  function mountCaptcha(data) {
    activeToken = data.token || "";
    out.hidden = true;
    copyBtn.hidden = true;
    box.hidden = true;
    if (cfg.server_mode) refreshBtn.hidden = false;

    if (data.captcha_type === "geetest") {
      status.textContent = "正在加载极验组件…";
      loadScript("https://static.geetest.com/static/tools/gt.js").then(function () {
        if (typeof window.initGeetest !== "function") throw new Error("initGeetest 不可用");
        window.initGeetest({
          gt: data.gt, challenge: data.challenge, offline: false, new_captcha: true,
          product: "bind", lang: "zh-cn", https: true
        }, function (captcha) {
          captcha.onReady(function () { status.textContent = "请完成滑块验证…"; captcha.verify(); });
          captcha.onSuccess(function () {
            var v = captcha.getValidate() || {};
            if (!v.geetest_validate || !v.geetest_seccode || !v.geetest_challenge) {
              status.textContent = "极验返回参数不完整，请重试。";
              return;
            }
            show({
              captcha_type: "geetest",
              captcha_token: activeToken,
              captcha_validate: v.geetest_validate,
              captcha_seccode: v.geetest_seccode,
              captcha_challenge: v.geetest_challenge
            });
          });
          captcha.onError(function (e) {
            status.textContent = errorHint((e && (e.msg || e.message)) || "未知错误");
          });
        });
      }).catch(function (e) {
        status.textContent = cfg.server_mode
          ? ("加载极验失败：" + e.message + "。请检查网络后点击「重新获取新验证码」；或在官方登录页手动完成并导出 Cookie。")
          : ("加载极验失败：" + e.message + "。challenge 可能已失效，请重新执行 bili-muse login captcha 生成新页，不要刷新旧页；或在官方登录页手动完成并导出 Cookie。");
      });
    } else if (data.captcha_type === "geetest4") {
      status.textContent = "正在加载极验组件…";
      loadScript("https://static.geetest.com/v4/gt4.js").then(function () {
        if (typeof window.initGeetest4 !== "function") throw new Error("initGeetest4 不可用");
        window.initGeetest4({ captchaId: data.gt, product: "bind", language: "zho", https: true }, function (captcha) {
          captcha.onReady(function () { status.textContent = "请完成滑块验证…"; captcha.showCaptcha(); });
          captcha.onSuccess(function () {
            var v = captcha.getValidate() || {};
            if (!v.lot_number || !v.captcha_output || !v.pass_token || !v.gen_time) {
              status.textContent = "极验返回参数不完整，请重试。";
              return;
            }
            show({
              captcha_type: "geetest4",
              captcha_token: activeToken,
              captcha_lot_number: v.lot_number,
              captcha_output: v.captcha_output,
              captcha_pass_token: v.pass_token,
              captcha_gen_time: v.gen_time
            });
          });
          captcha.onError(function (e) {
            status.textContent = errorHint((e && (e.msg || e.message)) || "未知错误");
          });
        });
      }).catch(function (e) {
        status.textContent = cfg.server_mode
          ? ("加载极验失败：" + e.message + "。请检查网络后点击「重新获取新验证码」；或在官方登录页手动完成并导出 Cookie。")
          : ("加载极验失败：" + e.message + "。challenge 可能已失效，请重新执行 bili-muse login captcha 生成新页，不要刷新旧页；或在官方登录页手动完成并导出 Cookie。");
      });
    } else {
      box.hidden = false;
      status.textContent = "请输入图片中的验证码。";
      img.src = data.image_url;
    }
  }

  imgSubmitBtn.addEventListener("click", function () {
    var code = (input.value || "").trim();
    if (code.length !== 5) { status.textContent = "请输入图片中的 5 位字符。"; return; }
    show({ captcha_type: "img", captcha_token: activeToken, captcha_image_code: code });
  });

  startBtn.addEventListener("click", function () {
    if (started) return;
    started = true;
    startBtn.disabled = true;
    if (cfg.server_mode) {
      status.textContent = "正在从本地服务获取新验证码…";
      fetchNewChallenge().then(mountCaptcha).catch(function (e) {
        started = false;
        startBtn.disabled = false;
        refreshBtn.hidden = false;
        status.textContent = "获取验证码失败：" + e.message + "（可点击「重新获取新验证码」重试）";
      });
    } else {
      mountCaptcha(cfg);
    }
  });

  refreshBtn.addEventListener("click", function () {
    if (!cfg.server_mode) return;
    refreshBtn.disabled = true;
    status.textContent = "正在重新获取新验证码…";
    fetchNewChallenge().then(function (data) {
      refreshBtn.disabled = false;
      mountCaptcha(data);
    }).catch(function (e) {
      refreshBtn.disabled = false;
      status.textContent = "获取新验证码失败：" + e.message;
    });
  });

  if (cfg.server_mode) {
    refreshBtn.hidden = false;
  } else if (cfg.captcha_type === "img") {
    box.hidden = false;
    status.textContent = "请输入图片中的验证码。";
    img.src = cfg.image_url;
  }
})();
</script>
</body>
</html>
"""


def _render_captcha_html(
    *,
    site: str,
    captcha_type: str = "",
    token: str = "",
    gt: str = "",
    challenge: str = "",
    image_url: str | None = None,
    server_mode: bool = False,
) -> str:
    cfg = {
        "site": site,
        "captcha_type": captcha_type,
        "token": token,
        "gt": gt,
        "challenge": challenge,
        "image_url": image_url or "",
        "server_mode": bool(server_mode),
    }
    label = _SITE_LABEL.get(site, site)
    return (
        _CAPTCHA_HTML_TEMPLATE
        .replace("__SITE_LABEL__", label)
        .replace("__CFG_JSON__", _html_json(cfg))
    )


def _fetch_captcha_challenge(site_norm: str) -> dict:
    """向 B 站官方接口预请求一次验证码，并把临时会话/token 写入 pending_login.json。"""
    session = _new_session_cookies()
    what = "获取登录验证码"
    try:
        with _fresh_http(site_norm, session) as c:
            resp = c.get(CAPTCHA_URL, params={**_passport_params(site_norm), "source": CAPTCHA_SOURCE})
            session = _session_cookies_from_client(c, session)
    except httpx.HTTPError as exc:
        raise NetworkError(f"{what}失败：{type(exc).__name__}: {exc}", hint="检查网络后重试") from exc
    payload = _passport_json(resp, what)
    code = payload.get("code")
    if code != 0:
        raise ApiError(
            f"{what}失败（{code}：{_redact(payload.get('message') or payload.get('msg'))}）",
            code=code,
        )
    data = payload.get("data")
    if not isinstance(data, dict):
        raise ApiError(f"{what}返回异常：data 不是对象")
    # 兼容旧字段 recaptcha_type/recaptcha_token/gee_*（官方前端 parseData 同样的映射）
    if data.get("recaptcha_type"):
        pre = {
            "type": data.get("recaptcha_type"),
            "token": data.get("recaptcha_token"),
            "geetest": {"challenge": data.get("gee_challenge") or "", "gt": data.get("gee_gt") or ""},
        }
    else:
        pre = data
    ctype = str(pre.get("type") or "").strip().lower()
    token = str(pre.get("token") or "").strip()
    gt_obj = pre.get("geetest") if isinstance(pre.get("geetest"), dict) else {}
    gt = str(gt_obj.get("gt") or "").strip()
    challenge = str(gt_obj.get("challenge") or "").strip()
    if not token:
        raise ApiError(f"{what}返回缺少 token")
    if ctype == "geetest":
        if not gt or not challenge:
            raise ApiError(f"{what}返回缺少 geetest.gt / geetest.challenge")
        image_url = None
    elif ctype == "geetest4":
        if not gt:
            raise ApiError(f"{what}返回缺少 geetest.gt（captchaId）")
        image_url = None
    else:
        # 官方前端把 geetest / geetest4 之外的类型都当图形验证码处理
        # 图片地址同官方 captcha_url：//api.bilibili.com/x/recaptcha/img?_=<rand>&token=<token>（输入 5 位）
        ctype = "img"
        image_url = (
            "https://api.bilibili.com/x/recaptcha/img"
            f"?_={int(time.time() * 1000)}&token={urllib.parse.quote(token, safe='')}"
        )

    config.save_pending_captcha(
        site=site_norm, captcha_type=ctype, token=token, gt=gt, challenge=challenge, session=session,
    )
    return {
        "site": site_norm,
        "captcha_type": ctype,
        "token": token,
        "gt": gt,
        "challenge": challenge,
        "image_url": image_url,
        "session": session,
    }


_SAME_HOST_WARNING = (
    "辅助页必须在运行 bili-muse 的同一台机器、同一个浏览器打开，不要作为附件转发到手机或其他设备"
    "（跨 IP 或预览预加载会导致 old challenge）；若需在手机端完成登录，请改用 bili-muse login qr 扫码登录。"
)


def login_captcha(site: str = SITE_CN) -> dict:
    """预请求一次登录验证码（极验/图形码），保存待用状态并生成本地静态辅助 HTML。

    只调用官方预请求接口；不自动完成、不绕过验证码；辅助页必须在同机浏览器手动打开。
    """
    site_norm = _site_or_input(site)
    got = _fetch_captcha_challenge(site_norm)
    ctype = got["captcha_type"]
    token = got["token"]
    gt = got["gt"]
    challenge = got["challenge"]
    image_url = got["image_url"]

    html_path_str = None
    try:
        html_path = config.captcha_html_path()
        html_path.parent.mkdir(parents=True, exist_ok=True)
        html_path.write_text(
            _render_captcha_html(
                site=site_norm, captcha_type=ctype, token=token, gt=gt,
                challenge=challenge, image_url=image_url, server_mode=False,
            ),
            encoding="utf-8",
        )
        try:
            os.chmod(html_path, 0o600)
        except OSError:
            pass
        html_path_str = str(html_path)
    except OSError:
        html_path_str = None

    if html_path_str:
        how = (
            "在运行 bili-muse 的同一台机器、同一个浏览器打开 helper_html_path（切勿转发到手机/其他设备），"
            "点击「开始验证」并人工完成滑块/图形验证码后，把页面显示的整段参数 JSON（captcha_* 字段）交给调用方；"
            "也可以改用 bili-muse login captcha --serve 启动本地服务自动刷新 challenge；"
        )
    else:
        how = (
            "本地辅助页写入失败（helper_html_path 为 null）；请检查状态目录写权限后重试 login captcha，"
            "或让用户在官方登录页手动登录后用 login cookie 导入；"
        )
    out = {
        "ok": True,
        "action": "login_captcha",
        "site": site_norm,
        "captcha_type": ctype,
        "captcha_token": token,
        "helper_html_path": html_path_str,
        "same_host_required": True,
        "warning": _SAME_HOST_WARNING,
        "next": (
            how
            + "然后把这些参数传给 bili-muse login password（国际版）或 bili-muse login sms-send --yes（国内版短信）。"
            "验证码一次性有效，过期、报 old challenge 或 captcha_required 时请重新执行 login captcha，不要刷新旧页。"
            "跨设备登录请改用 bili-muse login qr 扫码。本工具不自动破解、不绕过验证码。"
        ),
    }
    if ctype in ("geetest", "geetest4"):
        out["captcha_gt"] = gt
        out["captcha_challenge"] = challenge if ctype == "geetest" else ""
    if image_url:
        out["captcha_image_url"] = image_url
    return out


class CaptchaHelperServer(http.server.ThreadingHTTPServer):
    """本地 HTTP 验证码辅助服务：每次开始/重试由服务端现拉新 challenge，避免 old challenge。"""

    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, site: str, *, host: str = "127.0.0.1", port: int = 0):
        self.site_norm = _site_or_input(site)
        self.submitted: dict | None = None
        self.submitted_event = threading.Event()
        super().__init__((host, int(port)), _CaptchaHelperHandler)

    @property
    def url(self) -> str:
        host, port = self.server_address[:2]
        return f"http://{host}:{port}/"


class _CaptchaHelperHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, format, *args):  # noqa: A002 - 禁止往 stderr 刷 HTTP 请求日志
        return

    def _send_json(self, status: int, obj: dict) -> None:
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _send_html(self, status: int, html: str) -> None:
        raw = html.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):  # noqa: N802
        path = urllib.parse.urlparse(self.path).path
        srv: CaptchaHelperServer = self.server  # type: ignore[assignment]
        if path in ("/", "/index.html"):
            html = _render_captcha_html(site=srv.site_norm, server_mode=True)
            self._send_html(200, html)
            return
        if path == "/health":
            self._send_json(200, {"ok": True})
            return
        self._send_json(404, {"ok": False, "error": "not found"})

    def do_POST(self):  # noqa: N802
        path = urllib.parse.urlparse(self.path).path
        srv: CaptchaHelperServer = self.server  # type: ignore[assignment]
        if path == "/api/captcha/refresh":
            try:
                got = _fetch_captcha_challenge(srv.site_norm)
            except BiliMuseError as exc:
                self._send_json(502, {"ok": False, "error": exc.message})
                return
            except Exception as exc:
                self._send_json(500, {"ok": False, "error": f"{type(exc).__name__}: {exc}"})
                return
            self._send_json(200, {
                "ok": True,
                "site": got["site"],
                "captcha_type": got["captcha_type"],
                "token": got["token"],
                "gt": got["gt"],
                "challenge": got["challenge"],
                "image_url": got["image_url"] or "",
            })
            return

        if path == "/api/captcha/submit":
            try:
                length = int(self.headers.get("Content-Length") or "0")
            except ValueError:
                length = 0
            if length <= 0 or length > 65536:
                self._send_json(400, {"ok": False, "error": "无效的请求体长度"})
                return
            try:
                body = json.loads(self.rfile.read(length).decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                self._send_json(400, {"ok": False, "error": "请求体不是合法 JSON"})
                return
            if not isinstance(body, dict):
                self._send_json(400, {"ok": False, "error": "请求体必须是 JSON 对象"})
                return
            try:
                _captcha_form_fields(body, srv.site_norm)
            except BiliMuseError as exc:
                self._send_json(400, {"ok": False, "error": exc.message})
                return
            cleaned = {k: body[k] for k in CAPTCHA_KEYS if k in body and body[k] is not None}
            srv.submitted = cleaned
            srv.submitted_event.set()
            self._send_json(200, {"ok": True})
            return

        self._send_json(404, {"ok": False, "error": "not found"})


def serve_login_captcha(
    site: str = SITE_CN,
    *,
    host: str = "127.0.0.1",
    port: int = 0,
    timeout: float = 300.0,
) -> dict:
    """启动本地 HTTP 辅助服务，等待用户在同机浏览器完成人工验证码并自动回传参数。"""
    site_norm = _site_or_input(site)
    wait_s = float(timeout or 0)
    if wait_s <= 0:
        raise InputError("timeout 必须大于 0")

    srv = CaptchaHelperServer(site_norm, host=host, port=port)
    url = srv.url
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        sys.stderr.write(
            f"bili-muse captcha 服务已启动：{url}\n"
            "请在运行 bili-muse 的同一台机器浏览器中打开该地址并点击「开始验证」（勿转发到其他设备）。\n"
        )
        sys.stderr.flush()
        ok = srv.submitted_event.wait(timeout=wait_s)
        if not ok or srv.submitted is None:
            raise ApiError(
                f"等待人工验证码提交超时（{int(wait_s)} 秒）",
                hint="重新执行 bili-muse login captcha --serve 并在浏览器打开提示的本地 URL 完成验证",
            )
        return {
            "ok": True,
            "action": "login_captcha",
            "mode": "server",
            "site": site_norm,
            "url": url,
            "same_host_required": True,
            "warning": _SAME_HOST_WARNING,
            "captcha": srv.submitted,
            "captcha_type": srv.submitted.get("captcha_type"),
            "captcha_token": srv.submitted.get("captcha_token"),
            "next": "请把 captcha 中的参数传给 bili-muse login password（国际版）或 bili-muse login sms-send --yes（国内版短信）。",
        }
    finally:
        srv.shutdown()
        srv.server_close()


def login_password(
    site: str = SITE_INTL,
    *,
    username: str,
    password: str,
    captcha: dict | None = None,
    tags=None,
    note: str | None = None,
    activate: bool = False,
) -> dict:
    """密码登录（国际版默认）：username 填邮箱或手机号（国内版同一接口可用 --site cn）。

    真实流程：GET /x/passport-login/web/key -> RSA PKCS#1 v1.5 加密 hash+password ->
    POST /x/passport-login/web/login（表单带人工验证码参数）。绝不回显/落盘密码、邮箱、手机号。
    """
    site_norm = _site_or_input(site)
    username_text = str(username or "").strip()
    password_text = str(password or "")
    if not username_text:
        raise InputError(
            "缺少登录用户名（国际版填邮箱或手机号）",
            hint="传 --username，或设置环境变量 BILI_MUSE_USERNAME",
        )
    if not password_text:
        raise InputError(
            "缺少登录密码",
            hint="用环境变量 BILI_MUSE_PASSWORD、标准输入（--password-stdin）或在交互终端输入；不要把密码写在命令参数里",
        )
    captcha_fields, _ctype = _captcha_form_fields(captcha, site_norm)
    token = captcha_fields["token"]
    _check_captcha_site(token, site_norm)
    session = _session_for_captcha(token, site_norm) or _new_session_cookies()
    tags_norm = config.normalize_tags(tags) if tags is not None else None
    note_val = str(note).strip() if note is not None else None
    what = "密码登录"
    try:
        with _fresh_http(site_norm, session) as c:
            key_resp = c.get(LOGIN_KEY_URL, params={"_": str(int(time.time() * 1000))})
            key_payload = _passport_json(key_resp, "获取登录加密公钥")
            key_code = key_payload.get("code")
            if key_code != 0:
                raise ApiError(
                    "获取登录加密公钥失败（{}：{}）".format(
                        key_code,
                        _redact(
                            key_payload.get("message") or key_payload.get("msg"),
                            username_text, password_text,
                        ),
                    ),
                    code=key_code,
                )
            key_data = key_payload.get("data") if isinstance(key_payload.get("data"), dict) else {}
            hash_prefix = str(key_data.get("hash") or "").strip()
            public_key = str(key_data.get("key") or "").strip()
            if not hash_prefix or not public_key:
                raise ApiError("登录加密公钥返回不完整（缺少 hash 或 key）")
            try:
                encrypted_password = _encrypt_password(password_text, hash_prefix, public_key)
            except Exception as exc:
                raise ApiError(
                    "密码加密失败",
                    hint="确认已安装 pycryptodomex（pip install pycryptodomex）；若仍失败可能是登录接口变更",
                ) from exc
            form = {
                "source": LOGIN_SOURCE,
                "username": username_text,
                "password": encrypted_password,
                "go_url": "",
                **captcha_fields,
            }
            resp = c.post(LOGIN_URL, data=form)
            # 验证码已提交给服务端（一次性），无论响应如何都清掉待用的 captcha 状态
            _clear_pending_captcha(token)
            payload = _passport_json(resp, what)
            code = payload.get("code")
            server_msg = _redact(
                payload.get("message") or payload.get("msg") or "",
                username_text, password_text,
            )
            if code == CAPTCHA_ERROR_CODE:
                raise _captcha_required_error(
                    site_norm, server_message=server_msg or "验证码错误", code=CAPTCHA_ERROR_CODE,
                )
            if code != 0:
                raise ApiError(
                    f"密码登录失败（{code}：{server_msg or 'B 站返回错误'}）",
                    code=code,
                    hint="账号或密码错误、账号被限制等由 B 站返回；不要连续重试以免触发风控",
                )
            data = _login_data_or_error(payload, what)
            if data.get("status") != 0:
                return _verification_result("login_password", site_norm, data)
            cookies = _collect_login_cookies(c, data)
    except httpx.HTTPError as exc:
        raise NetworkError(f"{what}失败：{type(exc).__name__}: {exc}", hint="检查网络后重试") from exc
    return _finish_login(
        cookies, site_norm, action="login_password",
        tags=tags_norm, note=note_val, activate=bool(activate),
    )


def sms_send(
    tel: str,
    *,
    site: str = SITE_CN,
    cid: str = "86",
    captcha: dict | None = None,
    yes: bool = False,
    tags=None,
    note: str | None = None,
    activate: bool = False,
) -> dict:
    """国内版手机短信验证码登录：第一步发送短信验证码。

    真实短信有副作用：yes=False 只预演（脱敏手机号，不访问网络、不要求验证码参数）；
    yes=True 才带人工极验参数调用 POST /x/passport-login/web/sms/send 并保存待用的 captcha_key。
    """
    site_norm = _site_or_input(site)
    if site_norm != SITE_CN:
        raise InputError(
            "短信验证码登录仅支持国内版（--site cn）",
            hint="国际版账号请用 bili-muse login password --site intl（用户名填邮箱或手机号 + 密码）",
        )
    cid_norm = _normalize_cid(cid)
    tel_norm = _validate_phone(tel, cid_norm)
    tags_norm = config.normalize_tags(tags) if tags is not None else []
    note_text = str(note or "").strip()
    _reject_phone_in_account_extras(tel_norm, tags_norm, note_text)
    extras_given = tags is not None or note is not None or bool(activate)
    masked = mask_phone(tel_norm, cid_norm)
    if not yes:
        out = {
            "ok": True,
            "action": "login_sms_send",
            "site": SITE_CN,
            "dry_run": True,
            "executed": False,
            "preview": {
                "summary": f"向手机号 {masked}（区号 +{cid_norm}）发送 B 站短信登录验证码（真实短信，会消耗发送次数）",
                "phone_masked": masked,
                "cid": cid_norm,
                "captcha_required": True,
            },
            "next": (
                "把 preview.summary 告诉用户；用户明确同意后：先执行 bili-muse login captcha --site cn"
                "（MCP 工具 login_captcha），让用户打开 helper_html_path 人工完成极验，"
                "再用同样的命令加 --yes 并带上返回的 captcha_* 参数，才会真正发送短信。"
                "验证码参数一次性有效，预演阶段不需要。"
            ),
        }
        if extras_given:
            out["pending_account"] = {"tags": tags_norm, "note": note_text, "activate": bool(activate)}
        return out

    captcha_fields, _ctype = _captcha_form_fields(captcha, SITE_CN)
    token = captcha_fields["token"]
    _check_captcha_site(token, SITE_CN)
    session = _session_for_captcha(token, SITE_CN) or _new_session_cookies()
    # 官方前端发码表单只有 source / tel / cid + 验证码字段（不含 go_url）
    form = {
        "source": LOGIN_SOURCE,
        "tel": tel_norm,
        "cid": cid_norm,
        **captcha_fields,
    }
    what = "发送短信验证码"
    try:
        with _fresh_http(SITE_CN, session) as c:
            resp = c.post(SMS_SEND_URL, data=form)
            session = _session_cookies_from_client(c, session)
            _clear_pending_captcha(token)
            payload = _passport_json(resp, what)
            code = payload.get("code")
            server_msg = _redact(payload.get("message") or payload.get("msg") or "", tel_norm)
            if code == CAPTCHA_ERROR_CODE:
                raise _captcha_required_error(
                    SITE_CN, server_message=server_msg or "验证码错误", code=CAPTCHA_ERROR_CODE,
                )
            if code != 0:
                raise ApiError(
                    f"发送短信验证码失败（{code}：{server_msg or 'B 站返回错误'}）",
                    code=code,
                    hint="手机号受限、发送过于频繁或验证码错误由 B 站返回；不要连续重试",
                )
            data = payload.get("data")
            captcha_key = (
                str(data.get("captcha_key") or "").strip() if isinstance(data, dict) else ""
            )
            if not captcha_key:
                raise ApiError("发送短信验证码返回异常（code=0 但缺少 captcha_key）", code=0)
    except httpx.HTTPError as exc:
        raise NetworkError(f"{what}失败：{type(exc).__name__}: {exc}", hint="检查网络后重试") from exc

    config.save_pending_sms(
        site=SITE_CN, captcha_key=captcha_key, cid=cid_norm, session=session,
        tags=tags_norm, note=note_text, activate=bool(activate),
    )
    out = {
        "ok": True,
        "action": "login_sms_send",
        "site": SITE_CN,
        "sent": True,
        "dry_run": False,
        "executed": True,
        "phone_masked": masked,
        "cid": cid_norm,
        "expires_in_seconds": SMS_VALID_SECONDS,
        "resend_after_seconds": SMS_RESEND_SECONDS,
        "next": (
            f"短信已发送（约 {SMS_VALID_SECONDS // 60} 分钟内有效，{SMS_RESEND_SECONDS} 秒后可重发）。"
            "请让用户提供收到的 6 位验证码，然后执行 bili-muse login sms-verify --tel <同一手机号>"
            "（验证码用环境变量 BILI_MUSE_SMS_CODE 或 --code-stdin 传入，不要写在命令行参数、备注或日志里）。"
        ),
    }
    if extras_given:
        out["pending_account"] = {"tags": tags_norm, "note": note_text, "activate": bool(activate)}
    return out


def sms_verify(tel: str, code: str) -> dict:
    """国内版手机短信验证码登录：第二步用待用的 captcha_key + 短信验证码完成登录。

    pending 状态里不保存手机号；tel 需要再次传入（并按规定校验）。成功后复用多账号 save_creds。
    """
    pending = config.load_pending_login()
    if not pending or pending.get("kind") != "sms" or not pending.get("captcha_key"):
        raise InputError(
            "没有待完成的短信登录，请先执行 bili-muse login sms-send",
            hint="流程：login captcha --site cn → 人工完成极验 → login sms-send --yes --tel ...（收到 6 位验证码）→ login sms-verify --tel ...",
        )
    try:
        site = normalize_site(pending.get("site") or SITE_CN)
    except ValueError:
        site = SITE_CN
    if site != SITE_CN:
        raise InputError("当前待完成的短信登录不是国内版（cn），请重新执行 login sms-send")
    cid = _normalize_cid(pending.get("cid") or "86")
    tel_norm = _validate_phone(tel, cid)
    code_text = str(code or "").strip()
    if not _SMS_CODE_RE.fullmatch(code_text):
        raise InputError(
            "短信验证码应为 6 位数字",
            hint="核对用户收到的 6 位验证码；用环境变量 BILI_MUSE_SMS_CODE 或 --code-stdin 传入，不要写在命令行参数里",
        )
    captcha_key = str(pending["captcha_key"])
    session = pending.get("session") if isinstance(pending.get("session"), dict) else None
    form = {
        "source": LOGIN_SOURCE,
        "captcha_key": captcha_key,
        "cid": cid,
        "tel": tel_norm,
        "code": code_text,
        "go_url": "",
    }
    what = "短信验证码登录"
    try:
        with _fresh_http(SITE_CN, session) as c:
            resp = c.post(SMS_LOGIN_URL, data=form)
            payload = _passport_json(resp, what)
            code_val = payload.get("code")
            server_msg = _redact(
                payload.get("message") or payload.get("msg") or "",
                tel_norm, code_text,
            )
            if code_val == CAPTCHA_ERROR_CODE:
                config.clear_pending_login()
                raise _captcha_required_error(
                    SITE_CN, server_message=server_msg or "验证码错误", code=CAPTCHA_ERROR_CODE,
                )
            if code_val != 0:
                # 短信验证码错误/过期：保留 pending，允许核对后重试（短信 5 分钟内有效）
                raise ApiError(
                    f"短信验证码登录失败（{code_val}：{server_msg or 'B 站返回错误'}）",
                    code=code_val,
                    hint="验证码错误或已过期：核对用户收到的 6 位验证码后重试；过期或多次失败请重新 login captcha + login sms-send --yes",
                )
            # code=0 起服务端已消费本次短信验证码与 captcha_key：无论后续结果如何都清掉 pending
            config.clear_pending_login()
            data = _login_data_or_error(payload, what)
            if data.get("status") != 0:
                return _verification_result("login_sms_verify", SITE_CN, data)
            cookies = _collect_login_cookies(c, data)
    except httpx.HTTPError as exc:
        raise NetworkError(f"{what}失败：{type(exc).__name__}: {exc}", hint="检查网络后重试") from exc

    pending_tags = pending.get("tags") or None
    pending_note = pending.get("note")
    pending_note = pending_note if pending_note not in (None, "") else None
    return _finish_login(
        cookies, SITE_CN, action="login_sms_verify",
        tags=pending_tags, note=pending_note, activate=bool(pending.get("activate")),
    )


# ---------- whoami / logout ----------

def whoami(account: str | None = None) -> dict:
    creds = require_creds(account)
    site = cred_site(creds)
    client = BiliClient(creds["cookies"], site=site)
    try:
        info = fetch_self_info(client)
    finally:
        client.close()
    out = {"ok": True, "action": "whoami", "logged_in": True, "site": site, "user": info}
    brief = config.account_brief(creds)
    if brief:
        out["account"] = brief
    return out


def logout(account: str | None = None, all: bool = False) -> dict:
    if all and account is not None and str(account).strip() != "":
        raise InputError("--all 与 --account 不能同时使用", hint="退出全部账号用 logout --all；退出单个账号用 logout --account <账号>")
    config.clear_pending_qr()
    config.clear_pending_login()
    if all:
        info = config.clear_all_creds()
        return {
            "ok": True,
            "action": "logout",
            "logged_out": True,
            "all": True,
            "removed_count": info["removed_count"],
            "remaining": info["remaining"],
            "active": None,
        }
    explicit = account is not None and str(account).strip() != ""
    if explicit:
        # 先解析以便拿到 site/account 摘要；找不到会在 clear_creds 抛 InputError
        acct = config.find_account(account)
        if acct is None:
            config.clear_creds(account)  # 统一抛 InputError
        info = config.clear_creds(account)
    else:
        info = config.clear_creds()
    removed = info.get("removed")
    out = {
        "ok": True,
        "action": "logout",
        "logged_out": True,
        "account": removed,
        "remaining": info["remaining"],
        "active": info["active"],
    }
    if removed and removed.get("site"):
        out["site"] = removed["site"]
    return out
