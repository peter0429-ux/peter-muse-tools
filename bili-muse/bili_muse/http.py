"""B 站 Web 接口的轻量 HTTP 客户端：Cookie、CSRF、WBI 签名、风控/错误归一化。

所有请求集中在这里，B 站接口改动时只需要改这一层。
"""

from __future__ import annotations

import hashlib
import time
import urllib.parse

import httpx

from .config import SITE_INTL, site_from_cookies
from .errors import (
    ApiError,
    NetworkError,
    RiskControlError,
    raise_for_bili_code,
)

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
DEFAULT_REFERER = "https://www.bilibili.com/"
# 国际版（2026-08 重启的国际版 App / OVERSEAS 站点）仍是 bilibili.com 域名，
# 由 user_site=OVERSEAS Cookie 与 site=OVERSEAS 参数标识；不是 bilibili.tv。
INTL_REFERER = "https://www.bilibili.com/?site=OVERSEAS&lang=en"
NAV_URL = "https://api.bilibili.com/x/web-interface/nav"
SPI_URL = "https://api.bilibili.com/x/frontend/finger/spi"


def referer_for_site(site: str | None) -> str:
    return INTL_REFERER if site == SITE_INTL else DEFAULT_REFERER

# WBI 签名的混淆表（来自 B 站前端实现）
MIXIN_KEY_ENC_TAB = [
    46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35,
    27, 43, 5, 49, 33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13,
    37, 48, 7, 16, 24, 55, 40, 61, 26, 17, 0, 1, 60, 51, 30, 4,
    22, 25, 54, 21, 56, 59, 6, 63, 57, 62, 11, 36, 20, 34, 44, 52,
]


def cookie_header(cookies: dict) -> str:
    return "; ".join(f"{k}={v}" for k, v in (cookies or {}).items() if v)


def _key_from_url(url: str) -> str:
    name = urllib.parse.urlparse(url).path.rsplit("/", 1)[-1]
    return name.split(".", 1)[0]


def mixin_key(img_key: str, sub_key: str) -> str:
    raw = img_key + sub_key
    return "".join(raw[i] for i in MIXIN_KEY_ENC_TAB if i < len(raw))[:32]


def sign_wbi(params: dict, img_key: str, sub_key: str, wts: int | None = None) -> dict:
    """给 query 参数补上 wts / w_rid。"""
    key = mixin_key(img_key, sub_key)
    signed: dict[str, str] = {}
    for k in sorted(params.keys()):
        value = str(params[k])
        signed[str(k)] = "".join(ch for ch in value if ch not in "!'()*")
    # 按 key 排序（wts 参与排序），并用与 httpx 发送 query 时一致的 urlencode 编码
    signed["wts"] = str(int(time.time()) if wts is None else int(wts))
    items = sorted(signed.items())
    query = urllib.parse.urlencode(items)
    out = {k: v for k, v in items}
    out["w_rid"] = hashlib.md5((query + key).encode("utf-8")).hexdigest()
    return out


