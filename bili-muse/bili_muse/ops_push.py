"""统一推送入口 push-videos：把一组视频通过私信、收藏夹或稍后观看推到目标用户账号。

- via=dm：用发送账号（--from，默认唯一 muse 标签账号，否则 active）先发可选文字私信，
  再逐个发送 msg_type=7 分享卡片；每条消息间隔约 1 秒，单次最多 20 个视频。
- via=favorite：在目标账号（必须是本机已登录账号）里自动创建/复用收藏夹并逐个加入视频。
- via=watch-later：把视频逐个加入目标账号的稍后观看。
写操作默认只预演；--yes（MCP 为 confirmed=true）才执行。
"""

from __future__ import annotations

import os

from . import config, ops_fav, ops_im, ops_toview
from .bridge import normalize_bvids
from .common import cred_site, done, dry_run, raise_partial_failure, require_creds
from .errors import BiliMuseError, InputError
from .http import BiliClient

PUSH_INTERVAL = 1.0
MAX_VIDEOS = 20
NEXT_HINT = (
    "把 preview.summary（以及 preview 里的发件账号、收件人/目标账号、视频清单和推送方式）在聊天里告诉用户；"
    "用户明确同意后，用同样的命令加 --yes 重新执行。"
)


def _normalize_via(via) -> str:
    text = str(via if via is not None else "dm").strip().lower().replace("_", "-")
    if text in ("dm", "message", "私信"):
        return "dm"
    if text in ("favorite", "favorites", "favourite", "favourites", "fav", "收藏夹"):
        return "favorite"
    if text in ("watch-later", "watchlater", "later", "toview", "稍后观看"):
        return "watch-later"
    raise InputError(
        f"未知推送方式：{via!r}",
        hint="--via 只支持 dm / favorite / watch-later",
    )


def _nonempty(value) -> bool:
    return value is not None and str(value).strip() != ""


def _resolve_target(to) -> tuple[int, dict | None]:
    raw = str(to if to is not None else "").strip()
    if not raw:
        raise InputError("缺少推送目标 --to", hint="--to 可以传账号 id、昵称、唯一标签或纯数字 UID")
    store = config.load_accounts_store()
    acct = None
    if raw.isdigit():
        acct = store["accounts"].get(str(int(raw)))
    else:
        acct = config.find_account(raw, store=store)
    if acct is not None:
        return ops_im.parse_uid(acct["id"]), acct
    if raw.isdigit():
        return ops_im.parse_uid(raw), None
    raise InputError(
        f"找不到账号或无效 UID：{raw!r}",
        hint="--to 可以传本地账号 id / 昵称 / 唯一标签，或纯数字 UID；用 bili-muse accounts list 查看本地账号",
    )


def _resolve_dm_sender(from_account):
    if _nonempty(from_account):
        return require_creds(from_account)
    # 环境变量显式覆盖默认账号时优先环境变量
    if (os.environ.get(config.ACCOUNT_ENV) or "").strip():
        return require_creds(None)
    muses = config.find_accounts_by_tag("muse")
    if len(muses) == 1:
        return require_creds(str(muses[0]["id"]))
    return require_creds(None)


def _who(creds: dict) -> str:
    brief = config.account_brief(creds) or {}
    name = brief.get("uname") or "未命名账号"
    return f"{name}（UID {brief.get('id')}）"


def _video_card(video: dict, headline: str) -> dict:
    return {
        "id": video["aid"],
        "source": 5,
        "bvid": video["bvid"],
        "title": video["title"],
        "author": video["author"],
        "thumb": video["cover"],
        "url": f"https://www.bilibili.com/video/{video['bvid']}",
        "headline": headline,
    }


def _video_label(video: dict) -> str:
    return f"《{video.get('title') or ''}》（{video.get('bvid')}）"


