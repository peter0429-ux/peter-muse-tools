"""bili-muse 命令行入口：所有子命令统一输出一个 JSON 对象。"""

from __future__ import annotations

import argparse
import json
import sys

from . import __version__
from . import auth
from .common import require_creds  # noqa: F401  (导入即检查依赖无循环)
from .errors import BiliMuseError, InputError
from . import ops_comment, ops_im, ops_video


class JsonArgumentParser(argparse.ArgumentParser):
    """参数错误时抛出 InputError，由 main 统一转成 JSON 错误。"""

    def error(self, message):  # type: ignore[override]
        raise InputError(message, hint="运行 bili-muse --help 查看用法")


def _utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError, OSError):
            pass


def _read_stdin_text() -> str:
    buf = getattr(sys.stdin, "buffer", None)
    data = buf.read() if buf is not None else (sys.stdin.read() or "").encode("utf-8")
    for enc in ("utf-8-sig", "utf-8", "gbk"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


# ---------- 子命令处理 ----------

def _cmd_login_qr(args) -> dict:
    return auth.qr_generate(args.site)


def _cmd_login_poll(args) -> dict:
    return auth.qr_poll(wait_seconds=args.wait, interval=args.interval)


def _cmd_login_cookie(args) -> dict:
    return auth.login_cookie(_read_stdin_text(), site=args.site)


def _cmd_whoami(args) -> dict:
    return auth.whoami()


def _cmd_logout(args) -> dict:
    return auth.logout()


def _cmd_send_dm(args) -> dict:
    return ops_im.send_dm(args.to, args.text, yes=args.yes)


def _cmd_share_video(args) -> dict:
    return ops_im.share_video(args.bvid, args.to, args.text, yes=args.yes)


def _cmd_reply_comment(args) -> dict:
    return ops_comment.reply_comment(args.bvid, args.text, parent=args.parent, root=args.root, yes=args.yes)


def _cmd_upload_video(args) -> dict:
    return ops_video.upload_video(
        args.file,
        args.title,
        args.cover,
        args.tid,
        args.tags,
        desc=args.desc,
        page_title=args.page_title,
        reprint_source=args.reprint_source,
        no_reprint=args.no_reprint,
        yes=args.yes,
    )


def build_parser() -> JsonArgumentParser:
    parser = JsonArgumentParser(
        prog="bili-muse",
        description="给 muse 的 B 站账号操作工具：视频投稿、私信、分享视频卡片、回复评论（直接调接口，不操作浏览器）。"
                    "写操作默认只预演，加 --yes 才真正执行。",
    )
    parser.add_argument("--version", action="version", version=f"bili-muse {__version__}")
    sub = parser.add_subparsers(dest="command", required=True, metavar="<command>")

    # login
    p_login = sub.add_parser("login", help="登录：扫码 / 轮询 / 导入 Cookie")
    login_sub = p_login.add_subparsers(dest="login_command", required=True, metavar="<qr|poll|cookie>")
    sp = login_sub.add_parser("qr", help="生成登录二维码（输出登录链接和 PNG 路径；国际版账号会在 poll 时自动切站出码）")
    sp.add_argument("--site", choices=["cn", "intl"], default="cn",
                    help="cn=国内版（默认）；intl=国际版（OVERSEAS 站点，不是 bilibili.tv）")
    sp.set_defaults(func=_cmd_login_qr)
    sp = login_sub.add_parser("poll", help="查询扫码结果；--wait 可阻塞等待；遇到 48007 会自动切换站点并给出新二维码")
    sp.add_argument("--wait", type=float, default=0, metavar="SECONDS", help="最多等待多少秒（默认 0：只查一次）")
    sp.add_argument("--interval", type=float, default=2.0, metavar="SECONDS", help="轮询间隔秒数（默认 2）")
    sp.set_defaults(func=_cmd_login_poll)
    sp = login_sub.add_parser("cookie", help="从标准输入导入浏览器 Cookie（JSON 或 `a=b; c=d` 字符串；带 user_site=OVERSEAS 即国际版）")
    sp.add_argument("--site", choices=["cn", "intl"], default=None,
                    help="强制指定站点（默认按 Cookie 里有无 user_site=OVERSEAS 自动判断）")
    sp.add_argument("--stdin", action="store_true", help="从标准输入读取（默认行为，保留此开关便于阅读）")
    sp.set_defaults(func=_cmd_login_cookie)

    # whoami / logout
    sp = sub.add_parser("whoami", help="查看当前登录的 B 站账号")
    sp.set_defaults(func=_cmd_whoami)
    sp = sub.add_parser("logout", help="清除本地保存的登录 Cookie")
    sp.set_defaults(func=_cmd_logout)

    # send-dm
    sp = sub.add_parser("send-dm", help="给指定 UID 发文字私信（默认预演，--yes 真发）")
    sp.add_argument("--to", required=True, metavar="UID", help="收件人 UID（纯数字）")
    sp.add_argument("--text", required=True, metavar="TEXT", help="私信内容")
    sp.add_argument("--yes", action="store_true", help="确认执行（不加则只预演，不发送）")
    sp.set_defaults(func=_cmd_send_dm)

    # share-video
    sp = sub.add_parser("share-video", help="把视频以分享卡片私信发给指定 UID（默认预演，--yes 真发）")
    sp.add_argument("--bvid", required=True, metavar="BV号或视频链接", help="要分享的视频")
    sp.add_argument("--to", required=True, metavar="UID", help="收件人 UID（纯数字）")
    sp.add_argument("--text", default=None, metavar="NOTE", help="可选：分享卡片上的附言（headline）")
    sp.add_argument("--yes", action="store_true", help="确认执行（不加则只预演，不发送）")
    sp.set_defaults(func=_cmd_share_video)

    # reply-comment
    sp = sub.add_parser("reply-comment", help="在视频下发评论 / 回复某条评论（默认预演，--yes 才发）")
    sp.add_argument("--bvid", required=True, metavar="BV号或视频链接", help="目标视频")
    sp.add_argument("--text", required=True, metavar="TEXT", help="评论内容")
    sp.add_argument("--parent", default=None, metavar="RPID", help="回复这条评论（rpid）；不填则直接在视频下发评论")
    sp.add_argument("--root", default=None, metavar="RPID", help="楼中楼回复时的根评论 rpid；只回复主楼时不用填（自动等于 --parent）")
    sp.add_argument("--yes", action="store_true", help="确认执行（不加则只预演，不发送）")
    sp.set_defaults(func=_cmd_reply_comment)

    # upload-video
    sp = sub.add_parser("upload-video", help="上传视频并投稿（默认预演，--yes 才真正上传提交）")
    sp.add_argument("--file", required=True, metavar="VIDEO", help="本地视频文件路径")
    sp.add_argument("--title", required=True, metavar="TITLE", help="视频标题（≤80 字）")
    sp.add_argument("--cover", required=True, metavar="IMAGE", help="本地封面图片路径")
    sp.add_argument("--tid", required=True, metavar="ZONE_ID", help="投稿分区 ID（如生活区 160）")
    sp.add_argument("--tags", required=True, metavar="TAG1,TAG2", help="标签，逗号分隔，1–10 个")
    sp.add_argument("--desc", default="", metavar="TEXT", help="视频简介（≤2000 字）")
    sp.add_argument("--page-title", default=None, metavar="TITLE", help="分 P 标题（默认同视频标题）")
    sp.add_argument("--reprint-source", default=None, metavar="SOURCE", help="转载投稿时填写来源（不填即原创）")
    sp.add_argument("--no-reprint", action="store_true", help="禁止未经作者授权转载")
    sp.add_argument("--yes", action="store_true", help="确认执行（不加则只预演，不上传）")
    sp.set_defaults(func=_cmd_upload_video)

    # mcp
    sp = sub.add_parser("mcp", help="以 MCP stdio server 方式运行（给支持 MCP 的 muse 挂载）")
    sp.set_defaults(func=None)

    return parser


def main(argv=None) -> int:
    _utf8_stdio()
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except InputError as exc:
        print(json.dumps(exc.to_dict(), ensure_ascii=False, indent=2))
        return exc.exit_code

    if args.command == "mcp":
        from .mcp_server import run_stdio
        return run_stdio()

    try:
        out = args.func(args)
    except BiliMuseError as exc:
        out, code = exc.to_dict(), exc.exit_code
    except KeyboardInterrupt:
        out, code = {"ok": False, "error": {"type": "interrupted", "message": "已中断（Ctrl+C）"}}, 130
    except Exception as exc:  # 兜底：保证 stdout 永远是一个 JSON
        out, code = {
            "ok": False,
            "error": {"type": "unexpected", "message": f"{type(exc).__name__}: {exc}"},
        }, 1
    else:
        code = 0

    try:
        print(json.dumps(out, ensure_ascii=False, indent=2))
    except BrokenPipeError:
        return 1
    return code
