"""私信与视频分享：send-dm、share-video。

B 站没有独立的“一键转发给好友”接口：给别人转发视频，实际是发一条 msg_type=7 的
视频分享卡片私信；内容结构按社区抓包整理（source=5 表示视频）。
"""

from __future__ import annotations

import json
import time
import uuid

from .bridge import extract_bvid
from .common import cred_site, done, dry_run, require_creds
from .errors import ApiError, BiliMuseError, InputError, raise_for_bili_code
from .http import BiliClient

CARD_URL = "https://api.bilibili.com/x/web-interface/card"
VIEW_URL = "https://api.bilibili.com/x/web-interface/view"
SEND_MSG_URL = "https://api.vc.bilibili.com/web_im/v1/web_im/send_msg"

MSG_TYPE_TEXT = 1
MSG_TYPE_SHARE_VIDEO = 7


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


def send_im(client: BiliClient, receiver_id: int, msg_type: int, content_obj: dict) -> dict:
    """调用 web_im/send_msg 发一条私信（文字或卡片）。"""
    me = str(client.cookies.get("DedeUserID") or "").strip()
    if not me.isdigit():
        raise InputError("本地登录凭据缺少 DedeUserID，请重新登录")
    content_json = json.dumps(content_obj, ensure_ascii=False, separators=(",", ":"))
    form = {
        "msg[sender_uid]": me,
        "msg[receiver_id]": str(receiver_id),
        "msg[receiver_type]": "1",
        "msg[msg_type]": str(msg_type),
        "msg[msg_status]": "0",
        "msg[content]": content_json,
        "msg[dev_id]": str(uuid.uuid4()).upper(),
        "msg[timestamp]": str(int(time.time())),
        "msg[new_face_version]": "0",
        "csrf": client.cookies.get("bili_jct") or "",
    }
    payload = client.request(
        "POST",
        SEND_MSG_URL,
        params={"w_sender_uid": me, "w_receiver_id": str(receiver_id)},
        data=form,
        wbi=True,
        headers={
            "Referer": "https://message.bilibili.com/",
            "Origin": "https://message.bilibili.com",
        },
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


def _extract_msg_key(data: dict):
    for key in ("msg_key", "msg_key_str", "msgKey"):
        if data.get(key):
            return data[key]
    return None


# ---------- send-dm ----------

def send_dm(to: str, text: str, *, yes: bool = False) -> dict:
    creds = require_creds()
    site = cred_site(creds)
    uid = parse_uid(to)
    if not isinstance(text, str) or not text.strip():
        raise InputError("私信内容不能为空（--text）")

    client = BiliClient(creds["cookies"])
    try:
        target = lookup_user(client, uid)
        who = describe_target(target)
        summary = f"给 {who} 发送私信：「{text}」"
        preview = {
            "target": target,
            "message": {"msg_type": MSG_TYPE_TEXT, "text": text},
        }
        if not yes:
            return dry_run("send_dm", summary, preview, site=site)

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
        )
    finally:
        client.close()


# ---------- share-video ----------

def share_video(bvid: str, to: str, text: str | None = None, *, yes: bool = False) -> dict:
    creds = require_creds()
    site = cred_site(creds)
    bvid_norm = extract_bvid(bvid)
    uid = parse_uid(to)
    headline = (text or "").strip()

    client = BiliClient(creds["cookies"])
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
            return dry_run("share_video", summary, preview, site=site)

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
        )
    finally:
        client.close()
