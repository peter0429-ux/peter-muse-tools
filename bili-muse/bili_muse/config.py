"""本地状态：多账号登录 Cookie、当前账号镜像、待完成的扫码/密码/短信登录与人工验证码。

存储目录：环境变量 BILI_MUSE_HOME，否则 ~/.bili-muse/
文件权限尽量收紧到仅当前用户可读写（POSIX 0600；Windows 下依赖用户目录 ACL）。
临时登录状态（pending_login.json / login-captcha.html）只含一次性验证码 token、预登录
辅助 Cookie 与待写入账号的标签/备注，绝不保存密码、邮箱、手机号或短信验证码。

多账号存储在同目录 accounts.json：
    {version, active, accounts: {<mid>: {id, site, tags, note, profile, cookies, created_at, updated_at, saved_at}}}
credentials.json 保留为当前 active 账号的旧格式镜像；首次加载时会自动从旧 credentials.json 迁移。
"""

from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path

from .errors import InputError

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
ACCOUNTS_VERSION = 1
ACCOUNT_ENV = "BILI_MUSE_ACCOUNT"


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
        obj = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return obj if isinstance(obj, dict) else None


# ---------- 标签 ----------

def normalize_tags(raw) -> list[str]:
    """把字符串（逗号分隔）或列表归一成去重后的标签列表，保留原大小写/顺序。"""
    if raw is None:
        return []
    items = raw if isinstance(raw, (list, tuple, set)) else [raw]
    parts: list[str] = []
    for item in items:
        if item is None:
            continue
        if isinstance(item, str):
            parts.extend(re.split(r"[,，]", item))
        else:
            parts.extend(re.split(r"[,，]", str(item)))
    out: list[str] = []
    seen: set[str] = set()
    for part in parts:
        tag = part.strip()
        if not tag:
            continue
        if any(ch in tag for ch in "\r\n\t"):
            raise InputError(f"标签不能包含换行或制表符：{tag!r}")
        if len(tag) > 30:
            raise InputError(f"单个标签最长 30 个字符，过长：{tag!r}")
        key = tag.casefold()
        if key in seen:
            continue
        seen.add(key)
        out.append(tag)
    if len(out) > 20:
        raise InputError(f"单个账号最多 20 个标签，当前 {len(out)} 个")
    return out


def _merge_tags(existing, new) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for tag in list(existing or []) + list(new or []):
        text = str(tag).strip()
        key = text.casefold()
        if text and key not in seen:
            seen.add(key)
            out.append(text)
    return out


# ---------- 账号存储 ----------

def accounts_path() -> Path:
    return home_dir() / "accounts.json"


def creds_path() -> Path:
    return home_dir() / "credentials.json"


def account_id_of(profile: dict | None, cookies: dict | None = None) -> str:
    """账号 id = str(mid / DedeUserID)。"""
    raw = (profile or {}).get("mid")
    if raw is None or str(raw).strip() == "":
        raw = (cookies or {}).get("DedeUserID")
    text = str(raw).strip() if raw is not None else ""
    if not text:
        raise InputError(
            "无法确定账号 UID（profile.mid 与 Cookie DedeUserID 都为空）",
            hint="重新登录该账号，或改用包含 DedeUserID 的完整 Cookie 导入",
        )
    if text.isdigit():
        return str(int(text))
    return text


def _prepare_cookies(cookies: dict, site: str | None) -> tuple[dict, str]:
    filtered = {
        k: str(v).strip()
        for k, v in (cookies or {}).items()
        if k in COOKIE_WHITELIST and v is not None and str(v).strip()
    }
    try:
        detected = normalize_site(site) if site is not None else site_from_cookies(filtered)
    except ValueError:
        detected = site_from_cookies(filtered)
    if detected == SITE_INTL:
        filtered["user_site"] = SITE_COOKIE_VALUE[SITE_INTL]
    else:
        filtered.pop("user_site", None)
    return filtered, detected


def _empty_store() -> dict:
    return {"version": ACCOUNTS_VERSION, "active": None, "accounts": {}}


