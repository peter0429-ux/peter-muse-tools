"""私信与视频分享：send-dm、share-video、im sessions / messages / send-image / revoke。

B 站没有独立的“一键转发给好友”接口：给别人转发视频，实际是发一条 msg_type=7 的
视频分享卡片私信；内容结构按社区抓包整理（source=5 表示视频）。
"""

from __future__ import annotations

import io
import json
import time
import uuid
from pathlib import Path

from PIL import Image

from .bridge import extract_bvid
from .common import account_brief, cred_site, done, dry_run, require_creds
from .errors import ApiError, BiliMuseError, InputError, raise_for_bili_code
from .http import BiliClient

CARD_URL = "https://api.bilibili.com/x/web-interface/card"
VIEW_URL = "https://api.bilibili.com/x/web-interface/view"
SEND_MSG_URL = "https://api.vc.bilibili.com/web_im/v1/web_im/send_msg"
GET_SESSIONS_URL = "https://api.vc.bilibili.com/session_svr/v1/session_svr/get_sessions"
FETCH_MSGS_URL = "https://api.vc.bilibili.com/svr_sync/v1/svr_sync/fetch_session_msgs"
UPLOAD_BFS_URL = "https://api.bilibili.com/x/dynamic/feed/draw/upload_bfs"

IM_HEADERS = {
    "Referer": "https://message.bilibili.com/",
    "Origin": "https://message.bilibili.com",
}

MSG_TYPE_TEXT = 1
MSG_TYPE_PICTURE = 2
MSG_TYPE_WITHDRAW = 5
MSG_TYPE_GROUPS_PICTURE = 6
MSG_TYPE_SHARE_VIDEO = 7
MSG_TYPE_NOTICE = 10
MSG_TYPE_PUSHED_VIDEO = 11

MAX_IMAGE_BYTES = 20 * 1024 * 1024
_ALLOWED_IMAGE_FORMATS = {
    "JPEG": ("jpeg", "image/jpeg"),
    "PNG": ("png", "image/png"),
    "WEBP": ("webp", "image/webp"),
    "GIF": ("gif", "image/gif"),
}


def parse_uid(value) -> int:
    text = str(value).strip()
    if not text.isdigit():
        raise InputError(f"UID 必须是纯数字，收到：{value!r}")
    uid = int(text)
    if uid <= 0:
        raise InputError("UID 必须为正整数")
    return uid


def lookup_user(client: BiliClient, uid: int) -> dict:
    """查收件人昵称/头像，用于预演时让用户确认发给谁；查不到不影响主流程。"""
    card: dict = {}
    for use_cookies in (True, False):
        try:
            data = client.data("GET", CARD_URL, params={"mid": uid}, use_cookies=use_cookies)
            got = (data or {}).get("card") or {}
            if got.get("name"):
                card = got
                break
            card = card or got
        except BiliMuseError:
            continue
    return {"uid": uid, "name": card.get("name") or None, "face": card.get("face") or None}


def describe_target(target: dict) -> str:
    name = target.get("name")
    return f"{name}（UID {target['uid']}）" if name else f"UID {target['uid']}"


def fetch_video(client: BiliClient, bvid: str) -> dict:
    data = client.data("GET", VIEW_URL, params={"bvid": bvid})
    if not isinstance(data, dict):
        raise ApiError("视频信息接口返回结构异常")
    owner = data.get("owner") or {}
    return {
        "bvid": data.get("bvid") or bvid,
        "aid": data.get("aid"),
        "title": data.get("title") or "",
        "author": owner.get("name") or "",
        "author_mid": owner.get("mid"),
        "cover": data.get("pic") or "",
        "desc": data.get("desc") or "",
        "duration": data.get("duration"),
    }