def _push_dm(
    bvids: list[str],
    *,
    to,
    from_account,
    text,
    card_note,
    folder,
    folder_id,
    intro,
    private: bool,
    yes: bool,
) -> dict:
    if _nonempty(folder) or _nonempty(folder_id) or intro is not None or private:
        raise InputError(
            "--folder / --folder-id / --intro / --private 只能用于 --via favorite",
            hint="私信推送用 --text（可选文字私信）和 --card-note（卡片附言）",
        )
    text_body = str(text).strip() if text is not None else ""
    headline = str(card_note).strip() if card_note is not None else ""
    target_uid, target_acct = _resolve_target(to)
    sender = _resolve_dm_sender(from_account)
    site = cred_site(sender)
    sender_brief = config.account_brief(sender)
    client = BiliClient(sender["cookies"], site=site)
    try:
        target = ops_im.lookup_user(client, target_uid)
        if not target.get("name") and target_acct:
            target["name"] = (target_acct.get("profile") or {}).get("uname")
        videos = [ops_im.fetch_video(client, bvid) for bvid in bvids]
        cards = [_video_card(v, headline) for v in videos]
        briefs = [ops_fav.video_brief(v) for v in videos]
        who = ops_im.describe_target(target)
        sender_who = _who(sender)
        lead = (
            f"用账号 {sender_who} 先给 {who} 发文字私信「{text_body}」，再"
            if text_body else f"用账号 {sender_who} "
        )
        summary = f"{lead}把 {len(briefs)} 个视频以分享卡片私信发给 {who}：{ops_fav.videos_text(briefs)}"
        if headline:
            summary += f"（卡片附言：「{headline}」）"
        preview = {
            "via": "dm",
            "sender": sender_brief,
            "target": target,
            "videos": briefs,
            "text": text_body or None,
            "card_note": headline,
            "cards": cards,
            "message_count": len(cards) + (1 if text_body else 0),
        }
        if not yes:
            return dry_run(
                "push_videos", summary, preview,
                site=site, account=sender, next_hint=NEXT_HINT,
            )

        succeeded: list[str] = []
        video_items: list[dict] = []
        msg_keys: list = []
        text_msg_key = None
        text_sent = False
        sent_any = False
        if text_body:
            label = "文字私信"
            try:
                data = ops_im.send_im(client, target_uid, ops_im.MSG_TYPE_TEXT, {"content": text_body})
            except BiliMuseError as exc:
                if succeeded:
                    raise_partial_failure(exc, succeeded, failed=label, action="推送视频私信")
                raise
            text_msg_key = ops_im._extract_msg_key(data)
            text_sent = True
            sent_any = True
            succeeded.append(label)
        for video, card in zip(videos, cards):
            label = _video_label(video)
            if sent_any:
                import time
                time.sleep(PUSH_INTERVAL)
            try:
                data = ops_im.send_im(client, target_uid, ops_im.MSG_TYPE_SHARE_VIDEO, card)
            except BiliMuseError as exc:
                if succeeded:
                    raise_partial_failure(exc, succeeded, failed=label, action="推送视频私信")
                raise
            key = ops_im._extract_msg_key(data)
            msg_keys.append(key)
            succeeded.append(label)
            video_items.append({
                "bvid": video["bvid"],
                "aid": video["aid"],
                "title": video.get("title") or "",
                "msg_key": key,
            })
            sent_any = True
    finally:
        client.close()
    return done(
        "push_videos",
        summary,
        {
            "via": "dm",
            "sender": sender_brief,
            "target": target,
            "total_videos": len(cards),
            "succeeded_videos": len(video_items),
            "text_sent": text_sent,
            "text_msg_key": text_msg_key,
            "msg_keys": msg_keys,
            "videos": video_items,
        },
        site=site,
        account=sender,
    )


