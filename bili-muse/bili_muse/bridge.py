"""bilibili-api-python 的适配层：把库的异常翻译成本项目的异常，并提供事件循环执行器。"""

from __future__ import annotations

import asyncio
import re
import urllib.parse

from .errors import (
    ApiError,
    AuthError,
    BiliMuseError,
    InputError,
    NetworkError,
    RiskControlError,
    hint_for_code,
)


def make_credential(creds: dict):
    """用本地保存的 Cookie 构造 bilibili_api.Credential。"""
    from bilibili_api import Credential

    c = (creds or {}).get("cookies") or {}
    return Credential(
        sessdata=c.get("SESSDATA"),
        bili_jct=c.get("bili_jct"),
        buvid3=c.get("buvid3"),
        buvid4=c.get("buvid4"),
        dedeuserid=c.get("DedeUserID"),
        ac_time_value=c.get("ac_time_value"),
    )


def convert_lib_exception(exc: Exception) -> BiliMuseError:
    """把 bilibili_api 抛出的异常转换成 BiliMuseError（未识别的一律归为 ApiError）。"""
    try:
        from bilibili_api import exceptions as libexc
    except Exception:  # pragma: no cover - 库没装好时兜底
        return ApiError(f"bilibili_api 异常：{type(exc).__name__}: {exc}")

    name = type(exc).__name__
    text = str(exc)

    if isinstance(exc, libexc.ResponseCodeException):
        code = getattr(exc, "code", None)
        msg = getattr(exc, "msg", "") or text
        try:
            code_int = int(code)
        except (TypeError, ValueError):
            code_int = None
        if code_int == -101:
            return AuthError(f"未登录或登录态已过期（-101：{msg}）", code=code_int,
                             hint="重新执行 bili-muse login qr 扫码，或用 login cookie 重新导入")
        if code_int == -111:
            return AuthError(f"CSRF 校验失败（-111：{msg}）", code=code_int,
                             hint="Cookie 的 bili_jct 已失效或与 SESSDATA 不匹配，请重新登录")
        if code_int in (-412, -352, -509, -799, -510):
            return RiskControlError(f"触发 B 站风控/限流（{code_int}：{msg}）", code=code_int,
                                    hint="暂停操作、降低频率后再试；不要并发调用")
        return ApiError(f"B 站接口返回错误（{code}：{msg}）", code=code_int,
                        hint=hint_for_code(code_int))
    if isinstance(exc, libexc.NetworkException):
        status = getattr(exc, "status", None)
        if status == 412:
            return RiskControlError("触发 B 站风控（HTTP 412）", code=412, hint="暂停操作，稍后再试")
        if status in (401, 403):
            return AuthError(f"B 站拒绝访问（HTTP {status}），登录态可能已失效", code=status,
                             hint="重新执行 bili-muse login qr 扫码登录后再试")
        if isinstance(status, int) and 400 <= status < 500:
            return ApiError(f"B 站返回 HTTP {status}", code=status, hint="检查参数/登录态，或稍后重试")
        return NetworkError(f"B 站返回 HTTP {status}（网络异常或服务端错误）", code=status,
                            hint="稍后重试；若持续失败可能是风控或接口变更")
    if isinstance(exc, (
        libexc.CredentialNoSessdataException,
        libexc.CredentialNoBiliJctException,
        libexc.CredentialNoDedeUserIDException,
        libexc.CredentialNoAcTimeValueException,
        libexc.CookiesRefreshException,
        libexc.LoginError,
    )):
        return AuthError(f"登录凭据不完整或已失效：{text}", hint="重新执行 bili-muse login qr 扫码登录")
    if isinstance(exc, (libexc.GeetestException, libexc.ExClimbWuzhiException,
                        libexc.WbiRetryTimesExceedException)):
        return RiskControlError(f"触发 B 站人机验证/风控：{text}", hint="需要人工在 B 站 App 或网页完成验证后再试")
    if isinstance(exc, libexc.VideoUploadException):
        return ApiError(f"视频上传失败：{text}")
    if isinstance(exc, libexc.ArgsException):
        return InputError(f"参数不被接口接受：{text}")
    if isinstance(exc, libexc.ApiException):
        return ApiError(f"B 站接口调用失败：{text}")

    # aiohttp / asyncio 层面的网络错误
    if isinstance(exc, asyncio.TimeoutError):
        return NetworkError("请求超时", hint="检查网络后重试")
    mod = type(exc).__module__ or ""
    if mod.startswith("aiohttp") or mod.startswith("httpx"):
        return NetworkError(f"网络错误：{type(exc).__name__}: {text}", hint="检查网络后重试")

    return ApiError(f"{name}: {text}")