def _post_im_msg(
    client: BiliClient,
    receiver_id: int,
    msg_type: int,
    content_str: str,
    *,
    receiver_type: int = 1,
    extra_msg: dict | None = None,
) -> dict:
    """调用 web_im/send_msg 发送底层私信载荷（content_str 为原始字符串）。"""
    me = str(client.cookies.get("DedeUserID") or "").strip()
    if not me.isdigit():
        raise InputError("本地登录凭据缺少 DedeUserID，请重新登录")
    form = {
        "msg[sender_uid]": me,
        "msg[receiver_id]": str(receiver_id),
        "msg[receiver_type]": str(receiver_type),
        "msg[msg_type]": str(msg_type),
        "msg[msg_status]": "0",
        "msg[content]": content_str,
        "msg[dev_id]": str(uuid.uuid4()).upper(),
        "msg[timestamp]": str(int(time.time())),
        "msg[new_face_version]": "0",
        "csrf": client.cookies.get("bili_jct") or "",
    }
    if extra_msg:
        for k, v in extra_msg.items():
            if v is not None and str(v) != "":
                form[f"msg[{k}]"] = str(v)
    payload = client.request(
        "POST",
        SEND_MSG_URL,
        params={"w_sender_uid": me, "w_receiver_id": str(receiver_id)},
        data=form,
        wbi=True,
        headers=IM_HEADERS,
    )
    code = payload.get("code")
    if code != 0:
        raise_for_bili_code(code, payload.get("message") or payload.get("msg"), raw=payload)
    data = payload.get("data")
    if isinstance(data, dict):
        inner = data.get("code")
        if isinstance(inner, int) and inner != 0:
            raise_for_bili_code(inner, data.get("msg") or data.get("message"), raw=payload)
        return data
    return {} if data is None else {"raw": data}


def send_im(client: BiliClient, receiver_id: int, msg_type: int, content_obj: dict) -> dict:
    """调用 web_im/send_msg 发一条私信（文字、图片或视频卡片）。"""
    content_json = json.dumps(content_obj, ensure_ascii=False, separators=(",", ":"))
    return _post_im_msg(client, receiver_id, msg_type, content_json, receiver_type=1)


def _extract_msg_key(data: dict):
    for key in ("msg_key", "msg_key_str", "msgKey"):
        if data.get(key):
            return data[key]
    return None


# ---------- send-dm ----------

def send_dm(to: str, text: str, *, yes: bool = False, account: str | None = None) -> dict:
    creds = require_creds(account)
    site = cred_site(creds)
    uid = parse_uid(to)
    if not isinstance(text, str) or not text.strip():
        raise InputError("私信内容不能为空（--text）")

    client = BiliClient(creds["cookies"], site=site)
    try:
        target = lookup_user(client, uid)
        who = describe_target(target)
        summary = f"给 {who} 发送私信：「{text}」"
        preview = {
            "target": target,
            "message": {"msg_type": MSG_TYPE_TEXT, "text": text},
        }
        if not yes:
            return dry_run("send_dm", summary, preview, site=site, account=creds)

        data = send_im(client, uid, MSG_TYPE_TEXT, {"content": text})
        return done(
            "send_dm",
            summary,
            {
                "msg_key": _extract_msg_key(data),
                "receiver_uid": uid,
                "receiver_name": target.get("name"),
            },
            site=site,
            account=creds,
        )
    finally:
        client.close()


# ---------- share-video ----------

def share_video(
    bvid: str,
    to: str,
    text: str | None = None,
    *,
    yes: bool = False,
    account: str | None = None,
) -> dict:
    creds = require_creds(account)
    site = cred_site(creds)
    bvid_norm = extract_bvid(bvid)
    uid = parse_uid(to)
    headline = (text or "").strip()

    client = BiliClient(creds["cookies"], site=site)
    try:
        video = fetch_video(client, bvid_norm)
        target = lookup_user(client, uid)
        who = describe_target(target)

        card = {
            "id": video["aid"],
            "source": 5,
            "bvid": video["bvid"],
            "title": video["title"],
            "author": video["author"],
            "thumb": video["cover"],
            "url": f"https://www.bilibili.com/video/{video['bvid']}",
            "headline": headline,
        }
        summary = (
            f"把视频《{video['title']}》（UP：{video['author']}，{video['bvid']}）"
            f"以分享卡片私信发给 {who}"
        )
        if headline:
            summary += f"，附言：「{headline}」"
        preview = {
            "target": target,
            "video": {
                "bvid": video["bvid"],
                "aid": video["aid"],
                "title": video["title"],
                "author": video["author"],
                "cover": video["cover"],
            },
            "message": {"msg_type": MSG_TYPE_SHARE_VIDEO, "card": card},
        }
        if not yes:
            return dry_run("share_video", summary, preview, site=site, account=creds)

        data = send_im(client, uid, MSG_TYPE_SHARE_VIDEO, card)
        return done(
            "share_video",
            summary,
            {
                "msg_key": _extract_msg_key(data),
                "receiver_uid": uid,
                "receiver_name": target.get("name"),
                "bvid": video["bvid"],
                "video_title": video["title"],
            },
            site=site,
            account=creds,
        )
    finally:
        client.close()


