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
_A = {
    "type": "string",
    "description": "账号 id、昵称或唯一标签；不填则用环境变量 BILI_MUSE_ACCOUNT 或当前 active 账号。",
}
_BVIDS = {
    "type": "array",
    "items": {"type": "string"},
    "description": "BV 号或视频链接列表（单次最多 20 个）；也可以改用 bvid 传单个字符串或逗号分隔。",
}
_BVID = {
    "type": "string",
    "description": "单个 BV 号/视频链接，或逗号分隔的多个；与 bvids 二选一。",
}
_FOLDER_ID = {"type": "string", "description": "收藏夹 ID（同名收藏夹时用）；也接受数字。"}
_CAPTCHA_KEYS = (
    "captcha_type",
    "captcha_token",
    "captcha_validate",
    "captcha_seccode",
    "captcha_challenge",
    "captcha_lot_number",
    "captcha_output",
    "captcha_pass_token",
    "captcha_gen_time",
    "captcha_image_code",
)
_CAPTCHA_PROPS = {
    "captcha_type": {
        "type": "string", "enum": ["geetest", "geetest4", "img"],
        "description": "验证码类型：geetest=极验3（validate+seccode+challenge）/ geetest4=极验4（lot_number+captcha_output+pass_token+gen_time）/ img=图形码（captcha_image_code）；不填按字段推断。",
    },
    "captcha_token": {"type": "string", "description": "login_captcha 返回的 captcha_token"},
    "captcha_validate": {"type": "string", "description": "极验 geetest：人工完成后页面给出的 captcha_validate"},
    "captcha_seccode": {"type": "string", "description": "极验 geetest：人工完成后页面给出的 captcha_seccode"},
    "captcha_challenge": {"type": "string", "description": "极验 geetest：人工完成后页面给出的 captcha_challenge"},
    "captcha_lot_number": {"type": "string", "description": "极验 geetest4：captcha_lot_number"},
    "captcha_output": {"type": "string", "description": "极验 geetest4：captcha_output"},
    "captcha_pass_token": {"type": "string", "description": "极验 geetest4：captcha_pass_token"},
    "captcha_gen_time": {"type": "string", "description": "极验 geetest4：captcha_gen_time"},
    "captcha_image_code": {"type": "string", "description": "图形验证码：用户看图后输入的字符（captcha_image_code）"},
}