def _normalize_store(obj: dict | None) -> dict | None:
    if not isinstance(obj, dict) or not isinstance(obj.get("accounts"), dict):
        return None
    accounts: dict[str, dict] = {}
    for key, acct in obj["accounts"].items():
        if not isinstance(acct, dict) or not isinstance(acct.get("cookies"), dict):
            continue
        aid = str(acct.get("id") or key).strip()
        if not aid:
            continue
        cookies = dict(acct["cookies"])
        profile = dict(acct.get("profile") or {})
        try:
            site = normalize_site(acct.get("site"))
        except ValueError:
            site = site_from_cookies(cookies)
        if site == SITE_INTL:
            cookies["user_site"] = SITE_COOKIE_VALUE[SITE_INTL]
        else:
            cookies.pop("user_site", None)
        now = int(time.time())
        normalized = {
            "id": aid,
            "site": site,
            "tags": _merge_tags([], acct.get("tags") or []),
            "note": str(acct.get("note") or ""),
            "profile": profile,
            "cookies": cookies,
            "created_at": int(acct.get("created_at") or acct.get("saved_at") or now),
            "updated_at": int(acct.get("updated_at") or acct.get("saved_at") or now),
            "saved_at": int(acct.get("saved_at") or acct.get("updated_at") or now),
        }
        accounts[aid] = normalized
    active = obj.get("active")
    active = str(active).strip() if active is not None and str(active).strip() else None
    if active not in accounts:
        active = None
    return {"version": ACCOUNTS_VERSION, "active": active, "accounts": accounts}


def _save_store(store: dict) -> None:
    _ensure_home()
    store["version"] = ACCOUNTS_VERSION
    _write_json(accounts_path(), store)


def _migrate_legacy() -> dict:
    """首次加载且没有 accounts.json 时，把旧 credentials.json 迁移成单账号记录。"""
    obj = _read_json(creds_path())
    if not obj or not isinstance(obj.get("cookies"), dict):
        return _empty_store()
    cookies = dict(obj["cookies"])
    profile = dict(obj.get("profile") or {})
    try:
        aid = account_id_of(profile, cookies)
    except InputError:
        return _empty_store()
    try:
        site = normalize_site(obj.get("site"))
    except ValueError:
        site = site_from_cookies(cookies)
    cookies, site = _prepare_cookies(cookies, site)
    if not profile.get("mid") and aid.isdigit():
        profile["mid"] = int(aid)
    saved = int(obj.get("saved_at") or time.time())
    acct = {
        "id": aid,
        "site": site,
        "tags": [],
        "note": "",
        "profile": profile,
        "cookies": cookies,
        "created_at": saved,
        "updated_at": saved,
        "saved_at": saved,
    }
    store = {"version": ACCOUNTS_VERSION, "active": aid, "accounts": {aid: acct}}
    try:
        _save_store(store)
    except OSError:
        pass
    return store


def load_accounts_store() -> dict:
    path = accounts_path()
    if path.exists():
        store = _normalize_store(_read_json(path))
        if store is not None:
            return store
    return _migrate_legacy()


def _mirror_account(acct: dict) -> dict:
    return {
        "version": 2,
        "saved_at": int(acct.get("saved_at") or acct.get("updated_at") or time.time()),
        "site": acct.get("site") or SITE_CN,
        "profile": dict(acct.get("profile") or {}),
        "cookies": dict(acct.get("cookies") or {}),
    }


def _sync_mirror(store: dict) -> None:
    active = store.get("active")
    acct = (store.get("accounts") or {}).get(str(active)) if active else None
    if acct:
        _ensure_home()
        _write_json(creds_path(), _mirror_account(acct))
    else:
        try:
            creds_path().unlink()
        except FileNotFoundError:
            pass


def _creds_view(acct: dict) -> dict:
    out = _mirror_account(acct)
    out.update({
        "id": str(acct.get("id")),
        "tags": list(acct.get("tags") or []),
        "note": acct.get("note") or "",
    })
    return out