# ---------- 私信内容解码 ----------

def _ensure_https(url: str | None) -> str:
    text = str(url or "").strip()
    if text.startswith("//"):
        return "https:" + text
    return text


def _decode_im_content(msg_type: int, raw_content, msg_status: int = 0) -> dict:
    """防御性解码私信 content 字段（JSON 字符串或原始撤回 msg_key）。"""
    if msg_status == 1 or msg_type == MSG_TYPE_WITHDRAW:
        out: dict = {"type": "recalled", "summary": "[已撤回]"}
        if msg_type == MSG_TYPE_WITHDRAW and raw_content not in (None, ""):
            out["recalled_msg_key"] = str(raw_content)
        return out

    obj = None
    if isinstance(raw_content, dict):
        obj = raw_content
    elif isinstance(raw_content, str):
        try:
            parsed = json.loads(raw_content)
            if isinstance(parsed, dict):
                obj = parsed
        except ValueError:
            obj = None

    if msg_type == MSG_TYPE_TEXT:
        if obj is not None:
            text = str(obj.get("content") or "")
        else:
            text = str(raw_content or "")
        return {"type": "text", "text": text, "summary": text}

    if msg_type in (MSG_TYPE_PICTURE, MSG_TYPE_GROUPS_PICTURE) and obj is not None:
        return {
            "type": "picture",
            "summary": "[图片]",
            "image": {
                "url": _ensure_https(obj.get("url")),
                "width": obj.get("width"),
                "height": obj.get("height"),
                "image_type": obj.get("imageType") or obj.get("image_type"),
                "size_kb": obj.get("size"),
            },
        }

    if msg_type in (MSG_TYPE_SHARE_VIDEO, MSG_TYPE_PUSHED_VIDEO) and obj is not None:
        title = str(obj.get("title") or "")
        bvid = str(obj.get("bvid") or "")
        if title:
            summary = f"[视频] {title}"
        elif bvid:
            summary = f"[视频] {bvid}"
        else:
            summary = "[视频卡片]"
        return {
            "type": "video_card",
            "summary": summary,
            "card": {
                "aid": obj.get("id") or obj.get("aid"),
                "bvid": bvid or None,
                "title": title,
                "author": str(obj.get("author") or ""),
                "cover": _ensure_https(obj.get("thumb") or obj.get("cover")),
                "url": str(obj.get("url") or ""),
                "headline": str(obj.get("headline") or ""),
            },
        }

    if msg_type == MSG_TYPE_NOTICE and obj is not None:
        title = str(obj.get("title") or "")
        text = str(obj.get("text") or "")
        if title and text:
            summary = f"{title}：{text}"
        else:
            summary = title or text or "[通知]"
        return {
            "type": "notice",
            "text": text,
            "summary": summary,
            "notice": {"title": title, "text": text},
        }

    if isinstance(raw_content, str):
        raw_str = raw_content
    else:
        try:
            raw_str = json.dumps(raw_content, ensure_ascii=False)
        except TypeError:
            raw_str = str(raw_content)
    return {
        "type": "unknown",
        "summary": f"[消息类型 {msg_type}]",
        "raw": raw_str[:300],
    }


def _int_or_zero(val) -> int:
    try:
        return int(val)
    except (TypeError, ValueError):
        return 0


# ---------- im sessions ----------

