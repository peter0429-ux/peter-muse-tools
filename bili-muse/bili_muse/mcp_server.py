"""MCP stdio server：把同样的能力包成 MCP 工具，方便支持 MCP 的 muse 直接挂载。

不依赖 mcp 官方 SDK：按 MCP stdio 传输（每行一条 JSON-RPC 2.0 消息）实现
initialize / tools/list / tools/call / ping。
写操作类工具都有 confirmed 参数（默认 false = 只预演，不发送）。
"""

from __future__ import annotations

import json
import sys

from . import __version__
from .errors import BiliMuseError

_C = {
    "type": "boolean",
    "default": False,
    "description": "默认 false：只预演、不发送。必须先在聊天里把预览给用户看并得到明确同意，再以 true 调用真正执行。",
}

TOOLS = [
    {
        "name": "whoami",
        "description": "查看当前 bili-muse 登录的 B 站账号（只读）。",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "login_qr_start",
        "description": "生成 B 站扫码登录二维码。返回 login_url（给用户自己渲染二维码）、qr_png_path（PNG 图片路径）和 site。默认国内版；site=intl 直接生成国际版（OVERSEAS 站点）二维码。之后调用 login_qr_poll 等用户扫码确认。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "site": {"type": "string", "enum": ["cn", "intl"], "default": "cn", "description": "cn=国内版（默认）；intl=国际版账号（与国内版账号体系不同）"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "login_qr_poll",
        "description": "查询扫码登录状态。state=confirmed 登录成功；pending_scan / scanned_wait_confirm 还没完成；expired 需重新 login_qr_start；state=switch_site 表示账号属于另一个版本（国内版/国际版），工具已自动生成新站点的二维码，把新的 login_url / qr_png_path 发给用户再扫一次，然后再 poll；state=site_loop 表示切过一次仍被 48007 打回（已停止防死循环），不要再重复 login_qr_start，按返回的 hint 改用 Cookie 导入或告知用户该账号暂不支持扫码登录。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "wait_seconds": {"type": "number", "default": 0, "description": "最多阻塞等待多少秒（建议 30–120）"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "send_dm",
        "description": "给指定 UID 发文字私信，相当于 B 站私信。写操作：confirmed=false 只返回发给谁的预览；用户明确同意后才用 confirmed=true 真正发送。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "to": {"type": "string", "description": "收件人 UID（纯数字）"},
                "text": {"type": "string", "description": "私信正文"},
                "confirmed": _C,
            },
            "required": ["to", "text"],
            "additionalProperties": False,
        },
    },
    {
        "name": "share_video",
        "description": "把 B 站视频以分享卡片私信发给指定 UID（给别人转发视频用这个）。写操作：confirmed=false 只预览，用户明确同意后才用 confirmed=true 发送。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "bvid": {"type": "string", "description": "BV 号或视频链接"},
                "to": {"type": "string", "description": "收件人 UID（纯数字）"},
                "text": {"type": "string", "description": "可选：分享卡片上的附言（headline）"},
                "confirmed": _C,
            },
            "required": ["bvid", "to"],
            "additionalProperties": False,
        },
    },
    {
        "name": "reply_comment",
        "description": "在 B 站视频下发表评论，或回复某条评论/楼中楼。写操作：confirmed=false 只预览，用户明确同意后才用 confirmed=true 发送。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "bvid": {"type": "string", "description": "目标视频 BV 号或链接"},
                "text": {"type": "string", "description": "评论内容"},
                "parent": {"type": "string", "description": "回复某条评论的 rpid；不填则直接在视频下发评论"},
                "root": {"type": "string", "description": "楼中楼回复时的根评论 rpid；回复主楼时不用填"},
                "confirmed": _C,
            },
            "required": ["bvid", "text"],
            "additionalProperties": False,
        },
    },
    {
        "name": "upload_video",
        "description": "把云电脑上的视频文件投稿到 B 站（上传文件+封面并提交审核，耗时可能数分钟）。写操作：confirmed=false 只校验并预览；用户明确同意后才用 confirmed=true 真正上传提交。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "file": {"type": "string", "description": "云电脑上视频文件的绝对路径"},
                "title": {"type": "string", "description": "视频标题（≤80 字）"},
                "cover": {"type": "string", "description": "封面图片路径"},
                "tid": {"type": "string", "description": "投稿分区 ID，如生活区 160"},
                "tags": {"type": "string", "description": "标签，英文逗号分隔，1–10 个"},
                "desc": {"type": "string", "description": "视频简介（可选）"},
                "page_title": {"type": "string", "description": "分 P 标题（可选，默认同视频标题）"},
                "reprint_source": {"type": "string", "description": "转载来源（可选，不填为原创）"},
                "no_reprint": {"type": "boolean", "default": False, "description": "是否禁止未经授权转载"},
                "confirmed": _C,
            },
            "required": ["file", "title", "cover", "tid", "tags"],
            "additionalProperties": False,
        },
    },
]


