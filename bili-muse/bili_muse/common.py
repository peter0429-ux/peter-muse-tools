"""写操作共用的小工具：账号/登录检查、预演/执行信封、POST 与部分失败处理。"""

from __future__ import annotations

from . import config
from .errors import AuthError, BiliMuseError, raise_for_bili_code

NEXT_HINT = (
    "把 preview.summary（以及 preview 里的收件人/视频/评论内容）在聊天里告诉用户；"
    "用户明确同意后，用同样的命令加 --yes 重新执行。"
)


def account_brief(account: dict | None) -> dict | None:
    return config.account_brief(account)


def require_creds(account: str | None = None) -> dict:
    """解析账号并检查登录 Cookie；account 可为 id / 昵称 / 唯一标签，缺省用环境变量或 active。"""
    creds = config.resolve_account(account)
    if not creds:
        raise AuthError(
            "尚未登录 B 站账号",
            hint=(
                "先执行 bili-muse login qr 让用户扫码（可加 --tag/--note/--use）；"
                "或执行 bili-muse login cookie 导入 Cookie；"
                "多账号可用 bili-muse accounts list 查看，accounts use 切换默认账号"
            ),
        )
    cookies = creds.get("cookies") or {}
    if not cookies.get("SESSDATA") or not cookies.get("bili_jct"):
        brief = config.account_brief(creds) or {}
        who = brief.get("uname") or brief.get("id") or ""
        raise AuthError(
            f"账号 {who} 登录凭据不完整（缺少 SESSDATA 或 bili_jct）",
            hint="重新执行 bili-muse login qr 扫码，或用 login cookie 重新导入该账号 Cookie",
        )
    return creds


def cred_site(creds: dict | None) -> str:
    """凭据所属站点：cn（国内版）或 intl（国际版 OVERSEAS）。"""
    creds = creds or {}
    site = creds.get("site")
    if site in (config.SITE_CN, config.SITE_INTL):
        return site
    return config.site_from_cookies(creds.get("cookies"))


def dry_run(
    action: str,
    summary: str,
    preview: dict,
    *,
    site: str | None = None,
    account: dict | None = None,
    next_hint: str | None = None,
) -> dict:
    """写操作的默认返回：只展示将要做什么，不真正提交。"""
    body = {"summary": summary}
    body.update(preview)
    out = {
        "ok": True,
        "action": action,
        "dry_run": True,
        "executed": False,
    }
    if site:
        out["site"] = site
    brief = config.account_brief(account)
    if brief:
        out["account"] = brief
    out["preview"] = body
    out["next"] = next_hint or NEXT_HINT
    return out


def done(
    action: str,
    summary: str,
    result: dict,
    extra: dict | None = None,
    *,
    site: str | None = None,
    account: dict | None = None,
    next_hint: str | None = None,
) -> dict:
    out = {
        "ok": True,
        "action": action,
        "dry_run": False,
        "executed": True,
        "summary": summary,
        "result": result,
    }
    if site:
        out["site"] = site
    brief = config.account_brief(account)
    if brief:
        out["account"] = brief
    if extra:
        out.update(extra)
    if next_hint:
        out["next"] = next_hint
    return out


def post_form(
    client,
    url: str,
    form: dict | None = None,
    *,
    params: dict | None = None,
    headers: dict | None = None,
    wbi: bool = False,
):
    """POST 表单并校验顶层 code == 0，返回 data。"""
    payload = client.request("POST", url, params=params, data=form or {}, headers=headers, wbi=wbi)
    code = payload.get("code")
    if code != 0:
        raise_for_bili_code(code, payload.get("message") or payload.get("msg"), raw=payload)
    return payload.get("data")


def is_finished(progress, duration) -> bool:
    """历史/稍后再看进度：progress < 0 或 >= duration 视为看完。"""
    try:
        p = int(progress)
        d = int(duration or 0)
    except (TypeError, ValueError):
        return False
    if p < 0:
        return True
    return d > 0 and p >= d


def raise_partial_failure(
    exc: BiliMuseError,
    succeeded: list[str],
    *,
    failed: str | None = None,
    action: str = "本次操作",
):
    """把部分成功后的异常改写：保留原异常类型，并在 message/detail 标明已成功项。"""
    labels = [str(x) for x in succeeded]
    shown = "、".join(labels[:5])
    if len(labels) > 5:
        shown += f" 等 {len(labels)} 项"
    msg = f"{exc.message}（{action}已成功 {len(labels)} 项：{shown}"
    if failed:
        msg += f"；失败在：{failed}"
    msg += "。不要重发已成功的项）"
    hint = "先核对账号里的实际状态，只补做未成功的项；" + (exc.hint or "不要原样重发整批")
    detail = {"succeeded": labels, "failed": failed, "original_detail": exc.detail}
    new_exc = type(exc)(msg, code=exc.code, hint=hint, detail=detail)
    raise new_exc from exc