def account_brief(acct: dict | None) -> dict | None:
    """给 JSON 信封/列表用的账号摘要（绝不包含 cookies）。"""
    if not isinstance(acct, dict):
        return None
    profile = acct.get("profile") or {}
    cookies = acct.get("cookies") or {}
    try:
        site = normalize_site(acct.get("site"))
    except ValueError:
        site = site_from_cookies(cookies)
    return {
        "id": str(acct.get("id") or profile.get("mid") or cookies.get("DedeUserID") or ""),
        "uname": profile.get("uname"),
        "site": site,
        "tags": list(acct.get("tags") or []),
        "note": acct.get("note") or "",
    }


def account_public(acct: dict, *, active_id: str | None = None) -> dict:
    out = account_brief(acct) or {}
    if active_id is not None:
        out["active"] = str(acct.get("id")) == str(active_id)
    out["mid"] = out.get("id")
    out["updated_at"] = acct.get("updated_at") or acct.get("saved_at")
    return out


def _candidate_text(accounts: dict) -> str:
    rows = []
    for acct in accounts.values():
        brief = account_brief(acct) or {}
        tags = ",".join(brief.get("tags") or [])
        label = brief.get("uname") or "未命名"
        rows.append(f"{brief.get('id')}（{label}{'；标签:' + tags if tags else ''}）")
    return "、".join(rows) if rows else "（无）"


def find_account(ref: str | None, *, store: dict | None = None) -> dict | None:
    """按 id → 昵称 → 唯一标签解析账号；找不到返回 None，匹配多个标签/昵称时抛 InputError。"""
    store = store or load_accounts_store()
    accounts = store.get("accounts") or {}
    if ref is None:
        return None
    text = str(ref).strip()
    if not text:
        return None
    if text in accounts:
        return accounts[text]
    # 昵称精确匹配（忽略大小写）
    key = text.casefold()
    by_name = [
        acct for acct in accounts.values()
        if str((acct.get("profile") or {}).get("uname") or "").strip().casefold() == key
    ]
    if len(by_name) == 1:
        return by_name[0]
    if len(by_name) > 1:
        ids = "、".join(str(a.get("id")) for a in by_name)
        raise InputError(
            f"昵称 {text!r} 对应多个账号：{ids}",
            hint="改用账号 id 选择；用 bili-muse accounts list 查看账号",
        )
    # 标签匹配（忽略大小写），必须唯一
    by_tag = [
        acct for acct in accounts.values()
        if any(str(t).strip().casefold() == key for t in (acct.get("tags") or []))
    ]
    if len(by_tag) == 1:
        return by_tag[0]
    if len(by_tag) > 1:
        ids = "、".join(str(a.get("id")) for a in by_tag)
        raise InputError(
            f"标签 {text!r} 对应多个账号：{ids}",
            hint="改用账号 id 或昵称；用 bili-muse accounts list 查看账号",
        )
    return None


def resolve_account(ref: str | None = None, *, store: dict | None = None) -> dict | None:
    """解析账号：显式 ref > 环境变量 BILI_MUSE_ACCOUNT > active。

    没有可用默认账号时返回 None（由调用方决定报 AuthError）；显式/环境变量找不到时报 InputError。
    """
    store = store or load_accounts_store()
    accounts = store.get("accounts") or {}
    explicit = ref is not None and str(ref).strip() != ""
    env_ref = (os.environ.get(ACCOUNT_ENV) or "").strip()
    target = str(ref).strip() if explicit else (env_ref or None)
    if target is None:
        active = store.get("active")
        return accounts.get(str(active)) if active else None
    acct = find_account(target, store=store)
    if acct is None:
        source = "账号" if explicit else f"环境变量 {ACCOUNT_ENV} 指定的账号"
        raise InputError(
            f"找不到{source}：{target!r}",
            hint=f"可用账号：{_candidate_text(accounts)}；用 bili-muse accounts list 查看",
        )
    return acct


def resolve_account_id(ref: str | None = None) -> str | None:
    acct = resolve_account(ref)
    return str(acct["id"]) if acct else None


def find_accounts_by_tag(tag: str) -> list[dict]:
    key = str(tag or "").strip().casefold()
    if not key:
        return []
    store = load_accounts_store()
    return [
        acct for acct in store["accounts"].values()
        if any(str(t).strip().casefold() == key for t in (acct.get("tags") or []))
    ]


def load_creds(account: str | None = None) -> dict | None:
    acct = resolve_account(account)
    return _creds_view(acct) if acct else None