def call_tool(name: str, args: dict | None) -> dict:
    from . import auth, ops_comment, ops_im, ops_video

    a = args or {}
    if name == "whoami":
        return auth.whoami()
    if name == "login_qr_start":
        return auth.qr_generate(a.get("site") or "cn")
    if name == "login_qr_poll":
        return auth.qr_poll(wait_seconds=float(a.get("wait_seconds") or 0))
    if name == "send_dm":
        return ops_im.send_dm(a.get("to"), a.get("text"), yes=bool(a.get("confirmed")))
    if name == "share_video":
        return ops_im.share_video(a.get("bvid"), a.get("to"), a.get("text"), yes=bool(a.get("confirmed")))
    if name == "reply_comment":
        return ops_comment.reply_comment(
            a.get("bvid"), a.get("text"), parent=a.get("parent"), root=a.get("root"),
            yes=bool(a.get("confirmed")),
        )
    if name == "upload_video":
        return ops_video.upload_video(
            a.get("file"), a.get("title"), a.get("cover"), a.get("tid"), a.get("tags"),
            desc=a.get("desc") or "", page_title=a.get("page_title"),
            reprint_source=a.get("reprint_source"), no_reprint=bool(a.get("no_reprint")),
            yes=bool(a.get("confirmed")),
        )
    raise KeyError(name)


def _write(obj: dict) -> None:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def _error_result(exc: Exception) -> dict:
    if isinstance(exc, BiliMuseError):
        payload = exc.to_dict()
    elif isinstance(exc, KeyError):
        payload = {"ok": False, "error": {"type": "input", "message": f"未知工具：{exc.args[0] if exc.args else ''}"}}
    else:
        payload = {"ok": False, "error": {"type": "unexpected", "message": f"{type(exc).__name__}: {exc}"}}
    return {"content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, indent=2)}], "isError": True}


def handle_message(msg: dict) -> dict | None:
    """处理单条 JSON-RPC 消息，返回要写回的响应（通知返回 None）。"""
    method = msg.get("method")
    msg_id = msg.get("id")
    has_id = "id" in msg and msg_id is not None

    if method == "initialize":
        params = msg.get("params") or {}
        result = {
            "protocolVersion": params.get("protocolVersion") or "2024-11-05",
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": "bili-muse", "version": __version__},
            "instructions": (
                "B 站账号操作工具。写操作（send_dm / share_video / reply_comment / upload_video）"
                "默认 confirmed=false 只预演：先把返回的 preview.summary 在聊天里告诉用户，"
                "用户明确同意后再用 confirmed=true 调用真正执行。登录用 login_qr_start + login_qr_poll；"
                "若用户是国际版账号，poll 会返回 state=switch_site 并自动给出国际版新二维码，把新码给用户再扫一次；"
                "若返回 state=site_loop（自动切站仍被 48007 打回，已停止防循环），不要再重试扫码，按 hint 改用 Cookie 导入或告知用户暂不支持扫码登录；"
                "所有结果里的 site 字段表示当前账号站点（cn=国内版 / intl=国际版）。"
            ),
        }
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": TOOLS}
    elif method == "tools/call":
        params = msg.get("params") or {}
        name = params.get("name") or ""
        try:
            data = call_tool(name, params.get("arguments") or {})
            result = {
                "content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False, indent=2)}],
                "isError": False,
            }
        except Exception as exc:  # noqa: BLE001 - 工具错误按 MCP 约定放进结果里
            result = _error_result(exc)
    elif method and str(method).startswith("notifications/"):
        return None
    else:
        if not has_id:
            return None
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }

    if not has_id:
        return None
    return {"jsonrpc": "2.0", "id": msg_id, "result": result}


def run_stdio() -> int:
    for stream in (sys.stdin, sys.stdout):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError, OSError):
            pass
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        if not isinstance(msg, dict):
            continue
        resp = handle_message(msg)
        if resp is not None:
            try:
                _write(resp)
            except (BrokenPipeError, OSError):
                # 对端关闭了管道（muse 退出或取消），安静结束
                return 0
    return 0
