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

import json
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
    InputError,
    NetworkError,
    RiskControlError,
)
from .http import BiliClient, NAV_URL, SPI_URL, UA

PASSPORT = "https://passport.bilibili.com"
QR_GENERATE_URL = f"{PASSPORT}/x/passport-login/web/qrcode/generate"
QR_POLL_URL = f"{PASSPORT}/x/passport-login/web/qrcode/poll"
PASSPORT_LOGIN_PAGE = f"{PASSPORT}/pc/passport/login"

# 业务码：当前账号暂不支持在本版本登录（账号属于另一个站点：国内版 ↔ 国际版）
SWITCH_SITE_CODE = 48007

_REQUIRED_COOKIES = ("SESSDATA", "bili_jct", "DedeUserID")
_SITE_LABEL = {SITE_CN: "国内版", SITE_INTL: "国际版"}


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


def login_cookie(raw: str, site: str | None = None) -> dict:
    """
    导入 Cookie。站点判定：显式 --site 优先；否则看输入里有没有 user_site=OVERSEAS（国际版）；
    都没有则按国内版。国际版会自动补上 user_site=OVERSEAS 并持久化。
    """
    explicit = _site_or_input(site) if site is not None else None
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
    path = config.save_creds(cookies, info, site=site_norm)
    return {
        "ok": True,
        "action": "login_cookie",
        "logged_in": True,
        "site": site_norm,
        "user": info,
        "credential_file": str(path),
    }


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


def qr_generate(site: str = SITE_CN, *, came_from: str | None = None, session: dict | None = None) -> dict:
    """生成登录二维码：返回给用户扫的登录链接和二维码 PNG 路径，并记下待轮询状态。

    came_from：由哪个站切过来的（防 48007 来回切）；session：复用的预登录会话 Cookie。
    """
    site_norm = _site_or_input(site)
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

    config.save_pending_qr(key, url, site=site_norm, came_from=came_from, session=session)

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
    return {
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
            path = config.save_creds(cookies, info, site=site)
            config.clear_pending_qr()
            return {
                "state": "confirmed",
                "message": "登录成功",
                "site": site,
                "user": info,
                "credential_file": str(path),
            }
    except httpx.HTTPError as exc:
        raise NetworkError(f"轮询登录状态失败：{type(exc).__name__}: {exc}",
                           hint="检查网络后重试") from exc


def _switch_site_result(current_site: str, to_site: str, session: dict | None = None) -> dict:
    """收到 48007 后，按对方站点自动重新出码（保留预登录会话），让用户再扫一次。"""
    fresh = qr_generate(to_site, came_from=current_site, session=session)
    from_label = _SITE_LABEL[current_site]
    to_label = _SITE_LABEL[to_site]
    return {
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
            return _switch_site_result(site, to_site, session)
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


# ---------- whoami / logout ----------

def whoami() -> dict:
    creds = require_creds()
    site = cred_site(creds)
    client = BiliClient(creds["cookies"], site=site)
    try:
        info = fetch_self_info(client)
    finally:
        client.close()
    return {"ok": True, "action": "whoami", "logged_in": True, "site": site, "user": info}


def logout() -> dict:
    config.clear_creds()
    config.clear_pending_qr()
    return {"ok": True, "action": "logout", "logged_out": True}