TOOLS = [
    {
        "name": "whoami",
        "description": "查看当前或指定账号的 B 站登录信息（只读）。",
        "inputSchema": {
            "type": "object",
            "properties": {"account": _A},
            "additionalProperties": False,
        },
    },
    {
        "name": "login_qr_start",
        "description": "生成 B 站扫码登录二维码。返回 login_url（给用户自己渲染二维码）、qr_png_path（PNG 图片路径）和 site。默认国内版；site=intl 直接生成国际版（OVERSEAS 站点）二维码。可传 tags/note/use 给即将登录的账号打标签、写备注、设默认账号；之后调用 login_qr_poll 等用户扫码确认。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "site": {"type": "string", "enum": ["cn", "intl"], "default": "cn", "description": "cn=国内版（默认）；intl=国际版账号（与国内版账号体系不同）"},
                "tags": {"type": "array", "items": {"type": "string"}, "description": "给即将登录账号的标签（如 [\"muse\"] 或 [\"user\"]）"},
                "tag": {"type": "string", "description": "tags 的别名：逗号分隔的标签字符串"},
                "note": {"type": "string", "description": "给账号的备注"},
                "use": {"type": "boolean", "default": False, "description": "登录成功后设为当前 active 账号"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "login_qr_poll",
        "description": "查询扫码登录状态。state=confirmed 登录成功（带 account 摘要）；pending_scan / scanned_wait_confirm 还没完成；expired 需重新 login_qr_start；state=switch_site 表示账号属于另一个版本（国内版/国际版），工具已自动生成新站点的二维码（保留 tags/note/use），把新的 login_url / qr_png_path 发给用户再扫一次，然后再 poll；state=site_loop 表示切过一次仍被 48007 打回（已停止防死循环），不要再重复 login_qr_start，按返回的 hint 改用 Cookie 导入或告知用户该账号暂不支持扫码登录。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "wait_seconds": {"type": "number", "default": 0, "description": "最多阻塞等待多少秒（建议 30–120）"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "login_captcha",
        "description": "预请求一次 B 站登录人工验证码（极验/图形码），保存待用 token 并生成本地静态辅助页 helper_html_path。警告：辅助页必须在运行 bili-muse 的同一台机器、同一个浏览器打开并点击「开始验证」完成滑块/图形验证码，切勿作为附件转发到手机或其他设备（跨 IP 或预览预加载会触发 old challenge），也不要刷新旧页；跨设备登录请改用 login_qr_start 扫码。工具不自动破解、不绕过验证码；验证码一次性有效，返回 old challenge / captcha_required 或过期时重新调用（本机 CLI 也可用 login captcha --serve 自动刷新 challenge）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "site": {"type": "string", "enum": ["cn", "intl"], "default": "cn", "description": "cn=国内版（默认，配合 login_sms_send）；intl=国际版（配合 login_password）"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "login_password",
        "description": "B 站密码登录（默认国际版 site=intl，账号 username 填邮箱或手机号；国内版也可用 site=cn，同一接口）。需先调用 login_captcha、让用户人工完成验证码，再把返回的 captcha_* 参数原样传入；缺参或验证码失效返回 error.type=captcha_required（不绕过验证码）。密码只用于本次请求，绝不回显或落盘；不要在聊天里复述密码。成功后写入多账号并返回 account 摘要；若 B 站要求二次验证返回 state=verification_required（不保存 Cookie，也不要在未验证前说已登录）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "site": {"type": "string", "enum": ["cn", "intl"], "default": "intl", "description": "intl=国际版（默认，邮箱或手机号 + 密码）；cn=国内版（同一接口）"},
                "username": {"type": "string", "description": "登录用户名：国际版填邮箱或手机号"},
                "password": {"type": "string", "description": "登录密码（仅用于本次登录请求，绝不回显）"},
                **_CAPTCHA_PROPS,
                "tags": {"type": "array", "items": {"type": "string"}, "description": "给即将登录账号的标签（如 [\"muse\"] 或 [\"user\"]）"},
                "tag": {"type": "string", "description": "tags 的别名：逗号分隔的标签字符串"},
                "note": {"type": "string", "description": "给账号的备注"},
                "use": {"type": "boolean", "default": False, "description": "登录成功后设为当前 active 账号"},
            },
            "required": ["username", "password"],
            "additionalProperties": False,
        },
    },
    {
        "name": "login_sms_send",
        "description": "国内版（cn）手机短信验证码登录第一步：发送真实短信验证码。写操作：confirmed=false 只返回脱敏手机号的预演（不发送短信、不需要验证码参数）；先把 preview.summary 在聊天里告诉用户并得到明确同意，再用 confirmed=true 且带上 login_captcha 人工完成后的 captcha_* 参数真正发送。发送成功后短信约 5 分钟内有效，让用户提供收到的 6 位验证码并调用 login_sms_verify。手机号只脱敏展示，不回显完整号码。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "tel": {"type": "string", "description": "手机号（只填数字；区号 86 时为 11 位大陆手机号）"},
                "cid": {"type": "string", "default": "86", "description": "国家/地区区号，默认 86（中国大陆）"},
                **_CAPTCHA_PROPS,
                "tags": {"type": "array", "items": {"type": "string"}, "description": "给即将登录账号的标签"},
                "tag": {"type": "string", "description": "tags 的别名：逗号分隔的标签字符串"},
                "note": {"type": "string", "description": "给账号的备注"},
                "use": {"type": "boolean", "default": False, "description": "登录成功后设为当前 active 账号"},
                "confirmed": _C,
            },
            "required": ["tel"],
            "additionalProperties": False,
        },
    },
    {
        "name": "login_sms_verify",
        "description": "国内版（cn）手机短信验证码登录第二步：用手机号 tel 与短信里的 6 位验证码 code 完成登录（需先成功调用 login_sms_send；pending 状态不保存手机号，所以 tel 需再传一次）。成功后写入多账号并返回 account 摘要；验证码错误/过期按 error 返回，可重试；二次验证返回 state=verification_required（不保存 Cookie）。验证码绝不回显。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "tel": {"type": "string", "description": "与 login_sms_send 相同的手机号"},
                "code": {"type": "string", "description": "短信里的 6 位数字验证码"},
            },
            "required": ["tel", "code"],
            "additionalProperties": False,
        },
    },
    {
        "name": "accounts_list",
        "description": "列出本机保存的所有 B 站账号（id、昵称、站点、标签、备注、是否 active；绝不返回 Cookie）。",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "accounts_use",
        "description": "把指定账号设为当前默认账号（active），并同步 credentials.json 镜像（只改本地状态）。",
        "inputSchema": {
            "type": "object",
            "properties": {"account": {**_A, "description": "账号 id、昵称或唯一标签"}},
            "required": ["account"],
            "additionalProperties": False,
        },
    },
    {
        "name": "accounts_tag",
        "description": "给账号增/删/替换标签（如 muse=自用账号，user=给用户用的账号）。只改本地标签，不需要 confirmed。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "account": {**_A, "description": "账号 id、昵称或唯一标签"},
                "add": {"type": "string", "description": "要添加的标签，逗号分隔"},
                "remove": {"type": "string", "description": "要移除的标签，逗号分隔"},
                "set": {"type": "string", "description": "替换为这组标签（空字符串清空）；不能与 add/remove 同时用"},
            },
            "required": ["account"],
            "additionalProperties": False,
        },
    },
    {
        "name": "accounts_remove",
        "description": "移除本机保存的某个账号（清除其 Cookie；若它是 active 则同时清空 credentials.json 镜像）。只改本地状态。",
        "inputSchema": {
            "type": "object",
            "properties": {"account": {**_A, "description": "账号 id、昵称或唯一标签"}},
            "required": ["account"],
            "additionalProperties": False,
        },
    },
    {
        "name": "logout",
        "description": "清除默认账号（不填 account 且 all=false）或指定账号的本地登录 Cookie；all=true 清空本机全部账号。只改本地状态。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "account": _A,
                "all": {"type": "boolean", "default": False, "description": "是否清空全部账号"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "history",
        "description": "读取当前/指定账号自己的 B 站观看历史（只读，游标分页）。返回 items（bvid/aid/title/author/progress/finished/view_at 等）和 cursor；可用于分析用户兴趣后调用 push_videos 推荐。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "default": 30, "minimum": 1, "maximum": 100, "description": "最多返回条数（默认 30，最大 100）"},
                "type": {"type": "string", "enum": ["archive", "all", "live", "article"], "default": "archive", "description": "历史类型：archive=稿件（默认）/ all / live / article"},
                "account": _A,
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "favorites_list",
        "description": "列出当前/指定账号自己的收藏夹（只读）。",
        "inputSchema": {
            "type": "object",
            "properties": {"account": _A},
            "additionalProperties": False,
        },
    },
    {
        "name": "favorites_create",
        "description": "在指定账号里创建收藏夹（也可在聊天里确认后执行）。写操作：confirmed=false 只预览。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "收藏夹标题（≤40 字）"},
                "intro": {"type": "string", "description": "收藏夹简介（可选，≤200 字）"},
                "private": {"type": "boolean", "default": False, "description": "是否私有收藏夹"},
                "confirmed": _C,
                "account": _A,
            },
            "required": ["title"],
            "additionalProperties": False,
        },
    },
    {
        "name": "favorites_add",
        "description": "把 1–20 个视频加入指定账号已有的收藏夹（用 folder 名称或 folder_id 指定）。写操作：confirmed=false 只预览。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "bvids": _BVIDS,
                "bvid": _BVID,
                "folder": {"type": "string", "description": "收藏夹名称"},
                "folder_id": _FOLDER_ID,
                "confirmed": _C,
                "account": _A,
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "favorites_remove",
        "description": "从指定账号的收藏夹移除 1–20 个视频（用 folder 名称或 folder_id 指定）。写操作：confirmed=false 只预览。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "bvids": _BVIDS,
                "bvid": _BVID,
                "folder": {"type": "string", "description": "收藏夹名称"},
                "folder_id": _FOLDER_ID,
                "confirmed": _C,
                "account": _A,
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "watch_later_list",
        "description": "列出当前/指定账号自己的稍后观看列表（只读）。",
        "inputSchema": {
            "type": "object",
            "properties": {"account": _A},
            "additionalProperties": False,
        },
    },
    {
        "name": "watch_later_add",
        "description": "把 1–20 个视频加入指定账号的稍后观看。写操作：confirmed=false 只预览。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "bvids": _BVIDS,
                "bvid": _BVID,
                "confirmed": _C,
                "account": _A,
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "watch_later_remove",
        "description": "从指定账号的稍后观看移除 1–20 个视频。写操作：confirmed=false 只预览。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "bvids": _BVIDS,
                "bvid": _BVID,
                "confirmed": _C,
                "account": _A,
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "push_videos",
        "description": "统一推送 1–20 个视频到目标用户：via=dm 用发送账号逐个发分享卡片私信（可先发 text 文字，card_note 为卡片附言；--from 默认唯一 muse 标签账号否则 active）；via=favorite 在目标账号创建/复用收藏夹并逐个加入（folder 不存在自动创建，可用 folder_id 指定已有收藏夹、intro/private 用于新建）；via=watch-later 加入目标账号稍后观看。favorite/watch-later 需要目标账号已在本机登录。写操作：confirmed=false 只预览，用户明确同意后才 confirmed=true。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "to": {"type": "string", "description": "目标账号：本地账号 id / 昵称 / 唯一标签，或纯数字 UID（favorite/watch-later 需为已登录的本地账号）"},
                "bvids": _BVIDS,
                "bvid": _BVID,
                "via": {"type": "string", "enum": ["dm", "favorite", "watch-later"], "default": "dm", "description": "dm=私信卡片（默认）/ favorite=收藏夹 / watch-later=稍后观看"},
                "from_account": {"type": "string", "description": "仅 via=dm：发送账号 id/昵称/唯一标签；不填默认唯一 muse 标签账号，否则 active"},
                "from": {"type": "string", "description": "from_account 的别名"},
                "text": {"type": "string", "description": "仅 via=dm：先发一条可选文字私信"},
                "card_note": {"type": "string", "description": "仅 via=dm：分享卡片附言（headline）"},
                "folder": {"type": "string", "description": "仅 via=favorite：收藏夹名称（不存在则自动创建，同名则复用）"},
                "folder_id": _FOLDER_ID,
                "intro": {"type": "string", "description": "仅 via=favorite：自动创建收藏夹时的简介"},
                "private": {"type": "boolean", "default": False, "description": "仅 via=favorite：自动创建收藏夹时设为私有"},
                "confirmed": _C,
            },
            "required": ["to"],
            "additionalProperties": False,
        },
    },
    {
        "name": "watch_video",
        "description": "解析用户发来的 B 站视频链接或分享文本（支持 BV、av、bilibili.com 正链、b23.tv/bili2233.cn 短链与分 P 参数），返回视频元数据与 AI 字幕（AI 字幕需要登录 Cookie；未登录时仍返回视频信息并标注 subtitle.reason=login_required）。默认不截帧（frames=null）；需要看画面时再传 at（具体时间点，如 [\"00:05\",\"01:30\"] 或逗号字符串）或 frames（均匀截取 1–8 帧），落盘为本地 JPG 返回路径（优先本机 ffmpeg 抽 480p 帧，不可用或失败时自动回退至 videoshot 雪碧图）。只读远端接口，不需要 confirmed。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "video": {"type": "string", "description": "BV 号、av 号、视频链接、b23.tv/bili2233.cn 短链或整段 B 站分享文本"},
                "lang": {"type": "string", "description": "可选：指定字幕语言（如 ai-zh / en-US / 中文；默认优先 ai-zh）"},
                "page": {"type": "integer", "minimum": 1, "description": "可选：分 P 页码（从 1 开始；不填默认取链接 p= 或第 1 P）"},
                "at": {
                    "oneOf": [
                        {"type": "string"},
                        {"type": "array", "items": {"oneOf": [{"type": "string"}, {"type": "number"}]}},
                    ],
                    "description": "可选：截帧时间点（逗号字符串或数组，支持秒/mm:ss/hh:mm:ss，最多 8 帧；与 frames 互斥）",
                },
                "frames": {"type": "integer", "default": 0, "minimum": 0, "maximum": 8, "description": "可选：均匀截取 N 帧（1–8；默认 0 不截帧；与 at 互斥）"},
                "out_dir": {"type": "string", "description": "可选：截帧保存目录（默认 ~/.bili-muse/frames/<bvid>）"},
                "account": {**_A, "description": "可选登录账号（AI 字幕需要登录 Cookie；不填用默认账号或匿名只读）"},
            },
            "required": ["video"],
            "additionalProperties": False,
        },
    },
    {
        "name": "im_sessions",
        "description": "列出当前/指定账号最近的私信会话（talker_id、昵称、未读数、最后一条消息摘要、时间；只读）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "default": 20, "minimum": 1, "maximum": 50, "description": "最多返回会话数（默认 20，最大 50）"},
                "account": _A,
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "im_messages",
        "description": "读取与指定 UID 的私信消息（按时间/序号正序返回，自动解码文本、图片、视频卡片、撤回、通知；只读）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "uid": {"type": "string", "description": "对方 UID（纯数字）"},
                "limit": {"type": "integer", "default": 20, "minimum": 1, "maximum": 100, "description": "最多返回条数（默认 20，最大 100）"},
                "begin_seqno": {"type": "integer", "default": 0, "minimum": 0, "description": "起始消息序号（默认 0，用于翻页）"},
                "account": _A,
            },
            "required": ["uid"],
            "additionalProperties": False,
        },
    },
    {
        "name": "im_send_image",
        "description": "上传本地图片并以私信发给指定 UID（支持 JPEG/PNG/WEBP/GIF，≤20MB）。写操作：confirmed=false 只校验本地图片并返回预览（不上传、不发送）；用户明确同意后才用 confirmed=true 真正上传并发送。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "to": {"type": "string", "description": "收件人 UID（纯数字）"},
                "image": {"type": "string", "description": "本地图片文件路径"},
                "account": {**_A, "description": "发送账号（id / 昵称 / 唯一标签）；不填用默认账号"},
                "confirmed": _C,
            },
            "required": ["to", "image"],
            "additionalProperties": False,
        },
    },
    {
        "name": "im_revoke",
        "description": "撤回自己 2 分钟内发给指定 UID 的私信（msg_type=5）。写操作：confirmed=false 只返回预览；用户明确同意后才用 confirmed=true 真正撤回。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "to": {"type": "string", "description": "收件人 UID（纯数字）"},
                "msg_key": {"type": "string", "description": "要撤回消息的 msg_key"},
                "canal_token": {"type": "string", "description": "可选：特定会话的 canal_token（普通用户会话一般不需要）"},
                "account": {**_A, "description": "发送账号（id / 昵称 / 唯一标签）；不填用默认账号"},
                "confirmed": _C,
            },
            "required": ["to", "msg_key"],
            "additionalProperties": False,
        },
    },
    {
        "name": "send_dm",
        "description": "用当前/指定账号给指定 UID 发文字私信，相当于 B 站私信。写操作：confirmed=false 只返回发给谁的预览；用户明确同意后才用 confirmed=true 真正发送。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "to": {"type": "string", "description": "收件人 UID（纯数字）"},
                "text": {"type": "string", "description": "私信正文"},
                "account": {**_A, "description": "发送账号（id / 昵称 / 唯一标签）；不填用默认账号"},
                "confirmed": _C,
            },
            "required": ["to", "text"],
            "additionalProperties": False,
        },
    },
    {
        "name": "share_video",
        "description": "用当前/指定账号把 B 站视频以分享卡片私信发给指定 UID（给别人转发视频用这个）。写操作：confirmed=false 只预览，用户明确同意后才用 confirmed=true 发送。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "bvid": {"type": "string", "description": "BV 号或视频链接"},
                "to": {"type": "string", "description": "收件人 UID（纯数字）"},
                "text": {"type": "string", "description": "可选：分享卡片上的附言（headline）"},
                "account": {**_A, "description": "发送账号（id / 昵称 / 唯一标签）；不填用默认账号"},
                "confirmed": _C,
            },
            "required": ["bvid", "to"],
            "additionalProperties": False,
        },
    },
    {
        "name": "reply_comment",
        "description": "用当前/指定账号在 B 站视频下发表评论，或回复某条评论/楼中楼。写操作：confirmed=false 只预览，用户明确同意后才用 confirmed=true 发送。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "bvid": {"type": "string", "description": "目标视频 BV 号或链接"},
                "text": {"type": "string", "description": "评论内容"},
                "parent": {"type": "string", "description": "回复某条评论的 rpid；不填则直接在视频下发评论"},
                "root": {"type": "string", "description": "楼中楼回复时的根评论 rpid；回复主楼时不用填"},
                "account": {**_A, "description": "发表评论的账号（id / 昵称 / 唯一标签）；不填用默认账号"},
                "confirmed": _C,
            },
            "required": ["bvid", "text"],
            "additionalProperties": False,
        },
    },
    {
        "name": "upload_video",
        "description": "用当前/指定账号把云电脑上的视频文件投稿到 B 站（上传文件+封面并提交审核，耗时可能数分钟）。写操作：confirmed=false 只校验并预览；用户明确同意后才用 confirmed=true 真正上传提交。",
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
                "account": {**_A, "description": "投稿账号（id / 昵称 / 唯一标签）；不填用默认账号"},
                "confirmed": _C,
            },
            "required": ["file", "title", "cover", "tid", "tags"],
            "additionalProperties": False,
        },
    },
]


