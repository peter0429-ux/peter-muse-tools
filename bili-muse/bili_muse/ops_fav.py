"""收藏夹：列出 / 创建 / 加入视频 / 移除视频（只能操作当前登录账号自己的收藏夹）。"""

from __future__ import annotations

import time

from . import config
from .bridge import normalize_bvids
from .common import (
    cred_site,
    done,
    dry_run,
    post_form,
    raise_partial_failure,
    require_creds,
)
from .errors import ApiError, AuthError, BiliMuseError, InputError
from .http import BiliClient
from .ops_im import fetch_video

LIST_URL = "https://api.bilibili.com/x/v3/fav/folder/created/list-all"
ADD_FOLDER_URL = "https://api.bilibili.com/x/v3/fav/folder/add"
DEAL_URL = "https://api.bilibili.com/x/v3/fav/resource/deal"
BATCH_DEL_URL = "https://api.bilibili.com/x/v3/fav/resource/batch-del"

MAX_VIDEOS_PER_CALL = 20
WRITE_INTERVAL = 1.0
FOLDER_TITLE_MAX = 40
FOLDER_INTRO_MAX = 200


def _who(creds: dict) -> str:
    brief = config.account_brief(creds) or {}
    name = brief.get("uname") or "未命名账号"
    return f"{name}（UID {brief.get('id')}）"


def _uid_of(creds: dict) -> int:
    profile = creds.get("profile") or {}
    raw = profile.get("mid") or creds.get("id") or (creds.get("cookies") or {}).get("DedeUserID")
    text = str(raw or "").strip()
    if not text.isdigit() or int(text) <= 0:
        raise InputError("无法确定当前账号 UID，请重新登录该账号")
    return int(text)


def _csrf(client: BiliClient) -> str:
    csrf = str(client.cookies.get("bili_jct") or "").strip()
    if not csrf:
        raise AuthError("本地登录凭据缺少 bili_jct（CSRF）", hint="重新登录该账号后再试")
    return csrf


def validate_folder_title(title: str) -> str:
    if not isinstance(title, str) or not title.strip():
        raise InputError("收藏夹标题不能为空（--title / --folder）")
    text = title.strip()
    if len(text) > FOLDER_TITLE_MAX:
        raise InputError(f"收藏夹标题最多 {FOLDER_TITLE_MAX} 字，当前 {len(text)} 字")
    return text


def validate_folder_intro(intro: str | None) -> str:
    text = "" if intro is None else str(intro).strip()
    if len(text) > FOLDER_INTRO_MAX:
        raise InputError(f"收藏夹简介最多 {FOLDER_INTRO_MAX} 字，当前 {len(text)} 字")
    return text


def validate_video_count(bvids: list[str]) -> list[str]:
    if not bvids:
        raise InputError("至少需要指定 1 个视频（--bvid）")
    if len(bvids) > MAX_VIDEOS_PER_CALL:
        raise InputError(
            f"单次最多操作 {MAX_VIDEOS_PER_CALL} 个视频，当前 {len(bvids)} 个",
            hint="分多次执行，每次不超过 20 个",
        )
    return bvids


def video_brief(video: dict) -> dict:
    return {
        "bvid": video.get("bvid"),
        "aid": video.get("aid"),
        "title": video.get("title") or "",
        "author": video.get("author") or "",
    }


def videos_text(videos: list[dict]) -> str:
    return "、".join(f"《{v.get('title') or ''}》（{v.get('bvid')}）" for v in videos)


def folder_public(folder: dict) -> dict:
    return {
        "id": folder.get("id"),
        "title": folder.get("title") or "",
        "intro": folder.get("intro") or "",
        "media_count": folder.get("media_count") or 0,
        "private": bool(folder.get("private")),
    }


def _normalize_folder(raw: dict) -> dict | None:
    if not isinstance(raw, dict):
        return None
    raw_id = raw.get("id", raw.get("fid", raw.get("media_id")))
    try:
        fid = int(raw_id)
    except (TypeError, ValueError):
        return None
    try:
        attr = int(raw.get("attr") or 0)
    except (TypeError, ValueError):
        attr = 0
    private = bool(attr & 1)
    if not attr and raw.get("privacy") is not None:
        try:
            private = bool(int(raw.get("privacy")))
        except (TypeError, ValueError):
            private = bool(raw.get("privacy"))
    try:
        media_count = int(raw.get("media_count") or 0)
    except (TypeError, ValueError):
        media_count = 0
    return {
        "id": fid,
        "title": str(raw.get("title") or raw.get("name") or ""),
        "intro": str(raw.get("intro") or raw.get("description") or ""),
        "media_count": media_count,
        "private": private,
        "attr": attr,
    }


def _folder_hint(folders: list[dict]) -> str:
    if not folders:
        return "当前账号还没有收藏夹，可先用 favorites create 创建"
    names = "、".join(f"《{f['title']}》（ID {f['id']}）" for f in folders[:10])
    return f"当前账号已有收藏夹：{names}；可用 --folder 或 --folder-id 指定"