def _push_favorite(
    bvids: list[str],
    *,
    to,
    from_account,
    text,
    card_note,
    folder,
    folder_id,
    intro,
    private: bool,
    yes: bool,
) -> dict:
    if _nonempty(from_account):
        raise InputError("--from 只用于 --via dm", hint="收藏夹推送操作的是目标账号自己的收藏夹，用 --to 指定目标账号")
    if _nonempty(text) or _nonempty(card_note):
        raise InputError("--text / --card-note 只用于 --via dm", hint="收藏夹推送可用 --folder / --folder-id / --intro / --private")
    if not _nonempty(folder) and not _nonempty(folder_id):
        raise InputError("--via favorite 需要 --folder <收藏夹名> 或 --folder-id <ID>")
    folder_name = ops_fav.validate_folder_title(folder) if _nonempty(folder) else None
    folder_id_norm = ops_fav.parse_folder_id(folder_id) if _nonempty(folder_id) else None
    intro_norm = ops_fav.validate_folder_intro(intro)
    target_uid, target_acct = _resolve_target(to)
    if target_acct is None:
        raise InputError(
            "--via favorite 需要目标账号已在本机登录（B 站只能操作登录账号自己的收藏夹）",
            hint="先用 login qr / login cookie 登录用户账号并加标签，再用 --to 指定该账号；或改用 --via dm",
        )
    creds = require_creds(str(target_acct["id"]))
    site = cred_site(creds)
    who = _who(creds)
    mid = ops_fav._uid_of(creds)
    client = BiliClient(creds["cookies"], site=site)
    try:
        target = ops_im.lookup_user(client, target_uid)
        if not target.get("name"):
            target["name"] = (creds.get("profile") or {}).get("uname")
        folders = ops_fav.list_folders_raw(client, mid)
        existing = ops_fav.find_folder(folders, folder=folder_name, folder_id=folder_id_norm)
        will_create = existing is None
        if will_create:
            plan_folder = {
                "id": None,
                "title": folder_name,
                "intro": intro_norm,
                "media_count": 0,
                "private": bool(private),
            }
        else:
            plan_folder = ops_fav.folder_public(existing)
        videos = [ops_im.fetch_video(client, bvid) for bvid in bvids]
        briefs = [ops_fav.video_brief(v) for v in videos]
        if will_create:
            summary = (
                f"在账号 {who} 创建收藏夹《{folder_name}》（{'私有' if private else '公开'}）"
                f"并加入 {len(briefs)} 个视频：{ops_fav.videos_text(briefs)}"
            )
        else:
            summary = (
                f"把 {len(briefs)} 个视频加入账号 {who}的收藏夹《{plan_folder['title']}》"
                f"（ID {plan_folder['id']}）：{ops_fav.videos_text(briefs)}"
            )
        preview = {
            "via": "favorite",
            "owner": config.account_brief(creds),
            "target": target,
            "folder": plan_folder,
            "folder_exists": not will_create,
            "will_create_folder": will_create,
            "videos": briefs,
        }
        if not yes:
            return dry_run(
                "push_videos", summary, preview,
                site=site, account=creds, next_hint=NEXT_HINT,
            )

        succeeded: list[str] = []
        folder = existing
        if will_create:
            try:
                folder = ops_fav.create_folder_raw(
                    client, mid, title=folder_name, intro=intro_norm, private=bool(private),
                )
            except BiliMuseError:
                raise
            succeeded.append(f"创建收藏夹《{folder['title']}》（ID {folder['id']}）")
        fid = folder["id"]
        folder_title = folder["title"]
        video_items: list[dict] = []
        for idx, video in enumerate(videos):
            label = _video_label(video)
            if idx > 0:
                import time
                time.sleep(PUSH_INTERVAL)
            try:
                ops_fav.add_resource_raw(client, int(video["aid"]), fid)
            except BiliMuseError as exc:
                if succeeded:
                    raise_partial_failure(exc, succeeded, failed=label, action="推送视频到收藏夹")
                raise
            succeeded.append(label)
            video_items.append({
                "bvid": video["bvid"],
                "aid": video["aid"],
                "title": video.get("title") or "",
                "status": "added",
            })
    finally:
        client.close()
    return done(
        "push_videos",
        summary,
        {
            "via": "favorite",
            "owner": config.account_brief(creds),
            "target": target,
            "folder": ops_fav.folder_public(folder),
            "folder_created": will_create,
            "total_videos": len(videos),
            "succeeded_videos": len(video_items),
            "videos": video_items,
        },
        site=site,
        account=creds,
    )


