"""统一的错误类型与 JSON 信封。

退出码约定：
    0  成功（包括写操作的预演 dry-run）
    1  未预期的内部错误
    2  调用参数/输入不合法
    3  未登录或登录态失效
    4  B 站接口返回业务错误
    5  网络错误（超时、连不上、HTTP 5xx）
    6  触发风控 / 被限流
    7  需要人工完成验证码（captcha_required；不绕过验证码）
"""

from __future__ import annotations


class BiliMuseError(Exception):
    kind = "unexpected"
    exit_code = 1

    def __init__(self, message: str, *, code=None, hint: str | None = None, detail=None):
        super().__init__(message)
        self.message = message
        self.code = code
        self.hint = hint
        self.detail = detail

    def to_dict(self) -> dict:
        err: dict = {"type": self.kind, "code": self.code, "message": self.message}
        if self.hint:
            err["hint"] = self.hint
        if self.detail is not None:
            text = self.detail if isinstance(self.detail, str) else str(self.detail)
            err["detail"] = text[:500]
        return {"ok": False, "error": err}


class InputError(BiliMuseError):
    kind = "input"
    exit_code = 2


class AuthError(BiliMuseError):
    kind = "auth"
    exit_code = 3


class ApiError(BiliMuseError):
    kind = "api"
    exit_code = 4


class NetworkError(BiliMuseError):
    kind = "network"
    exit_code = 5


class RiskControlError(BiliMuseError):
    kind = "risk"
    exit_code = 6


class CaptchaRequiredError(BiliMuseError):
    """需要用户人工完成极验/图形验证码，或缺少/失效的验证码参数。

    本工具不自动破解、不绕过验证码；只透传用户在官方验证页或本地辅助页
    人工完成后得到的参数。
    """

    kind = "captcha_required"
    exit_code = 7


# 常见 B 站业务错误码对应的提示
_CODE_HINTS = {
    12002: "评论区已关闭（UP 主关闭了评论区）",
    12006: "没有这条评论（可能已被删除）",
    12051: "已经发过相同内容的评论，不要重复发送",
    12025: "评论发送过于频繁，稍后再试",
    12015: "评论内容包含敏感词或被限制",
    21037: "图片格式不合法",
    62002: "视频不可见（可能被删除、审核中或仅粉丝可见）",
    62004: "稿件审核中，暂不可见",
    -404: "请求的内容不存在",
    -509: "请求过于频繁，稍后再试",
    -352: "触发风控校验，需要人工在 B 站客户端完成验证后再试",
}


def hint_for_code(code) -> str | None:
    try:
        return _CODE_HINTS.get(int(code))
    except (TypeError, ValueError):
        return None


def raise_for_bili_code(code, message: str | None = None, *, raw: dict | None = None):
    """把 B 站接口的 code != 0 转成本项目的异常。"""
    msg = (message or "").strip() or "B 站接口返回错误"
    if code is None:
        raise ApiError(msg, code=code, detail=raw)

    try:
        code_int = int(code)
    except (TypeError, ValueError):
        code_int = None

    if code_int == -101:
        raise AuthError(f"未登录或登录态已过期（{code_int}：{msg}）", code=code_int,
                        hint="重新执行 bili-muse login qr 扫码，或用 login cookie 重新导入 Cookie")
    if code_int == -111:
        raise AuthError(f"CSRF 校验失败（{code_int}：{msg}）", code=code_int,
                        hint="Cookie 里的 bili_jct 缺失、过期或与 SESSDATA 不匹配，请重新登录")
    if code_int in (-412, -352, -509, -799):
        raise RiskControlError(f"触发 B 站风控/限流（{code_int}：{msg}）", code=code_int,
                               hint="暂停操作、降低频率后再试；不要并发调用，也不要做批量群发")
    raise ApiError(f"B 站接口返回错误（{code}：{msg}）", code=code_int,
                   hint=hint_for_code(code_int), detail=raw)