def list_sessions(limit: int = 20, *, account: str | None = None) -> dict:
    """列出当前/指定账号最近的私信会话（只读）。"""
    if isinstance(limit, bool):
        raise InputError("limit 必须是整数（1–50）")
    try:
        limit_int = int(limit)
    except (TypeError, ValueError) as exc:
        raise InputError(f"limit 必须是整数，收到：{limit!r}") from exc
    if limit_int < 1 or limit_int > 50:
        raise InputError(f"limit 范围应为 1–50，收到：{limit_int}")

    creds = require_creds(account)
    site = cred_site(creds)
    client = BiliClient(creds["cookies"], site=site)
    try:
        data = client.data(
            "GET",
            GET_SESSIONS_URL,
            params={
                "session_type": 1,
                "group_fold": 1,
                "unfollow_fold": 0,
                "sort_rule": 1,
                "build": 0,
                "mobi_app": "web",
                "size": limit_int,
            },
            headers=IM_HEADERS,
        )
        raw_list = (data or {}).get("session_list") if isinstance(data, dict) else []
        if not isinstance(raw_list, list):
            raw_list = []

        items: list[dict] = []
        for s in raw_list:
            if not isinstance(s, dict):
                continue
            talker_id = _int_or_zero(s.get("talker_id"))
            acct_info = s.get("account_info") if isinstance(s.get("account_info"), dict) else {}
            last_msg = s.get("last_msg") if isinstance(s.get("last_msg"), dict) else None
            last_decoded = None
            if last_msg is not None:
                mtype = _int_or_zero(last_msg.get("msg_type"))
                mstatus = _int_or_zero(last_msg.get("msg_status"))
                dec = _decode_im_content(mtype, last_msg.get("content"), mstatus)
                last_decoded = {
                    "msg_key": str(last_msg.get("msg_key")) if last_msg.get("msg_key") is not None else None,
                    "msg_seqno": _int_or_zero(last_msg.get("msg_seqno")),
                    "msg_type": mtype,
                    "type": dec["type"],
                    "sender_uid": _int_or_zero(last_msg.get("sender_uid")),
                    "summary": dec.get("summary") or "",
                    "timestamp": _int_or_zero(last_msg.get("timestamp")),
                }
            items.append({
                "talker_id": talker_id,
                "session_type": _int_or_zero(s.get("session_type")) or 1,
                "name": acct_info.get("name") or None,
                "face": _ensure_https(acct_info.get("pic_url") or acct_info.get("face")) or None,
                "unread_count": _int_or_zero(s.get("unread_count")),
                "session_ts": _int_or_zero(s.get("session_ts")),
                "max_seqno": _int_or_zero(s.get("max_seqno")),
                "last_message": last_decoded,
            })

        items.sort(key=lambda x: x["session_ts"], reverse=True)
        items = items[:limit_int]
        out: dict = {
            "ok": True,
            "action": "im_sessions",
            "site": site,
            "count": len(items),
            "has_more": bool((data or {}).get("has_more")) if isinstance(data, dict) else False,
            "sessions": items,
        }
        brief = account_brief(creds)
        if brief:
            out["account"] = brief
        return out
    finally:
        client.close()


# ---------- im messages ----------

