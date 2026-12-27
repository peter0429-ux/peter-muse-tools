"""写操作共用的小工具：登录检查、预演/执行信封。"""

from __future__ import annotations

from . import config
from .errors import AuthError

NEXT_HINT = (
    "把 preview.summary（以及 preview 里的收件人/视频/评论内容）在聊天里告诉用户；"
    "用户明确同意后，用同样的命令加 --yes 重新执行。"
)


def require_creds() -> dict:
    creds = config.load_creds()
    cookies = (creds or {}).get("cookies") or {}
    if not cookies.get("SESSDATA") or not cookies.get("bili_jct"):
        raise AuthError(
            "尚未登录 B 站账号",
            hint="先执行 bili-muse login qr 让用户扫码；或执行 bili-muse login cookie 导入 Cookie",
        )
    return creds


def cred_site(creds: dict | None) -> str:
    """凭据所属站点：cn（国内版）或 intl（国际版 OVERSEAS）。"""
    creds = creds or {}
    site = creds.get("site")
    if site in (config.SITE_CN, config.SITE_INTL):
        return site
    return config.site_from_cookies(creds.get("cookies"))


def dry_run(action: str, summary: str, preview: dict, *, site: str | None = None) -> dict:
    """写操作的默认返回：只展示将要做什么，不真正提交。"""
    body = {"summary": summary}
    body.update(preview)
    out = {
        "ok": True,
        "action": action,
        "dry_run": True,
        "executed": False,
        "preview": body,
        "next": NEXT_HINT,
    }
    if site:
        out["site"] = site
    return out


def done(action: str, summary: str, result: dict, extra: dict | None = None, *, site: str | None = None) -> dict:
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
    if extra:
        out.update(extra)
    return out