def _arg_bvids(a: dict):
    if a.get("bvids") is not None:
        return a.get("bvids")
    if a.get("bvid") is not None:
        return a.get("bvid")
    return []


def _captcha_arg(a: dict) -> dict:
    return {key: a.get(key) for key in _CAPTCHA_KEYS if a.get(key) is not None}


def _login_account_extras(a: dict) -> dict:
    """把 tags/tag/note/use 转成 auth 的可选关键字参数；都没传时返回 {}。"""
    from . import config

    tags_raw = a.get("tags") if a.get("tags") is not None else a.get("tag")
    note = a.get("note")
    use = bool(a.get("use"))
    kw: dict = {}
    if tags_raw is not None:
        kw["tags"] = config.normalize_tags(tags_raw)
    if note is not None:
        kw["note"] = note
    if use:
        kw["activate"] = True
    return kw


def call_tool(name: str, args: dict | None) -> dict:
    from . import (
        auth,
        config,
        ops_accounts,
        ops_comment,
        ops_fav,
        ops_history,
        ops_im,
        ops_push,
        ops_toview,
        ops_video,
        ops_watch,
    )

    a = args or {}
    if name == "whoami":
        return auth.whoami(account=a.get("account"))
    if name == "login_qr_start":
        site = a.get("site") or "cn"
        tags_raw = a.get("tags") if a.get("tags") is not None else a.get("tag")
        note = a.get("note")
        use = bool(a.get("use"))
        if tags_raw is None and note is None and not use:
            return auth.qr_generate(site)
        kw: dict = {}
        if tags_raw is not None:
            kw["tags"] = config.normalize_tags(tags_raw)
        if note is not None:
            kw["note"] = note
        if use:
            kw["activate"] = True
        return auth.qr_generate(site, **kw)
    if name == "login_qr_poll":
        return auth.qr_poll(wait_seconds=float(a.get("wait_seconds") or 0))
    if name == "login_captcha":
        return auth.login_captcha(a.get("site") or "cn")
    if name == "login_password":
        return auth.login_password(
            a.get("site") or "intl",
            username=a.get("username"),
            password=a.get("password"),
            captcha=_captcha_arg(a),
            **_login_account_extras(a),
        )
    if name == "login_sms_send":
        return auth.sms_send(
            a.get("tel"),
            cid=a.get("cid") or "86",
            captcha=_captcha_arg(a),
            yes=bool(a.get("confirmed")),
            **_login_account_extras(a),
        )
    if name == "login_sms_verify":
        return auth.sms_verify(a.get("tel"), a.get("code"))
    if name == "accounts_list":
        return ops_accounts.list_accounts()
    if name == "accounts_use":
        return ops_accounts.use_account(a.get("account"))
    if name == "accounts_tag":
        return ops_accounts.tag_account(
            a.get("account"), add=a.get("add"), remove=a.get("remove"), set_tags=a.get("set"),
        )
    if name == "accounts_remove":
        return ops_accounts.remove_account(a.get("account"))
    if name == "logout":
        return auth.logout(account=a.get("account"), all=bool(a.get("all")))
    if name == "history":
        limit = a.get("limit") if a.get("limit") is not None else 30
        return ops_history.get_history(
            limit=limit, history_type=a.get("type") or "archive", account=a.get("account"),
        )
    if name == "favorites_list":
        return ops_fav.list_favorites(account=a.get("account"))
    if name == "favorites_create":
        return ops_fav.create_favorite(
            a.get("title"), intro=a.get("intro") or "", private=bool(a.get("private")),
            yes=bool(a.get("confirmed")), account=a.get("account"),
        )
    if name == "favorites_add":
        return ops_fav.add_favorites(
            _arg_bvids(a), folder=a.get("folder"), folder_id=a.get("folder_id"),
            yes=bool(a.get("confirmed")), account=a.get("account"),
        )
    if name == "favorites_remove":
        return ops_fav.remove_favorites(
            _arg_bvids(a), folder=a.get("folder"), folder_id=a.get("folder_id"),
            yes=bool(a.get("confirmed")), account=a.get("account"),
        )
    if name == "watch_later_list":
        return ops_toview.list_watch_later(account=a.get("account"))
    if name == "watch_later_add":
        return ops_toview.add_watch_later(
            _arg_bvids(a), yes=bool(a.get("confirmed")), account=a.get("account"),
        )
    if name == "watch_later_remove":
        return ops_toview.remove_watch_later(
            _arg_bvids(a), yes=bool(a.get("confirmed")), account=a.get("account"),
        )
    if name == "push_videos":
        return ops_push.push_videos(
            _arg_bvids(a),
            a.get("to"),
            a.get("via") or "dm",
            from_account=a.get("from_account") if a.get("from_account") is not None else a.get("from"),
            text=a.get("text"),
            card_note=a.get("card_note"),
            folder=a.get("folder"),
            folder_id=a.get("folder_id"),
            intro=a.get("intro"),
            private=bool(a.get("private")),
            yes=bool(a.get("confirmed")),
        )
    if name == "watch_video":
        return ops_watch.watch_video(
            a.get("video"),
            lang=a.get("lang"),
            page=a.get("page"),
            at=a.get("at"),
            frames=a.get("frames") if a.get("frames") is not None else 0,
            out_dir=a.get("out_dir"),
            account=a.get("account"),
        )
    if name == "im_sessions":
        limit = a.get("limit") if a.get("limit") is not None else 20
        return ops_im.list_sessions(limit=limit, account=a.get("account"))
    if name == "im_messages":
        limit = a.get("limit") if a.get("limit") is not None else 20
        begin_seqno = a.get("begin_seqno") if a.get("begin_seqno") is not None else 0
        return ops_im.fetch_messages(
            a.get("uid"), limit=limit, begin_seqno=begin_seqno, account=a.get("account"),
        )
    if name == "im_send_image":
        return ops_im.send_image(
            a.get("to"), a.get("image"), yes=bool(a.get("confirmed")), account=a.get("account"),
        )
    if name == "im_revoke":
        return ops_im.revoke(
            a.get("to"),
            a.get("msg_key"),
            yes=bool(a.get("confirmed")),
            account=a.get("account"),
            canal_token=a.get("canal_token"),
        )
    if name == "send_dm":
        return ops_im.send_dm(
            a.get("to"), a.get("text"), yes=bool(a.get("confirmed")), account=a.get("account"),
        )
    if name == "share_video":
        return ops_im.share_video(
            a.get("bvid"), a.get("to"), a.get("text"),
            yes=bool(a.get("confirmed")), account=a.get("account"),
        )
    if name == "reply_comment":
        return ops_comment.reply_comment(
            a.get("bvid"), a.get("text"), parent=a.get("parent"), root=a.get("root"),
            yes=bool(a.get("confirmed")), account=a.get("account"),
        )
    if name == "upload_video":
        return ops_video.upload_video(
            a.get("file"), a.get("title"), a.get("cover"), a.get("tid"), a.get("tags"),
            desc=a.get("desc") or "", page_title=a.get("page_title"),
            reprint_source=a.get("reprint_source"), no_reprint=bool(a.get("no_reprint")),
            yes=bool(a.get("confirmed")), account=a.get("account"),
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
                "B 站账号操作工具（支持多账号）。写操作（send_dm / share_video / im_send_image / im_revoke / reply_comment / upload_video / "
                "favorites_create / favorites_add / favorites_remove / watch_later_add / watch_later_remove / push_videos）"
                "默认 confirmed=false 只预演：先把返回的 preview.summary 在聊天里告诉用户，"
                "用户明确同意后再用 confirmed=true 调用真正执行。收到用户的 B 站视频链接或分享文本时，先调用 watch_video 提取视频信息与 AI 字幕"
                "（AI 字幕需要登录 Cookie；默认不截帧），需要在关键画面看内容时再传 at 或 frames 参数截取本地 JPG；"
                "私信读取用 im_sessions / im_messages（只读），发图用 im_send_image，2 分钟内撤回用 im_revoke。登录用 login_qr_start + login_qr_poll，"
                "可用 tags/note/use 给账号打标签/备注/设默认；若用户是国际版账号，poll 会返回 state=switch_site 并自动给出国际版新二维码（保留 tags/note/use），把新码给用户再扫一次；"
                "若返回 state=site_loop（自动切站仍被 48007 打回，已停止防循环），不要再重试扫码，按 hint 改用 Cookie 导入或告知用户暂不支持扫码登录；"
                "国际版邮箱/手机号密码登录用 login_captcha(site=intl) 生成人工验证码辅助页（必须在运行 bili-muse 的同一台机器、同一个浏览器打开并点击「开始验证」，切勿转发到手机/其他设备或刷新旧页，跨设备请改用 login_qr_start），完成极验后把 captcha_* 参数传给 login_password；"
                "国内版手机短信登录用 login_captcha(site=cn) → login_sms_send（写操作，confirmed=false 只预演脱敏手机号，用户明确同意后用 confirmed=true + captcha_* 真正发短信）→ 用户提供 6 位验证码 → login_sms_verify；"
                "缺少验证码参数或验证码失效会返回 error.type=captcha_required（exit 7），按 hint 重新 login_captcha，绝不自动破解或绕过验证码；密码/验证码/邮箱/手机号绝不回显或写入日志；"
                "多账号用 accounts_list / accounts_use / accounts_tag / accounts_remove / logout 管理，不填 account 时用 BILI_MUSE_ACCOUNT 或 active 账号；"
                "push_videos 可把视频通过私信(dm)、目标账号收藏夹(favorite)或稍后观看(watch-later)推送，单次最多 20 个；"
                "所有结果里的 site 字段表示当前操作账号的站点（cn=国内版 / intl=国际版），account 是账号摘要（绝不含 Cookie）。"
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