def parse_folder_id(value) -> int:
    text = str(value if value is not None else "").strip()
    if not text.isdigit() or int(text) <= 0:
        raise InputError(f"--folder-id 必须是正整数，收到：{value!r}")
    return int(text)


def find_folder(
    folders: list[dict],
    *,
    folder: str | None = None,
    folder_id=None,
) -> dict | None:
    """按 folder_id 或标题查收藏夹；folder_id 不存在/不一致或同名多个时报错；按名找不到返回 None。"""
    if folder_id is not None and str(folder_id).strip() != "":
        fid = parse_folder_id(folder_id)
        matches = [f for f in folders if f["id"] == fid]
        if not matches:
            raise InputError(f"找不到收藏夹 ID {fid}", hint=_folder_hint(folders))
        found = matches[0]
        if folder is not None and str(folder).strip() and found["title"] != str(folder).strip():
            raise InputError(
                f"收藏夹 ID {fid} 的标题是《{found['title']}》，与 --folder {str(folder).strip()!r} 不一致",
                hint="只保留其中一个参数，或确认收藏夹 ID/标题",
            )
        return found
    if folder is None or not str(folder).strip():
        return None
    name = str(folder).strip()
    matches = [f for f in folders if f["title"] == name]
    if not matches:
        matches = [f for f in folders if f["title"].casefold() == name.casefold()]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        ids = "、".join(str(f["id"]) for f in matches)
        raise InputError(
            f"有 {len(matches)} 个同名收藏夹《{name}》（ID：{ids}）",
            hint="改用 --folder-id 指定要操作哪一个",
        )
    return None


def list_folders_raw(client: BiliClient, mid: int) -> list[dict]:
    data = client.data(
        "GET",
        LIST_URL,
        params={"up_mid": mid, "type": 2, "web_location": "333.1387"},
    )
    if isinstance(data, dict):
        raw_list = data.get("list") or data.get("folders") or []
    elif isinstance(data, list):
        raw_list = data
    else:
        raw_list = []
    folders = []
    for raw in raw_list:
        folder = _normalize_folder(raw)
        if folder is not None:
            folders.append(folder)
    return folders


def create_folder_raw(
    client: BiliClient,
    mid: int,
    *,
    title: str,
    intro: str = "",
    private: bool = False,
) -> dict:
    form = {
        "title": title,
        "intro": intro,
        "privacy": 1 if private else 0,
        "cover": "",
        "csrf": _csrf(client),
    }
    data = post_form(client, ADD_FOLDER_URL, form)
    new_id = None
    if isinstance(data, dict):
        raw_id = data.get("id", data.get("fid", data.get("media_id")))
        try:
            new_id = int(raw_id) if raw_id is not None else None
        except (TypeError, ValueError):
            new_id = None
    if new_id is None:
        # 个别响应不回 id：重新列一次收藏夹，按刚创建的唯一标题找回
        try:
            folders = list_folders_raw(client, mid)
        except BiliMuseError:
            folders = []
        matches = [f for f in folders if f["title"] == title]
        if len(matches) == 1:
            return matches[0]
        raise ApiError(
            "收藏夹创建请求已成功，但接口未返回收藏夹 ID，且无法在列表中唯一确认",
            hint="执行 bili-muse favorites list 查看是否已创建成功；不要直接重试创建",
        )
    return {
        "id": new_id,
        "title": title,
        "intro": intro,
        "media_count": 0,
        "private": bool(private),
        "attr": 1 if private else 0,
    }


def add_resource_raw(client: BiliClient, aid: int, folder_id: int) -> object:
    form = {
        "rid": aid,
        "type": 2,
        "add_media_ids": str(folder_id),
        "del_media_ids": "",
        "csrf": _csrf(client),
    }
    return post_form(client, DEAL_URL, form)


def remove_resources_raw(client: BiliClient, folder_id: int, aids: list[int]) -> object:
    form = {
        "media_id": folder_id,
        "resources": ",".join(f"{aid}:2" for aid in aids),
        "csrf": _csrf(client),
    }
    return post_form(client, BATCH_DEL_URL, form)


def _fetch_videos(client: BiliClient, bvids: list[str]) -> list[dict]:
    return [fetch_video(client, bvid) for bvid in bvids]


# ---------- 对外操作 ----------

def list_favorites(account: str | None = None) -> dict:
    creds = require_creds(account)
    site = cred_site(creds)
    mid = _uid_of(creds)
    client = BiliClient(creds["cookies"], site=site)
    try:
        folders = list_folders_raw(client, mid)
    finally:
        client.close()
    out = {
        "ok": True,
        "action": "favorites_list",
        "site": site,
        "account": config.account_brief(creds),
        "count": len(folders),
        "folders": [folder_public(f) for f in folders],
        "uid": mid,
    }
    return out