def run_lib(coro):
    """执行 bilibili_api 的异步调用；把库异常转换成 BiliMuseError 抛出。"""
    try:
        return asyncio.run(coro)
    except BiliMuseError:
        raise
    except Exception as exc:
        raise convert_lib_exception(exc) from exc


_BV_RE = re.compile(r"BV[0-9A-Za-z]{10}")


def extract_bvid(value: str) -> str:
    m = _BV_RE.search(value or "")
    if not m:
        raise InputError(f"无法从 {value!r} 中识别 BV 号", hint="可以传 BV 号或视频链接，例如 BV1xx411c7mD")
    return m.group(0)


def normalize_bvids(values) -> list[str]:
    """接受字符串（逗号/空白分隔）或列表（可多次传 --bvid），提取并去重 BV 号。"""
    if values is None:
        items = []
    elif isinstance(values, str):
        items = [values]
    else:
        try:
            items = list(values)
        except TypeError:
            items = [values]
    bvids: list[str] = []
    seen: set[str] = set()
    for item in items:
        if item is None:
            continue
        for part in re.split(r"[,，\s]+", str(item).strip()):
            if not part:
                continue
            bvid = extract_bvid(part)
            if bvid not in seen:
                seen.add(bvid)
                bvids.append(bvid)
    if not bvids:
        raise InputError("至少需要指定 1 个视频（--bvid，可多次或逗号分隔）")
    return bvids


_AV_RE = re.compile(r"(?<![0-9A-Za-z])av(\d{1,12})(?![0-9A-Za-z])", re.I)
_URL_RE = re.compile(r"https?://[^\s<>\"'\]）】》」』]+", re.I)
_SHORT_URL_RE = re.compile(
    r"(?:https?://)?(?:www\.)?(?:b23\.tv|bili2233\.cn)/[0-9A-Za-z_\-/?=&.%]+",
    re.I,
)
_BANGUMI_RE = re.compile(r"/bangumi/play/(?:ep|ss)\d+", re.I)
_URL_TRAIL_STRIP = ".,;:!?)]}）】》」』'\"，。；：！？"


def _clean_url(url: str) -> str:
    return (url or "").strip().rstrip(_URL_TRAIL_STRIP)


def _extract_page_from_url(url: str | None) -> int | None:
    if not url:
        return None
    try:
        parsed = urllib.parse.urlparse(url)
        qs = urllib.parse.parse_qs(parsed.query)
    except ValueError:
        return None
    raw_p = (qs.get("p") or [None])[0]
    if raw_p is None:
        return None
    text = str(raw_p).strip()
    if text.isdigit():
        val = int(text)
        if val >= 1:
            return val
    return None