def _push_watch_later(
    bvids: list[str],
    *,
    to,
    from_account,
    text,
    card_note,
    folder,
    folder_id,
    intro,
    private: bool,
    yes: bool,
) -> dict:
    if _nonempty(from_account):
        raise InputError("--from 只用于 --via dm", hint="稍后观看操作的是目标账号自己的列表，用 --to 指定目标账号")
    if _nonempty(text) or _nonempty(card_note):
        raise InputError("--text / --card-note 只用于 --via dm")
    if _nonempty(folder) or _nonempty(folder_id) or intro is not None or private:
        raise InputError("--folder / --folder-id / --intro / --private 只用于 --via favorite")
    target_uid, target_acct = _resolve_target(to)
    if target_acct is None:
        raise InputError(
            "--via watch-later 需要目标账号已在本机登录（B 站只能操作登录账号自己的稍后观看）",
            hint="先用 login qr / login cookie 登录用户账号并加标签，再用 --to 指定该账号；或改用 --via dm",
        )
    creds = require_creds(str(target_acct["id"]))
    site = cred_site(creds)
    who = _who(creds)
    owner_brief = config.account_brief(creds)
    client = BiliClient(creds["cookies"], site=site)
    try:
        target = ops_im.lookup_user(client, target_uid)
        if not target.get("name"):
            target["name"] = (creds.get("profile") or {}).get("uname")
        videos = [ops_im.fetch_video(client, bvid) for bvid in bvids]
        briefs = [ops_fav.video_brief(v) for v in videos]
        summary = f"把 {len(briefs)} 个视频加入账号 {who}的稍后观看：{ops_fav.videos_text(briefs)}"
        preview = {
            "via": "watch-later",
            "owner": owner_brief,
            "target": target,
            "videos": briefs,
        }
        if not yes:
            return dry_run(
                "push_videos", summary, preview,
                site=site, account=creds, next_hint=NEXT_HINT,
            )

        succeeded: list[str] = []
        video_items: list[dict] = []
        for idx, video in enumerate(videos):
            label = _video_label(video)
            if idx > 0:
                import time
                time.sleep(PUSH_INTERVAL)
            try:
                ops_toview.add_toview_raw(client, int(video["aid"]))
            except BiliMuseError as exc:
                if succeeded:
                    raise_partial_failure(exc, succeeded, failed=label, action="推送视频到稍后观看")
                raise
            succeeded.append(label)
            video_items.append({
                "bvid": video["bvid"],
                "aid": video["aid"],
                "title": video.get("title") or "",
                "status": "added",
            })
    finally:
        client.close()
    return done(
        "push_videos",
        summary,
        {
            "via": "watch-later",
            "owner": owner_brief,
            "target": target,
            "total_videos": len(videos),
            "succeeded_videos": len(video_items),
            "videos": video_items,
        },
        site=site,
        account=creds,
    )


def push_videos(
    videos,
    to,
    via: str = "dm",
    *,
    from_account: str | None = None,
    text: str | None = None,
    card_note: str | None = None,
    folder: str | None = None,
    folder_id=None,
    intro: str | None = None,
    private: bool = False,
    yes: bool = False,
) -> dict:
    """统一推送：videos 可为 BV 号/视频链接的列表或逗号分隔字符串；to 为目标账号引用或 UID。"""
    via_norm = _normalize_via(via)
    bvids = normalize_bvids(videos)
    if len(bvids) > MAX_VIDEOS:
        raise InputError(
            f"单次最多推送 {MAX_VIDEOS} 个视频，当前 {len(bvids)} 个",
            hint="分多次执行，每次不超过 20 个",
        )
    common = dict(
        to=to, from_account=from_account, text=text, card_note=card_note,
        folder=folder, folder_id=folder_id, intro=intro, private=bool(private), yes=bool(yes),
    )
    if via_norm == "dm":
        return _push_dm(bvids, **common)
    if via_norm == "favorite":
        return _push_favorite(bvids, **common)
    return _push_watch_later(bvids, **common)


recommend_videos = push_videos
