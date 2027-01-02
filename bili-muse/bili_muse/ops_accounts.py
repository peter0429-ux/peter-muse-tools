"""本地多账号管理：accounts list / use / tag / remove（只改本地状态，不访问 B 站）。"""

from __future__ import annotations

from . import config
from .errors import InputError


def _store_view() -> tuple[dict, str | None, dict | None]:
    store = config.load_accounts_store()
    active_id = store.get("active")
    active = store["accounts"].get(str(active_id)) if active_id else None
    return store, active_id, active


def list_accounts() -> dict:
    store, active_id, active = _store_view()
    accounts = [
        config.account_public(acct, active_id=active_id)
        for acct in store["accounts"].values()
    ]
    out = {
        "ok": True,
        "action": "accounts_list",
        "active": active_id,
        "count": len(accounts),
        "accounts": accounts,
    }
    if active:
        out["site"] = config.account_brief(active)["site"]
        out["account"] = config.account_brief(active)
    return out


def use_account(account: str) -> dict:
    if account is None or str(account).strip() == "":
        raise InputError("缺少要切换的账号", hint="用法：bili-muse accounts use <账号 id / 昵称 / 唯一标签>")
    acct = config.set_active(account)
    brief = config.account_brief(acct)
    return {
        "ok": True,
        "action": "accounts_use",
        "site": brief["site"],
        "account": brief,
        "active": brief["id"],
        "message": f"已把默认账号切换为 {brief.get('uname') or brief['id']}（UID {brief['id']}）",
    }


def tag_account(
    account: str,
    *,
    add=None,
    remove=None,
    set_tags=None,
) -> dict:
    """给账号增/删/替换标签；set_tags 可传空列表/空字符串清空全部标签。"""
    if set_tags is not None and (add is not None or remove is not None):
        raise InputError("--set 不能与 --add / --remove 同时使用")
    if add is None and remove is None and set_tags is None:
        raise InputError("至少指定 --add / --remove / --set 之一", hint="例：accounts tag muse --add user")
    store = config.load_accounts_store()
    acct = config.find_account(account, store=store)
    if acct is None:
        raise InputError(f"找不到账号：{account!r}", hint="用 bili-muse accounts list 查看账号")
    aid = str(acct["id"])
    if set_tags is not None:
        acct = config.set_account_tags(aid, set_tags)
    else:
        if add is not None:
            acct = config.add_account_tags(aid, add)
        if remove is not None:
            acct = config.remove_account_tags(aid, remove)
    brief = config.account_brief(acct)
    store, active_id, _active = _store_view()
    out = {
        "ok": True,
        "action": "accounts_tag",
        "site": brief["site"],
        "account": brief,
        "account_detail": config.account_public(acct, active_id=active_id),
        "tags": brief["tags"],
    }
    return out


def remove_account(account: str) -> dict:
    if account is None or str(account).strip() == "":
        raise InputError("缺少要移除的账号", hint="用 bili-muse accounts list 查看账号")
    info = config.clear_creds(account)
    removed = info.get("removed")
    out = {
        "ok": True,
        "action": "accounts_remove",
        "removed": removed,
        "remaining": info["remaining"],
        "active": info["active"],
    }
    if removed:
        out["site"] = removed.get("site")
        out["account"] = removed
    return out
