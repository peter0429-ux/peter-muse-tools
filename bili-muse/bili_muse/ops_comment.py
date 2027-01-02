"""评论区操作：在视频下发评论 / 回复某条评论（含楼中楼）。"""

from __future__ import annotations

from .bridge import extract_bvid, make_credential, run_lib
from .common import cred_site, done, dry_run, require_creds
from .errors import InputError
from .http import BiliClient
from .ops_im import fetch_video


def _parse_rpid(value, name: str) -> int:
    text = str(value).strip()
    if not text.isdigit() or int(text) <= 0:
        raise InputError(f"{name} 必须为正整数（评论的 rpid），收到：{value!r}")
    return int(text)


def reply_comment(
    bvid: str,
    text: str,
    *,
    parent: str | None = None,
    root: str | None = None,
    yes: bool = False,
    account: str | None = None,
) -> dict:
    """
    评论规则：
      - parent=None, root=None            → 在视频下直接发表评论
      - parent=R,   root=None（或 =parent）→ 回复评论 R（此时 root=parent=R）
      - parent=P,   root=R（R != P）      → 回复楼中楼：根评论 R 下的评论 P
    """
    creds = require_creds(account)
    site = cred_site(creds)
    bvid_norm = extract_bvid(bvid)
    if not isinstance(text, str) or not text.strip():
        raise InputError("评论内容不能为空（--text）")
    if root is not None and parent is None:
        raise InputError("指定 --root 时必须同时指定 --parent", hint="回复评论直接用 --parent；楼中楼才需要 --root + --parent")
    parent_id = _parse_rpid(parent, "--parent") if parent is not None else None
    root_id = _parse_rpid(root, "--root") if root is not None else None
    if parent_id is not None and root_id is None:
        root_id = parent_id

    client = BiliClient(creds["cookies"], site=site)
    try:
        video = fetch_video(client, bvid_norm)
    finally:
        client.close()

    title = video["title"]
    if parent_id is None:
        where = f"在视频《{title}》（{video['bvid']}）下发表评论"
    elif root_id == parent_id:
        where = f"在视频《{title}》（{video['bvid']}）下回复评论 {parent_id}"
    else:
        where = f"在视频《{title}》（{video['bvid']}）下回复评论 {parent_id}（所属根评论 {root_id}）"
    summary = f"{where}：「{text}」"
    preview = {
        "video": {"bvid": video["bvid"], "aid": video["aid"], "title": title, "author": video["author"]},
        "comment": {"text": text, "root": root_id, "parent": parent_id},
    }
    if not yes:
        return dry_run("reply_comment", summary, preview, site=site, account=creds)

    res = run_lib(_send_comment_async(creds, video["aid"], text, root_id, parent_id))
    result = {"video_bvid": video["bvid"], "aid": video["aid"]}
    if isinstance(res, dict):
        for key in ("rpid", "rpid_str", "root", "parent", "dialog"):
            if key in res and not isinstance(res[key], (dict, list)):
                result[key] = res[key]
    return done("reply_comment", summary, result, site=site, account=creds)


async def _send_comment_async(creds: dict, aid: int, text: str, root: int | None, parent: int | None):
    from bilibili_api import comment

    credential = make_credential(creds)
    return await comment.send_comment(
        text=text,
        oid=aid,
        type_=comment.CommentResourceType.VIDEO,
        root=root,
        parent=parent,
        credential=credential,
    )