def fetch_messages(
    uid: str,
    *,
    limit: int = 20,
    begin_seqno: int = 0,
    account: str | None = None,
) -> dict:
    """读取与指定 UID 的私信消息（按时间/序号正序返回，只读）。"""
    talker_id = parse_uid(uid)
    if isinstance(limit, bool):
        raise InputError("limit 必须是整数（1–100）")
    try:
        limit_int = int(limit)
    except (TypeError, ValueError) as exc:
        raise InputError(f"limit 必须是整数，收到：{limit!r}") from exc
    if limit_int < 1 or limit_int > 100:
        raise InputError(f"limit 范围应为 1–100，收到：{limit_int}")

    if isinstance(begin_seqno, bool):
        raise InputError("begin_seqno 必须是非负整数")
    try:
        seq_int = int(begin_seqno)
    except (TypeError, ValueError) as exc:
        raise InputError(f"begin_seqno 必须是非负整数，收到：{begin_seqno!r}") from exc
    if seq_int < 0:
        raise InputError(f"begin_seqno 不能为负数，收到：{seq_int}")

    creds = require_creds(account)
    site = cred_site(creds)
    me_uid = _int_or_zero(creds.get("cookies", {}).get("DedeUserID"))
    client = BiliClient(creds["cookies"], site=site)
    try:
        data = client.data(
            "GET",
            FETCH_MSGS_URL,
            params={
                "talker_id": talker_id,
                "session_type": 1,
                "begin_seqno": seq_int,
                "size": limit_int,
                "sender_device_id": 1,
                "build": 0,
                "mobi_app": "web",
            },
            wbi=True,
            headers=IM_HEADERS,
        )
        raw_msgs = (data or {}).get("messages") if isinstance(data, dict) else []
        if not isinstance(raw_msgs, list):
            raw_msgs = []

        messages: list[dict] = []
        for m in raw_msgs:
            if not isinstance(m, dict):
                continue
            sender = _int_or_zero(m.get("sender_uid"))
            receiver = _int_or_zero(m.get("receiver_id"))
            mtype = _int_or_zero(m.get("msg_type"))
            mstatus = _int_or_zero(m.get("msg_status"))
            if sender == 0:
                direction = "system"
            elif me_uid and sender == me_uid:
                direction = "sent"
            else:
                direction = "received"
            dec = _decode_im_content(mtype, m.get("content"), mstatus)
            item: dict = {
                "msg_key": str(m.get("msg_key")) if m.get("msg_key") is not None else None,
                "msg_seqno": _int_or_zero(m.get("msg_seqno")),
                "timestamp": _int_or_zero(m.get("timestamp")),
                "sender_uid": sender,
                "receiver_uid": receiver,
                "direction": direction,
                "msg_type": mtype,
                "msg_status": mstatus,
                "type": dec["type"],
                "summary": dec.get("summary") or "",
            }
            for extra_key in ("text", "image", "card", "notice", "recalled_msg_key", "raw"):
                if extra_key in dec and dec[extra_key] is not None:
                    item[extra_key] = dec[extra_key]
            messages.append(item)

        messages.sort(key=lambda x: (x["msg_seqno"], x["timestamp"]))
        out: dict = {
            "ok": True,
            "action": "im_messages",
            "site": site,
            "talker_id": talker_id,
            "count": len(messages),
            "has_more": bool((data or {}).get("has_more")) if isinstance(data, dict) else False,
            "min_seqno": (data or {}).get("min_seqno") if isinstance(data, dict) else None,
            "max_seqno": (data or {}).get("max_seqno") if isinstance(data, dict) else None,
            "messages": messages,
        }
        brief = account_brief(creds)
        if brief:
            out["account"] = brief
        return out
    finally:
        client.close()


# ---------- im send-image ----------

def _inspect_local_image(image_path: str) -> tuple[Path, bytes, str, str, int, int]:
    if not isinstance(image_path, str) or not image_path.strip():
        raise InputError("缺少图片路径（--image）")
    p = Path(image_path).expanduser()
    if not p.is_file():
        raise InputError(f"图片文件不存在：{p}", hint="请提供有效的本地图片文件路径")
    raw = p.read_bytes()
    if not raw:
        raise InputError(f"图片文件为空：{p}")
    if len(raw) > MAX_IMAGE_BYTES:
        raise InputError(
            f"图片文件过大（{len(raw)} 字节，上限 {MAX_IMAGE_BYTES} 字节 / 20MB）",
            hint="请压缩图片后再发送",
        )
    try:
        with Image.open(io.BytesIO(raw)) as im:
            fmt = (im.format or "").upper()
            width, height = im.size
    except Exception as exc:
        raise InputError(
            f"无法解析图片文件：{p}",
            hint="支持 JPEG / PNG / WEBP / GIF 格式的本地图片",
        ) from exc
    if fmt not in _ALLOWED_IMAGE_FORMATS:
        raise InputError(
            f"不支持的图片格式：{fmt or '未知'}",
            hint="私信图片仅支持 JPEG / PNG / WEBP / GIF",
        )
    ext, mime = _ALLOWED_IMAGE_FORMATS[fmt]
    return p, raw, ext, mime, width, height


