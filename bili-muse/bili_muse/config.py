"""本地状态：登录 Cookie、待完成的扫码登录。

存储目录：环境变量 BILI_MUSE_HOME，否则 ~/.bili-muse/
文件权限尽量收紧到仅当前用户可读写（POSIX 0600；Windows 下依赖用户目录 ACL）。
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

COOKIE_WHITELIST = (
    "SESSDATA",
    "bili_jct",
    "DedeUserID",
    "DedeUserID__ckMd5",
    "buvid3",
    "buvid4",
    "b_nut",
    "sid",
    # 国际版（OVERSEAS 站点）标识：值为 "OVERSEAS" 时 passport / 主站走国际版
    "user_site",
)

SITE_CN = "cn"
SITE_INTL = "intl"
SITE_COOKIE_VALUE = {SITE_CN: "CN", SITE_INTL: "OVERSEAS"}


def normalize_site(value: str | None, default: str = SITE_CN) -> str:
    """把 cn/国内、intl/国际（OVERSEAS）等写法归一成 SITE_CN / SITE_INTL。"""
    if value is None:
        return default
    text = str(value).strip().lower()
    if text in ("", "cn", "china", "domestic", "mainland"):
        return SITE_CN
    if text in ("intl", "international", "overseas", "global"):
        return SITE_INTL
    raise ValueError(f"未知站点：{value!r}（只支持 cn / intl）")


def site_from_cookies(cookies: dict | None) -> str:
    """国际版登录态表现为 Cookie user_site=OVERSEAS（作用域 .bilibili.com）。"""
    value = str((cookies or {}).get("user_site") or "").strip().upper()
    return SITE_INTL if value == "OVERSEAS" else SITE_CN


def home_dir() -> Path:
    custom = os.environ.get("BILI_MUSE_HOME")
    base = Path(custom).expanduser() if custom else Path.home() / ".bili-muse"
    return base


def _chmod(path: Path, mode: int) -> None:
    try:
        os.chmod(path, mode)
    except OSError:
        pass


def _ensure_home() -> Path:
    d = home_dir()
    d.mkdir(parents=True, exist_ok=True)
    _chmod(d, 0o700)
    return d


def _write_json(path: Path, obj: dict) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")
    _chmod(tmp, 0o600)
    os.replace(tmp, path)


def _read_json(path: Path) -> dict | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


# ---------- 登录凭据 ----------

def creds_path() -> Path:
    return home_dir() / "credentials.json"


def load_creds() -> dict | None:
    obj = _read_json(creds_path())
    if not isinstance(obj, dict) or not isinstance(obj.get("cookies"), dict):
        return None
    if "site" not in obj:
        obj["site"] = site_from_cookies(obj["cookies"])
    return obj


def save_creds(cookies: dict, profile: dict | None = None, *, site: str | None = None) -> Path:
    _ensure_home()
    filtered = {
        k: str(v).strip()
        for k, v in (cookies or {}).items()
        if k in COOKIE_WHITELIST and v is not None and str(v).strip()
    }
    # 国际版登录态必须有 user_site=OVERSEAS；国内版不写这个 Cookie（保持默认 CN 行为）
    try:
        detected = normalize_site(site) if site is not None else site_from_cookies(filtered)
    except ValueError:
        detected = site_from_cookies(filtered)
    if detected == SITE_INTL:
        filtered["user_site"] = SITE_COOKIE_VALUE[SITE_INTL]
    else:
        filtered.pop("user_site", None)
    obj = {
        "version": 2,
        "saved_at": int(time.time()),
        "site": detected,
        "profile": profile or {},
        "cookies": filtered,
    }
    path = creds_path()
    _write_json(path, obj)
    return path


def clear_creds() -> None:
    try:
        creds_path().unlink()
    except FileNotFoundError:
        pass


# ---------- 扫码登录的临时状态 ----------

def pending_qr_path() -> Path:
    return home_dir() / "pending_qr.json"


def save_pending_qr(
    qrcode_key: str,
    login_url: str,
    site: str = SITE_CN,
    *,
    came_from: str | None = None,
    session: dict | None = None,
) -> None:
    """came_from：这张码是由哪个站切过来的（用于防止 48007 来回切死循环）；
    session：预登录会话的辅助 Cookie（buvid3/buvid4/b_nut 等，不是账号凭证）。"""
    _ensure_home()
    _write_json(
        pending_qr_path(),
        {
            "qrcode_key": qrcode_key,
            "login_url": login_url,
            "site": normalize_site(site),
            "came_from": came_from,
            "session": dict(session or {}),
            "created_at": int(time.time()),
        },
    )


def load_pending_qr() -> dict | None:
    return _read_json(pending_qr_path())


def clear_pending_qr() -> None:
    try:
        pending_qr_path().unlink()
    except FileNotFoundError:
        pass


def qr_png_path() -> Path:
    return home_dir() / "login-qr.png"
