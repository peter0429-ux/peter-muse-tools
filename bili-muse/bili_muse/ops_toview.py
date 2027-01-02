"""稍后观看（toview）：列出 / 加入 / 移除当前登录账号自己的稍后观看列表。"""

from __future__ import annotations

import time

from . import config
from .bridge import normalize_bvids
from .common import (
    cred_site,
    done,
    dry_run,
    is_finished,
    post_form,
    raise_partial_failure,
    require_creds,
)
from .errors import AuthError, BiliMuseError, InputError
from .http import BiliClient
from .ops_fav import MAX_VIDEOS_PER_CALL, _who, validate_video_count, video_brief, videos_text
from .ops_im import fetch_video

LIST_URL = "https://api.bilibili.com/x/v2/history/toview"
ADD_URL = "https://api.bilibili.com/x/v2/history/toview/add"
DEL_URL = "https://api.bilibili.com/x/v2/history/toview/del"

WRITE_INTERVAL = 1.0


def _csrf(client: BiliClient) -> str:
    csrf = str(client.cookies.get("bili_jct") or "").strip()
    if not csrf:
        raise AuthError("本地登录凭据缺少 bili_jct（CSRF）", hint="重新登录该账号后再试")
    return csrf


def _normalize_item(raw: dict) -> dict | None:
    if not isinstance(raw, dict):
        return None
    owner = raw.get("owner") if isinstance(raw.get("owner"), dict) else {}
    return {
        "bvid": raw.get("bvid"),
        "aid": raw.get("aid"),
        "title": raw.get("title") or "",
        "author": owner.get("name") or raw.get("author") or "",
        "author_mid": owner.get("mid"),
        "cover": raw.get("pic") or raw.get("cover") or "",
        "duration": raw.get("duration"),
        "progress": raw.get("progress"),
        "finished": is_finished(raw.get("progress"), raw.get("duration")),
        "add_at": raw.get("add_at"),
        "cid": raw.get("cid"),
    }


def add_toview_raw(client: BiliClient, aid: int):
    form = {"aid": aid, "csrf": _csrf(client), "viewed": "false"}
    return post_form(client, ADD_URL, form)


def remove_toview_raw(client: BiliClient, aid: int):
    form = {"aid": aid, "csrf": _csrf(client), "viewed": "false"}
    return post_form(client, DEL_URL, form)


def list_watch_later(account: str | None = None) -> dict:
    creds = require_creds(account)
    site = cred_site(creds)
    client = BiliClient(creds["cookies"], site=site)
    try:
        data = client.data("GET", LIST_URL)
    finally:
        client.close()
    if isinstance(data, dict):
        raw_list = data.get("list") or data.get("items") or []
    elif isinstance(data, list):
        raw_list = data
    else:
        raw_list = []
    items = []
    for raw in raw_list:
        item = _normalize_item(raw)
        if item is not None:
            items.append(item)
    return {
        "ok": True,
        "action": "watch_later_list",
        "site": site,
        "account": config.account_brief(creds),
        "count": len(items),
        "items": items,
    }


def add_watch_later(
    videos,
    *,
    yes: bool = False,
    account: str | None = None,
) -> dict:
    bvids = validate_video_count(normalize_bvids(videos))
    creds = require_creds(account)
    site = cred_site(creds)
    who = _who(creds)
    client = BiliClient(creds["cookies"], site=site)
    try:
        videos_full = [fetch_video(client, bvid) for bvid in bvids]
        briefs = [video_brief(v) for v in videos_full]
        summary = f"把 {len(briefs)} 个视频加入账号 {who}的稍后观看：{videos_text(briefs)}"
        preview = {"videos": briefs, "count": len(briefs)}
        if not yes:
            return dry_run("watch_later_add", summary, preview, site=site, account=creds)

        succeeded: list[str] = []
        items: list[dict] = []
        for idx, video in enumerate(videos_full):
            if idx > 0:
                time.sleep(WRITE_INTERVAL)
            label = f"《{video.get('title') or ''}》（{video.get('bvid')}）"
            try:
                add_toview_raw(client, int(video["aid"]))
            except BiliMuseError as exc:
                if succeeded:
                    raise_partial_failure(exc, succeeded, failed=label, action="加入稍后观看")
                raise
            succeeded.append(label)
            items.append({"bvid": video["bvid"], "aid": video["aid"], "title": video.get("title") or "", "status": "added"})
    finally:
        client.close()
    return done(
        "watch_later_add",
        summary,
        {"videos": briefs, "added_count": len(items), "items": items},
        site=site,
        account=creds,
    )


def remove_watch_later(
    videos,
    *,
    yes: bool = False,
    account: str | None = None,
) -> dict:
    bvids = validate_video_count(normalize_bvids(videos))
    creds = require_creds(account)
    site = cred_site(creds)
    who = _who(creds)
    client = BiliClient(creds["cookies"], site=site)
    try:
        videos_full = [fetch_video(client, bvid) for bvid in bvids]
        briefs = [video_brief(v) for v in videos_full]
        summary = f"从账号 {who}的稍后观看移除 {len(briefs)} 个视频：{videos_text(briefs)}"
        preview = {"videos": briefs, "count": len(briefs)}
        if not yes:
            return dry_run("watch_later_remove", summary, preview, site=site, account=creds)

        succeeded: list[str] = []
        items: list[dict] = []
        for idx, video in enumerate(videos_full):
            if idx > 0:
                time.sleep(WRITE_INTERVAL)
            label = f"《{video.get('title') or ''}》（{video.get('bvid')}）"
            try:
                remove_toview_raw(client, int(video["aid"]))
            except BiliMuseError as exc:
                if succeeded:
                    raise_partial_failure(exc, succeeded, failed=label, action="移出稍后观看")
                raise
            succeeded.append(label)
            items.append({"bvid": video["bvid"], "aid": video["aid"], "title": video.get("title") or "", "status": "removed"})
    finally:
        client.close()
    return done(
        "watch_later_remove",
        summary,
        {"videos": briefs, "removed_count": len(items), "items": items},
        site=site,
        account=creds,
    )


# 兼容 MCP 工具名风格
watch_later_list = list_watch_later
watch_later_add = add_watch_later
watch_later_remove = remove_watch_later