def create_favorite(
    title: str,
    intro: str = "",
    private: bool = False,
    *,
    yes: bool = False,
    account: str | None = None,
) -> dict:
    title_norm = validate_folder_title(title)
    intro_norm = validate_folder_intro(intro)
    creds = require_creds(account)
    site = cred_site(creds)
    mid = _uid_of(creds)
    who = _who(creds)
    privacy_text = "私有" if private else "公开"
    summary = f"在账号 {who} 创建{privacy_text}收藏夹《{title_norm}》"
    if intro_norm:
        summary += f"，简介：「{intro_norm}」"
    preview = {
        "folder": {
            "title": title_norm,
            "intro": intro_norm,
            "private": bool(private),
        },
        "owner": config.account_brief(creds),
    }
    if not yes:
        return dry_run("favorites_create", summary, preview, site=site, account=creds)
    client = BiliClient(creds["cookies"], site=site)
    try:
        folder = create_folder_raw(client, mid, title=title_norm, intro=intro_norm, private=bool(private))
    finally:
        client.close()
    return done(
        "favorites_create",
        summary,
        {"folder": folder_public(folder)},
        site=site,
        account=creds,
    )


def add_favorites(
    videos,
    *,
    folder: str | None = None,
    folder_id=None,
    yes: bool = False,
    account: str | None = None,
) -> dict:
    bvids = validate_video_count(normalize_bvids(videos))
    if (folder is None or not str(folder).strip()) and (folder_id is None or str(folder_id).strip() == ""):
        raise InputError("需要指定收藏夹：--folder <名称> 或 --folder-id <ID>")
    creds = require_creds(account)
    site = cred_site(creds)
    mid = _uid_of(creds)
    who = _who(creds)
    client = BiliClient(creds["cookies"], site=site)
    try:
        folders = list_folders_raw(client, mid)
        target_folder = find_folder(folders, folder=folder, folder_id=folder_id)
        if target_folder is None:
            raise InputError(f"找不到名为《{str(folder).strip()}》的收藏夹", hint=_folder_hint(folders))
        videos_full = _fetch_videos(client, bvids)
        briefs = [video_brief(v) for v in videos_full]
        fid = target_folder["id"]
        title = target_folder["title"]
        summary = f"把 {len(briefs)} 个视频加入账号 {who}的收藏夹《{title}》（ID {fid}）：{videos_text(briefs)}"
        preview = {
            "folder": folder_public(target_folder),
            "videos": briefs,
            "count": len(briefs),
        }
        if not yes:
            return dry_run("favorites_add", summary, preview, site=site, account=creds)

        succeeded: list[str] = []
        items: list[dict] = []
        for idx, video in enumerate(videos_full):
            if idx > 0:
                time.sleep(WRITE_INTERVAL)
            label = f"《{video.get('title') or ''}》（{video.get('bvid')}）"
            try:
                add_resource_raw(client, int(video["aid"]), fid)
            except BiliMuseError as exc:
                if succeeded:
                    raise_partial_failure(exc, succeeded, failed=label, action="加入收藏夹")
                raise
            succeeded.append(label)
            items.append({"bvid": video["bvid"], "aid": video["aid"], "title": video.get("title") or "", "status": "added"})
    finally:
        client.close()
    return done(
        "favorites_add",
        summary,
        {
            "folder": folder_public(target_folder),
            "videos": briefs,
            "added_count": len(items),
            "items": items,
        },
        site=site,
        account=creds,
    )


def remove_favorites(
    videos,
    *,
    folder: str | None = None,
    folder_id=None,
    yes: bool = False,
    account: str | None = None,
) -> dict:
    bvids = validate_video_count(normalize_bvids(videos))
    if (folder is None or not str(folder).strip()) and (folder_id is None or str(folder_id).strip() == ""):
        raise InputError("需要指定收藏夹：--folder <名称> 或 --folder-id <ID>")
    creds = require_creds(account)
    site = cred_site(creds)
    mid = _uid_of(creds)
    who = _who(creds)
    client = BiliClient(creds["cookies"], site=site)
    try:
        folders = list_folders_raw(client, mid)
        target_folder = find_folder(folders, folder=folder, folder_id=folder_id)
        if target_folder is None:
            raise InputError(f"找不到名为《{str(folder).strip()}》的收藏夹", hint=_folder_hint(folders))
        videos_full = _fetch_videos(client, bvids)
        briefs = [video_brief(v) for v in videos_full]
        fid = target_folder["id"]
        title = target_folder["title"]
        aids = [int(v["aid"]) for v in videos_full]
        summary = f"从账号 {who}的收藏夹《{title}》（ID {fid}）移除 {len(briefs)} 个视频：{videos_text(briefs)}"
        preview = {
            "folder": folder_public(target_folder),
            "videos": briefs,
            "count": len(briefs),
        }
        if not yes:
            return dry_run("favorites_remove", summary, preview, site=site, account=creds)
        remove_resources_raw(client, fid, aids)
    finally:
        client.close()
    return done(
        "favorites_remove",
        summary,
        {
            "folder": folder_public(target_folder),
            "videos": briefs,
            "removed_count": len(briefs),
            "items": [
                {"bvid": v["bvid"], "aid": v["aid"], "title": v["title"], "status": "removed"}
                for v in briefs
            ],
        },
        site=site,
        account=creds,
    )


# 兼容更长的别名
favorites_list = list_favorites
favorites_create = create_favorite
favorites_add = add_favorites
favorites_remove = remove_favorites