def save_creds(
    cookies: dict,
    profile: dict | None = None,
    *,
    site: str | None = None,
    tags=None,
    note: str | None = None,
    activate: bool = False,
    account_id: str | None = None,
) -> Path:
    _ensure_home()
    filtered, detected = _prepare_cookies(cookies, site)
    store = load_accounts_store()
    accounts = store["accounts"]
    aid = str(account_id).strip() if account_id is not None and str(account_id).strip() else account_id_of(profile, filtered)
    now = int(time.time())
    existing = accounts.get(aid)
    new_tags = normalize_tags(tags) if tags is not None else []
    if existing:
        merged_tags = _merge_tags(existing.get("tags") or [], new_tags)
        new_note = (existing.get("note") or "") if note is None else str(note).strip()
        created_at = int(existing.get("created_at") or now)
        if profile is None:
            profile_new = dict(existing.get("profile") or {})
        else:
            profile_new = dict(profile)
    else:
        merged_tags = new_tags
        new_note = "" if note is None else str(note).strip()
        created_at = now
        profile_new = dict(profile or {})
    if not profile_new.get("mid") and aid.isdigit():
        profile_new["mid"] = int(aid)
    acct = {
        "id": aid,
        "site": detected,
        "tags": merged_tags,
        "note": new_note,
        "profile": profile_new,
        "cookies": filtered,
        "created_at": created_at,
        "updated_at": now,
        "saved_at": now,
    }
    accounts[aid] = acct
    active = store.get("active")
    if activate or not active or active not in accounts:
        store["active"] = aid
    store["accounts"] = accounts
    _save_store(store)
    _sync_mirror(store)
    if str(store.get("active") or "") == aid:
        return creds_path()
    return accounts_path()


def clear_creds(account: str | None = None) -> dict:
    """无参移除 active 账号；指定账号时移除该账号。不自动把其他账号设为 active。"""
    store = load_accounts_store()
    accounts = store["accounts"]
    removed = None
    explicit = account is not None and str(account).strip() != ""
    if explicit:
        acct = find_account(account, store=store)
        if acct is None:
            raise InputError(
                f"找不到账号：{account!r}",
                hint=f"可用账号：{_candidate_text(accounts)}",
            )
        removed = accounts.pop(str(acct["id"]))
        if str(store.get("active") or "") == str(acct["id"]):
            store["active"] = None
    else:
        active = store.get("active")
        if active and str(active) in accounts:
            removed = accounts.pop(str(active))
        store["active"] = None
    if removed is not None or accounts or accounts_path().exists():
        _save_store(store)
    _sync_mirror(store)
    return {
        "removed": account_brief(removed) if removed else None,
        "remaining": len(accounts),
        "active": store.get("active"),
    }


def clear_all_creds() -> dict:
    store = load_accounts_store()
    count = len(store.get("accounts") or {})
    store["accounts"] = {}
    store["active"] = None
    if count or accounts_path().exists():
        _save_store(store)
    _sync_mirror(store)
    return {"removed_count": count, "remaining": 0, "active": None}


def set_active(account: str) -> dict:
    if account is None or str(account).strip() == "":
        raise InputError("缺少要切换的账号", hint="用法：bili-muse accounts use <账号 id / 昵称 / 唯一标签>")
    store = load_accounts_store()
    acct = find_account(account, store=store)
    if acct is None:
        raise InputError(
            f"找不到账号：{account!r}",
            hint=f"可用账号：{_candidate_text(store['accounts'])}",
        )
    store["active"] = str(acct["id"])
    _save_store(store)
    _sync_mirror(store)
    return acct


def get_active_account() -> dict | None:
    store = load_accounts_store()
    active = store.get("active")
    return store["accounts"].get(str(active)) if active else None


def add_account_tags(account: str, tags) -> dict:
    new_tags = normalize_tags(tags)
    if not new_tags:
        raise InputError("至少需要指定一个标签（--add）")
    store = load_accounts_store()
    acct = _require_ref_account(account, store)
    acct["tags"] = _merge_tags(acct.get("tags") or [], new_tags)
    acct["updated_at"] = int(time.time())
    _save_store(store)
    return acct