class BiliClient:
    """一个带 Cookie 的同步 HTTP 客户端（每次 CLI 调用创建一个实例即可）。"""

    def __init__(self, cookies: dict | None = None, *, timeout: float = 20.0, site: str | None = None):
        self.cookies = dict(cookies or {})
        self.timeout = timeout
        # 站点：优先入参，其次看 user_site=OVERSEAS Cookie，否则国内版
        self.site = site or site_from_cookies(self.cookies)
        self._wbi_keys: tuple[str, str] | None = None
        self._http = httpx.Client(
            timeout=timeout,
            follow_redirects=True,
            headers={
                "User-Agent": UA,
                "Referer": referer_for_site(self.site),
                "Accept": "application/json, text/plain, */*",
                "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            },
        )

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> "BiliClient":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    # ---------- 低层请求 ----------

    def request(
        self,
        method: str,
        url: str,
        *,
        params: dict | None = None,
        data: dict | None = None,
        files: dict | None = None,
        json_body=None,
        headers: dict | None = None,
        wbi: bool = False,
        use_cookies: bool = True,
        timeout: float | None = None,
    ) -> dict:
        """发请求并解析 JSON；只处理 HTTP/网络层面的错误，不判断业务 code。"""
        hdrs: dict[str, str] = {}
        if headers:
            hdrs.update(headers)
        if use_cookies and self.cookies:
            hdrs["Cookie"] = cookie_header(self.cookies)

        query: dict = dict(params or {})
        if wbi:
            img_key, sub_key = self.wbi_keys()
            query = sign_wbi(query, img_key, sub_key)

        try:
            resp = self._http.request(
                method,
                url,
                params=query or None,
                data=data,
                files=files,
                json=json_body,
                headers=hdrs,
                timeout=timeout or self.timeout,
            )
        except httpx.TimeoutException as exc:
            raise NetworkError(
                f"请求超时：{url.split('?', 1)[0]}",
                hint="检查网络后重试；上传大文件时请给足超时时间",
            ) from exc
        except httpx.HTTPError as exc:
            raise NetworkError(
                f"网络请求失败：{type(exc).__name__}: {exc}",
                hint="检查云电脑的网络/代理后重试",
            ) from exc

        if resp.status_code == 412:
            raise RiskControlError(
                "触发 B 站风控（HTTP 412）",
                code=412,
                hint="立即停止本轮操作，等一段时间再试；不要并发、不要批量发送",
            )
        if resp.status_code >= 400:
            raise NetworkError(
                f"B 站返回 HTTP {resp.status_code}",
                code=resp.status_code,
                hint="稍后重试；若持续出现可能是风控或接口变更",
            )
        try:
            payload = resp.json()
        except ValueError as exc:
            raise ApiError(
                "B 站返回的不是 JSON（可能被风控页面拦截或接口已变更）",
                detail=resp.text[:300] if resp.text else None,
            ) from exc
        if not isinstance(payload, dict):
            raise ApiError("B 站返回了无法识别的数据结构")
        return payload

    def get_bytes(
        self,
        url: str,
        *,
        params: dict | None = None,
        headers: dict | None = None,
        use_cookies: bool = False,
        timeout: float | None = None,
    ) -> bytes:
        """下载原始字节内容（字幕 JSON、雪碧图等），复用相同的 HTTP/风控错误归一化。"""
        hdrs: dict[str, str] = {}
        if headers:
            hdrs.update(headers)
        if use_cookies and self.cookies:
            hdrs["Cookie"] = cookie_header(self.cookies)

        try:
            resp = self._http.request(
                "GET",
                url,
                params=params or None,
                headers=hdrs,
                timeout=timeout or self.timeout,
            )
        except httpx.TimeoutException as exc:
            raise NetworkError(
                f"请求超时：{url.split('?', 1)[0]}",
                hint="检查网络后重试",
            ) from exc
        except httpx.HTTPError as exc:
            raise NetworkError(
                f"网络请求失败：{type(exc).__name__}: {exc}",
                hint="检查云电脑的网络/代理后重试",
            ) from exc

        if resp.status_code == 412:
            raise RiskControlError(
                "触发 B 站风控（HTTP 412）",
                code=412,
                hint="立即停止本轮操作，等一段时间再试；不要并发、不要批量发送",
            )
        if resp.status_code >= 400:
            raise NetworkError(
                f"B 站返回 HTTP {resp.status_code}",
                code=resp.status_code,
                hint="稍后重试；若持续出现可能是风控或链接已过期",
            )
        return resp.content

    def data(self, method: str, url: str, **kwargs) -> object:
        """请求并校验顶层 code == 0，返回 data 字段。"""
        payload = self.request(method, url, **kwargs)
        code = payload.get("code")
        if code != 0:
            raise_for_bili_code(code, payload.get("message") or payload.get("msg"), raw=payload)
        return payload.get("data")

    # ---------- WBI ----------

    def wbi_keys(self) -> tuple[str, str]:
        if self._wbi_keys is None:
            payload = self.request("GET", NAV_URL, use_cookies=False)
            data = payload.get("data") or {}
            wbi_img = data.get("wbi_img") or {}
            img_url = wbi_img.get("img_url") or ""
            sub_url = wbi_img.get("sub_url") or ""
            if not img_url or not sub_url:
                raise ApiError(
                    "未能获取 WBI 签名密钥（nav 接口未返回 wbi_img）",
                    hint="稍后重试；若持续失败可能是 B 站接口变更",
                )
            self._wbi_keys = (_key_from_url(img_url), _key_from_url(sub_url))
        return self._wbi_keys
