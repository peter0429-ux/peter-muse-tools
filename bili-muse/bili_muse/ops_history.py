"""观看历史：读取当前登录账号自己的 B 站历史记录（只读，游标分页）。"""

from __future__ import annotations

from . import config
from .common import cred_site, is_finished, require_creds
from .errors import ApiError, InputError
from .http import BiliClient

HISTORY_URL = "https://api.bilibili.com/x/web-interface/history/cursor"
HISTORY_TYPES = ("archive", "all", "live", "article")
DEFAULT_LIMIT = 30
MAX_LIMIT = 100
PAGE_SIZE = 30


def _validate(limit, history_type) -> tuple[int, str]:
    try:
        n = int(limit)
    except (TypeError, ValueError) as exc:
        raise InputError(f"--limit 必须是正整数，收到：{limit!r}") from exc
    if n < 1:
        raise InputError("--limit 必须 ≥ 1")
    if n > MAX_LIMIT:
        raise InputError(f"单次最多读取 {MAX_LIMIT} 条历史，当前请求 {n} 条", hint="分多次读取或减小 --limit")
    kind = str(history_type or "archive").strip().lower()
    if kind not in HISTORY_TYPES:
        raise InputError(
            f"未知历史类型：{history_type!r}",
            hint="--type 只支持 archive（默认）/ all / live / article",
        )
    return n, kind


def _normalize_item(raw: dict) -> dict | None:
    if not isinstance(raw, dict):
        return None
    history = raw.get("history") if isinstance(raw.get("history"), dict) else {}
    business = history.get("business") or raw.get("business") or "archive"
    aid = history.get("oid")
    if aid is None:
        aid = raw.get("aid", raw.get("oid"))
    bvid = history.get("bvid") or raw.get("bvid")
    if bvid is None and raw.get("bvid"):
        bvid = raw.get("bvid")
    duration = raw.get("duration")
    progress = raw.get("progress")
    owner = raw.get("owner") if isinstance(raw.get("owner"), dict) else {}
    author = raw.get("author_name") or owner.get("name") or raw.get("author") or ""
    author_mid = raw.get("author_mid")
    if author_mid is None:
        author_mid = owner.get("mid")
    return {
        "bvid": bvid,
        "aid": aid,
        "business": business,
        "title": raw.get("title") or "",
        "author": author,
        "author_mid": author_mid,
        "cover": raw.get("cover") or raw.get("pic") or "",
        "duration": duration,
        "progress": progress,
        "finished": is_finished(progress, duration),
        "view_at": raw.get("view_at"),
        "uri": raw.get("uri"),
        "tag_name": raw.get("tag_name"),
    }


def get_history(
    limit: int = DEFAULT_LIMIT,
    history_type: str = "archive",
    *,
    account: str | None = None,
) -> dict:
    n, kind = _validate(limit, history_type)
    creds = require_creds(account)
    site = cred_site(creds)
    brief = config.account_brief(creds)

    items: list[dict] = []
    cursor_out: dict | None = None
    pages = 0
    client = BiliClient(creds["cookies"], site=site)
    try:
        params: dict = {"type": kind, "ps": min(n, PAGE_SIZE)}
        while len(items) < n:
            data = client.data("GET", HISTORY_URL, params=params)
            pages += 1
            if not isinstance(data, dict):
                raise ApiError("历史记录接口返回结构异常")
            raw_list = data.get("list") or []
            if not isinstance(raw_list, list):
                raise ApiError("历史记录接口返回结构异常（list 不是数组）")
            for raw in raw_list:
                item = _normalize_item(raw)
                if item is None:
                    continue
                if kind == "archive" and item.get("business") not in (None, "", "archive"):
                    continue
                items.append(item)
                if len(items) >= n:
                    break
            cursor = data.get("cursor") if isinstance(data.get("cursor"), dict) else None
            cursor_out = cursor
            if len(items) >= n or not raw_list or not cursor:
                break
            next_view_at = cursor.get("view_at")
            if not next_view_at:
                break
            next_params = {
                "type": kind,
                "ps": min(n - len(items), PAGE_SIZE),
                "max": cursor.get("max", 0),
                "view_at": next_view_at,
                "business": cursor.get("business") or params.get("business") or kind,
            }
            # 游标没有前进就停，避免接口异常时死循环
            if (next_params["max"], next_params["view_at"], next_params["business"]) == (
                params.get("max"), params.get("view_at"), params.get("business")
            ):
                break
            params = next_params
    finally:
        client.close()

    has_more = False
    if cursor_out and cursor_out.get("view_at") and len(items) >= n:
        has_more = True
    out = {
        "ok": True,
        "action": "history",
        "site": site,
        "count": len(items),
        "limit": n,
        "type": kind,
        "has_more": has_more,
        "items": items,
    }
    if brief:
        out["account"] = brief
    if cursor_out is not None:
        out["cursor"] = {
            "max": cursor_out.get("max"),
            "view_at": cursor_out.get("view_at"),
            "business": cursor_out.get("business"),
        }
    return out


history = get_history