def remove_account_tags(account: str, tags) -> dict:
    drop = {t.casefold() for t in normalize_tags(tags)}
    if not drop:
        raise InputError("至少需要指定一个标签（--remove）")
    store = load_accounts_store()
    acct = _require_ref_account(account, store)
    acct["tags"] = [t for t in (acct.get("tags") or []) if str(t).strip().casefold() not in drop]
    acct["updated_at"] = int(time.time())
    _save_store(store)
    return acct


def set_account_tags(account: str, tags) -> dict:
    if tags is None:
        raise InputError("请用 --set 指定标签列表（可为空字符串清空标签）")
    store = load_accounts_store()
    acct = _require_ref_account(account, store)
    acct["tags"] = normalize_tags(tags)
    acct["updated_at"] = int(time.time())
    _save_store(store)
    return acct


def _require_ref_account(account: str, store: dict) -> dict:
    if account is None or str(account).strip() == "":
        raise InputError("缺少账号", hint="用 bili-muse accounts list 查看账号")
    acct = find_account(account, store=store)
    if acct is None:
        raise InputError(
            f"找不到账号：{account!r}",
            hint=f"可用账号：{_candidate_text(store['accounts'])}",
        )
    return acct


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
    tags=None,
    note: str | None = None,
    activate: bool = False,
) -> None:
    """came_from：这张码是由哪个站切过来的（用于防止 48007 来回切死循环）；
    session：预登录会话的辅助 Cookie（buvid3/buvid4/b_nut 等，不是账号凭证）；
    tags/note/activate：扫码成功时写入账号的标签、备注，以及是否切换为 active。"""
    _ensure_home()
    _write_json(
        pending_qr_path(),
        {
            "qrcode_key": qrcode_key,
            "login_url": login_url,
            "site": normalize_site(site),
            "came_from": came_from,
            "session": dict(session or {}),
            "tags": normalize_tags(tags) if tags is not None else [],
            "note": str(note or "").strip(),
            "activate": bool(activate),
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


def frames_dir() -> Path:
    return home_dir() / "frames"


# ---------- 密码 / 短信登录的临时状态 ----------
# 只保存临时 token/会话/待写入的账号选项；绝不保存密码、邮箱、手机号或短信验证码。

def pending_login_path() -> Path:
    return home_dir() / "pending_login.json"


def captcha_html_path() -> Path:
    return home_dir() / "login-captcha.html"


def save_pending_captcha(
    *,
    site: str,
    captcha_type: str,
    token: str,
    gt: str = "",
    challenge: str = "",
    session: dict | None = None,
) -> None:
    """记录一次人工验证码预请求（token 一次性；session 为预登录辅助 Cookie）。"""
    _ensure_home()
    _write_json(
        pending_login_path(),
        {
            "kind": "captcha",
            "site": normalize_site(site),
            "captcha_type": str(captcha_type or ""),
            "token": str(token or ""),
            "gt": str(gt or ""),
            "challenge": str(challenge or ""),
            "session": dict(session or {}),
            "created_at": int(time.time()),
        },
    )


def save_pending_sms(
    *,
    site: str,
    captcha_key: str,
    cid: str,
    session: dict | None = None,
    tags=None,
    note: str | None = None,
    activate: bool = False,
) -> None:
    """短信发码成功后记录 captcha_key / 区号 / 账号选项；不保存手机号。"""
    _ensure_home()
    _write_json(
        pending_login_path(),
        {
            "kind": "sms",
            "site": normalize_site(site),
            "captcha_key": str(captcha_key or ""),
            "cid": str(cid or "86"),
            "session": dict(session or {}),
            "tags": normalize_tags(tags) if tags is not None else [],
            "note": str(note or "").strip(),
            "activate": bool(activate),
            "created_at": int(time.time()),
        },
    )


def load_pending_login() -> dict | None:
    return _read_json(pending_login_path())


def clear_pending_login() -> None:
    """清除待完成的验证码/短信登录状态，并删掉本地人工验证码辅助页。"""
    for path in (pending_login_path(), captcha_html_path()):
        try:
            path.unlink()
        except FileNotFoundError:
            pass
