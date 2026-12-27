"""bilibili-api-python 的适配层：把库的异常翻译成本项目的异常，并提供事件循环执行器。"""

from __future__ import annotations

import asyncio
import re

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