def _resolve_short_link(url: str, *, timeout: float = 15.0) -> str:
    """跟随 b23.tv / bili2233.cn 短链重定向（不带 Cookie），返回最终 URL。"""
    import httpx
    from .http import UA

    target = _clean_url(url)
    if not re.match(r"^https?://", target, re.I):
        target = "https://" + target
    try:
        with httpx.Client(
            timeout=timeout,
            follow_redirects=True,
            headers={
                "User-Agent": UA,
                "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            },
        ) as client:
            resp = client.get(target)
    except httpx.TimeoutException as exc:
        raise NetworkError(
            f"解析短链超时：{target}",
            hint="检查网络后重试，或直接传入展开后的 bilibili.com 链接 / BV 号",
        ) from exc
    except httpx.HTTPError as exc:
        raise NetworkError(
            f"解析短链失败：{type(exc).__name__}: {exc}",
            hint="检查网络后重试，或直接传入展开后的 bilibili.com 链接 / BV 号",
        ) from exc
    return str(resp.url)


def _check_bangumi(url: str | None) -> None:
    if url and _BANGUMI_RE.search(url):
        raise InputError(
            "暂不支持番剧/课程（ep/ss）链接",
            hint="watch-video 目前仅支持普通投稿视频（BV 号、av 号、bilibili.com/video 链接或 B 站分享文本）",
        )


def parse_video_ref(value: str) -> dict:
    """从 BV 号、av 号、完整链接、b23.tv/bili2233.cn 短链或 B 站分享文本中解析视频引用。"""
    if not isinstance(value, str) or not value.strip():
        raise InputError(
            "缺少视频参数（请提供 BV 号、av 号、视频链接或 B 站分享文本）",
            hint="例如 BV1GJ411x7h7、https://www.bilibili.com/video/BV1GJ411x7h7?p=2 或 https://b23.tv/xxxx",
        )
    raw = value.strip()
    text = raw.replace("&amp;", "&")
    urls = [_clean_url(m.group(0)) for m in _URL_RE.finditer(text)]

    # 1) 优先匹配 BV 号（含 b23.tv/BV... 这种短链也直接命中，无需发网络请求）
    m_bv = _BV_RE.search(text)
    if m_bv:
        bvid = m_bv.group(0)
        matched_url = next((u for u in urls if bvid in u), urls[0] if urls else None)
        return {
            "kind": "bvid",
            "bvid": bvid,
            "aid": None,
            "page": _extract_page_from_url(matched_url),
            "source_url": matched_url,
            "resolved_url": None,
            "short_link": None,
            "raw": raw,
        }

    # 2) 其次匹配 av 号
    m_av = _AV_RE.search(text)
    if m_av:
        aid = int(m_av.group(1))
        if aid > 0:
            av_token = m_av.group(0).lower()
            matched_url = next((u for u in urls if av_token in u.lower()), urls[0] if urls else None)
            return {
                "kind": "aid",
                "bvid": None,
                "aid": aid,
                "page": _extract_page_from_url(matched_url),
                "source_url": matched_url,
                "resolved_url": None,
                "short_link": None,
                "raw": raw,
            }

    # 3) 拒绝明确的番剧/课程链接
    for u in urls:
        _check_bangumi(u)

    # 4) 最后尝试解析短链（b23.tv / bili2233.cn）
    m_short = _SHORT_URL_RE.search(text)
    if m_short:
        short_url = _clean_url(m_short.group(0))
        if not re.match(r"^https?://", short_url, re.I):
            short_url = "https://" + short_url
        resolved = _resolve_short_link(short_url)
        _check_bangumi(resolved)
        page = _extract_page_from_url(resolved) or _extract_page_from_url(short_url)
        m_rbv = _BV_RE.search(resolved)
        if m_rbv:
            return {
                "kind": "bvid",
                "bvid": m_rbv.group(0),
                "aid": None,
                "page": page,
                "source_url": short_url,
                "resolved_url": resolved,
                "short_link": short_url,
                "raw": raw,
            }
        m_rav = _AV_RE.search(resolved)
        if m_rav:
            aid = int(m_rav.group(1))
            if aid > 0:
                return {
                    "kind": "aid",
                    "bvid": None,
                    "aid": aid,
                    "page": page,
                    "source_url": short_url,
                    "resolved_url": resolved,
                    "short_link": short_url,
                    "raw": raw,
                }
        raise InputError(
            f"短链 {short_url} 展开后未找到普通视频 BV/av 号（目标：{resolved}）",
            hint="仅支持普通投稿视频链接，不支持直播/番剧/动态等短链",
        )

    raise InputError(
        f"无法从 {value!r} 中识别视频链接或 BV/av 号",
        hint="可以传 BV 号、av 号、bilibili.com 视频链接、b23.tv / bili2233.cn 短链或 B 站分享文本",
    )