def send_image(
    to: str,
    image_path: str,
    *,
    yes: bool = False,
    account: str | None = None,
) -> dict:
    """上传本地图片并以 msg_type=2 发私信（写操作，默认只预演不上传）。"""
    creds = require_creds(account)
    site = cred_site(creds)
    uid = parse_uid(to)
    path, raw_bytes, img_ext, mime, width, height = _inspect_local_image(image_path)
    size_bytes = len(raw_bytes)
    size_kb = max(1, int(round(size_bytes / 1024)))

    client = BiliClient(creds["cookies"], site=site)
    try:
        target = lookup_user(client, uid)
        who = describe_target(target)
        summary = f"给 {who} 发送图片：{path.name}（{width}×{height}，{size_kb} KB）"
        preview = {
            "target": target,
            "image": {
                "path": str(path),
                "filename": path.name,
                "format": img_ext,
                "width": width,
                "height": height,
                "size_bytes": size_bytes,
                "size_kb": size_kb,
            },
            "message": {"msg_type": MSG_TYPE_PICTURE},
        }
        if not yes:
            return dry_run("im_send_image", summary, preview, site=site, account=creds)

        csrf = client.cookies.get("bili_jct") or ""
        upload_payload = client.request(
            "POST",
            UPLOAD_BFS_URL,
            data={"biz": "im", "csrf": csrf, "csrf_token": csrf},
            files={"file_up": (path.name, raw_bytes, mime)},
            headers=IM_HEADERS,
            use_cookies=True,
        )
        code = upload_payload.get("code")
        if code != 0:
            raise_for_bili_code(
                code,
                upload_payload.get("message") or upload_payload.get("msg"),
                raw=upload_payload,
            )
        udata = upload_payload.get("data")
        if not isinstance(udata, dict) or not udata.get("image_url"):
            raise ApiError("图片上传接口未返回 image_url", detail=upload_payload)

        image_url = _ensure_https(udata.get("image_url"))
        out_w = _int_or_zero(udata.get("image_width")) or width
        out_h = _int_or_zero(udata.get("image_height")) or height
        content = {
            "url": image_url,
            "height": out_h,
            "width": out_w,
            "imageType": img_ext,
            "original": 1,
            "size": size_kb,
        }
        data = send_im(client, uid, MSG_TYPE_PICTURE, content)
        return done(
            "im_send_image",
            summary,
            {
                "msg_key": _extract_msg_key(data),
                "receiver_uid": uid,
                "receiver_name": target.get("name"),
                "image": {
                    "url": image_url,
                    "width": out_w,
                    "height": out_h,
                    "image_type": img_ext,
                    "size_kb": size_kb,
                },
            },
            site=site,
            account=creds,
        )
    finally:
        client.close()


# ---------- im revoke ----------

def revoke(
    to: str,
    msg_key: str,
    *,
    yes: bool = False,
    account: str | None = None,
    canal_token: str | None = None,
) -> dict:
    """撤回发给指定 UID 的私信（msg_type=5，B 站限制 2 分钟内）。"""
    creds = require_creds(account)
    site = cred_site(creds)
    uid = parse_uid(to)
    key_str = str(msg_key if msg_key is not None else "").strip()
    if not key_str:
        raise InputError("缺少要撤回的消息标识（--msg-key）")
    ct = str(canal_token).strip() if canal_token is not None else ""

    client = BiliClient(creds["cookies"], site=site)
    try:
        target = lookup_user(client, uid)
        who = describe_target(target)
        summary = f"撤回发给 {who} 的私信（msg_key {key_str}）"
        preview = {
            "target": target,
            "msg_key": key_str,
            "message": {"msg_type": MSG_TYPE_WITHDRAW},
            "note": "B 站限制只能撤回自己 2 分钟内发出的私信",
        }
        if not yes:
            return dry_run("im_revoke", summary, preview, site=site, account=creds)

        extra = {"canal_token": ct} if ct else None
        data = _post_im_msg(
            client,
            uid,
            MSG_TYPE_WITHDRAW,
            key_str,
            receiver_type=1,
            extra_msg=extra,
        )
        return done(
            "im_revoke",
            summary,
            {
                "revoked_msg_key": key_str,
                "msg_key": _extract_msg_key(data) or key_str,
                "receiver_uid": uid,
                "receiver_name": target.get("name"),
            },
            site=site,
            account=creds,
        )
    finally:
        client.close()
