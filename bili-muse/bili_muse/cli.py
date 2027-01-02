"""bili-muse 命令行入口：所有子命令统一输出一个 JSON 对象。"""

from __future__ import annotations

import argparse
import json
import os
import sys

from . import __version__
from . import auth, config
from .common import require_creds  # noqa: F401  (导入即检查依赖无循环)
from .errors import BiliMuseError, InputError
from . import (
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

def _login_extras(args) -> dict:
    """只有显式带了 --tag/--note/--use 才传给 auth，保持旧调用签名完全不变。"""
    has_tag = getattr(args, "tag", None) is not None
    has_note = getattr(args, "note", None) is not None
    use = bool(getattr(args, "use", False))
    if not (has_tag or has_note or use):
        return {}
    kw: dict = {}
    if has_tag:
        kw["tags"] = config.normalize_tags(args.tag)
    if has_note:
        kw["note"] = args.note
    if use:
        kw["activate"] = True
    return kw


def _cmd_login_qr(args) -> dict:
    extras = _login_extras(args)
    if extras:
        return auth.qr_generate(args.site, **extras)
    return auth.qr_generate(args.site)


def _cmd_login_poll(args) -> dict:
    return auth.qr_poll(wait_seconds=args.wait, interval=args.interval)


def _cmd_login_cookie(args) -> dict:
    extras = _login_extras(args)
    if extras:
        return auth.login_cookie(_read_stdin_text(), site=args.site, **extras)
    return auth.login_cookie(_read_stdin_text(), site=args.site)


def _captcha_from_args(args) -> dict:
    """只收显式传入的 --captcha-* 参数；缺参由 auth 统一抛 captcha_required。"""
    return {
        key: getattr(args, key)
        for key in auth.CAPTCHA_KEYS
        if getattr(args, key, None) is not None
    }


_SECRET_FLAGS = ("--password", "--code", "--sms-code", "--verify-code", "--sms-verify-code")


def _reject_secret_flags(argv) -> None:
    """拦住把密码/短信验证码直接写在命令行参数里的用法（避免回显到 JSON 错误或写入命令历史）。"""
    tokens = list(sys.argv[1:] if argv is None else argv)
    for token in tokens:
        name = str(token).split("=", 1)[0].strip()
        if name in _SECRET_FLAGS:
            raise InputError(
                "不要在命令行参数里直接传密码或短信验证码",
                hint="密码用 --password-stdin、BILI_MUSE_PASSWORD 或交互终端输入；短信验证码用 --code-stdin、BILI_MUSE_SMS_CODE 或交互终端输入",
            )


def _secret_input(*, use_stdin: bool, env_name: str, prompt: str, what: str, flag: str) -> str:
    """读取密码/验证码：--*-stdin 管道 > 环境变量 > 交互终端不回显输入；绝不从命令行参数读取。"""
    if use_stdin:
        value = _read_stdin_text().rstrip("\r\n")
    else:
        value = os.environ.get(env_name) or ""
        if not value:
            try:
                interactive = bool(sys.stdin.isatty())
            except Exception:
                interactive = False
            if interactive:
                import getpass
                value = getpass.getpass(prompt)
    if not value:
        raise InputError(
            f"缺少{what}",
            hint=f"设置环境变量 {env_name}，或用管道从标准输入传入并加 {flag}，或在交互终端运行时输入（不回显、不写入历史）",
        )
    return value


def _cmd_login_captcha(args) -> dict:
    if getattr(args, "serve", False):
        return auth.serve_login_captcha(
            args.site,
            host=args.host,
            port=args.port,
            timeout=args.timeout,
        )
    return auth.login_captcha(args.site)


def _cmd_login_password(args) -> dict:
    username = (getattr(args, "username", None) or os.environ.get("BILI_MUSE_USERNAME") or "").strip()
    if not username:
        raise InputError(
            "缺少登录用户名（国际版填邮箱或手机号）",
            hint="传 --username，或设置环境变量 BILI_MUSE_USERNAME",
        )
    password = _secret_input(
        use_stdin=bool(args.password_stdin),
        env_name="BILI_MUSE_PASSWORD",
        prompt="B 站登录密码（输入不回显）: ",
        what="登录密码",
        flag="--password-stdin",
    )
    captcha = _captcha_from_args(args)
    extras = _login_extras(args)
    return auth.login_password(
        args.site, username=username, password=password, captcha=captcha, **extras,
    )


def _login_tel(args) -> str:
    tel = (getattr(args, "tel", None) or os.environ.get("BILI_MUSE_TEL") or "").strip()
    if not tel:
        raise InputError(
            "缺少手机号",
            hint="传 --tel，或设置环境变量 BILI_MUSE_TEL",
        )
    return tel


def _cmd_login_sms_send(args) -> dict:
    tel = _login_tel(args)
    captcha = _captcha_from_args(args)
    extras = _login_extras(args)
    return auth.sms_send(
        tel, cid=args.cid, captcha=captcha, yes=bool(args.yes), **extras,
    )


def _cmd_login_sms_verify(args) -> dict:
    tel = _login_tel(args)
    code = _secret_input(
        use_stdin=bool(args.code_stdin),
        env_name="BILI_MUSE_SMS_CODE",
        prompt="短信验证码（6 位，输入不回显）: ",
        what="短信验证码",
        flag="--code-stdin",
    ).strip()
    return auth.sms_verify(tel, code)


def _cmd_whoami(args) -> dict:
    return auth.whoami(account=args.account)


def _cmd_logout(args) -> dict:
    return auth.logout(account=args.account, all=args.all)


def _cmd_accounts_list(args) -> dict:
    return ops_accounts.list_accounts()


def _cmd_accounts_use(args) -> dict:
    return ops_accounts.use_account(args.account)


def _cmd_accounts_tag(args) -> dict:
    return ops_accounts.tag_account(
        args.account, add=args.add, remove=args.remove, set_tags=args.set_tags,
    )


def _cmd_accounts_remove(args) -> dict:
    return ops_accounts.remove_account(args.account)


def _cmd_history(args) -> dict:
    return ops_history.get_history(limit=args.limit, history_type=args.history_type, account=args.account)


def _cmd_favorites_list(args) -> dict:
    return ops_fav.list_favorites(account=args.account)


def _cmd_favorites_create(args) -> dict:
    return ops_fav.create_favorite(
        args.title, args.intro, private=args.private, yes=args.yes, account=args.account,
    )


def _cmd_favorites_add(args) -> dict:
    return ops_fav.add_favorites(
        args.bvid, folder=args.folder, folder_id=args.folder_id, yes=args.yes, account=args.account,
    )


def _cmd_favorites_remove(args) -> dict:
    return ops_fav.remove_favorites(
        args.bvid, folder=args.folder, folder_id=args.folder_id, yes=args.yes, account=args.account,
    )


def _cmd_watch_later_list(args) -> dict:
    return ops_toview.list_watch_later(account=args.account)


def _cmd_watch_later_add(args) -> dict:
    return ops_toview.add_watch_later(args.bvid, yes=args.yes, account=args.account)


def _cmd_watch_later_remove(args) -> dict:
    return ops_toview.remove_watch_later(args.bvid, yes=args.yes, account=args.account)


def _cmd_push_videos(args) -> dict:
    return ops_push.push_videos(
        args.bvid,
        args.to,
        args.via,
        from_account=args.from_account,
        text=args.text,
        card_note=args.card_note,
        folder=args.folder,
        folder_id=args.folder_id,
        intro=args.intro,
        private=args.private,
        yes=args.yes,
    )


def _cmd_send_dm(args) -> dict:
    return ops_im.send_dm(args.to, args.text, yes=args.yes, account=args.account)


def _cmd_share_video(args) -> dict:
    return ops_im.share_video(args.bvid, args.to, args.text, yes=args.yes, account=args.account)


def _cmd_watch_video(args) -> dict:
    return ops_watch.watch_video(
        args.video,
        lang=args.lang,
        page=args.page,
        at=args.at,
        frames=args.frames,
        out_dir=args.out_dir,
        account=args.account,
    )


def _cmd_im_sessions(args) -> dict:
    return ops_im.list_sessions(limit=args.limit, account=args.account)


def _cmd_im_messages(args) -> dict:
    return ops_im.fetch_messages(
        args.uid, limit=args.limit, begin_seqno=args.begin_seqno, account=args.account,
    )


def _cmd_im_send_image(args) -> dict:
    return ops_im.send_image(args.to, args.image, yes=args.yes, account=args.account)


def _cmd_im_revoke(args) -> dict:
    return ops_im.revoke(
        args.to,
        args.msg_key,
        yes=args.yes,
        account=args.account,
        canal_token=args.canal_token,
    )


def _cmd_reply_comment(args) -> dict:
    return ops_comment.reply_comment(
        args.bvid, args.text, parent=args.parent, root=args.root, yes=args.yes, account=args.account,
    )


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
        account=args.account,
    )


def _add_account_arg(parser, help_text: str | None = None) -> None:
    parser.add_argument(
        "--account", default=None, metavar="ACCOUNT",
        help=help_text or "指定账号：id / 昵称 / 唯一标签（不填用 BILI_MUSE_ACCOUNT 或当前 active 账号）",
    )


def _add_login_account_options(parser) -> None:
    parser.add_argument("--tag", action="append", default=None, metavar="TAG",
                        help="给即将登录的账号加标签，可逗号分隔或重复（如 muse / user）")
    parser.add_argument("--note", default=None, metavar="TEXT", help="给即将登录的账号写备注")
    parser.add_argument("--use", action="store_true", help="登录成功后把该账号设为当前默认账号（active）")


def _add_captcha_options(parser) -> None:
    parser.add_argument("--captcha-type", choices=["geetest", "geetest4", "img"], default=None,
                        help="人工验证码类型（默认按参数推断：geetest / geetest4 / img）")
    parser.add_argument("--captcha-token", default=None, metavar="TOKEN", help="login captcha 返回的 captcha_token")
    parser.add_argument("--captcha-validate", default=None, metavar="V", help="极验 geetest：captcha_validate")
    parser.add_argument("--captcha-seccode", default=None, metavar="S", help="极验 geetest：captcha_seccode")
    parser.add_argument("--captcha-challenge", default=None, metavar="C", help="极验 geetest：captcha_challenge")
    parser.add_argument("--captcha-lot-number", default=None, metavar="L", help="极验 geetest4：captcha_lot_number")
    parser.add_argument("--captcha-output", default=None, metavar="O", help="极验 geetest4：captcha_output")
    parser.add_argument("--captcha-pass-token", default=None, metavar="P", help="极验 geetest4：captcha_pass_token")
    parser.add_argument("--captcha-gen-time", default=None, metavar="G", help="极验 geetest4：captcha_gen_time")
    parser.add_argument("--captcha-image-code", default=None, metavar="IMG", help="图形验证码：captcha_image_code")


def _add_bvid_arg(parser, help_text: str = "视频 BV 号或链接；可多次传或逗号分隔（单次最多 20 个）") -> None:
    parser.add_argument("--bvid", action="append", required=True, metavar="BV", help=help_text)


def _add_folder_selection(parser, required: bool = False) -> None:
    group = parser.add_mutually_exclusive_group(required=required)
    group.add_argument("--folder", default=None, metavar="TITLE", help="收藏夹名称")
    group.add_argument("--folder-id", default=None, metavar="ID", help="收藏夹 ID（同名收藏夹时用）")


def build_parser() -> JsonArgumentParser:
    parser = JsonArgumentParser(
        prog="bili-muse",
        description="给 muse 的 B 站账号操作工具：多账号登录/标签、历史、私信/分享卡片、收藏夹、稍后观看、"
                    "统一推送、评论与投稿（直接调接口，不操作浏览器）。写操作默认只预演，加 --yes 才真正执行。",
    )
    parser.add_argument("--version", action="version", version=f"bili-muse {__version__}")
    sub = parser.add_subparsers(dest="command", required=True, metavar="<command>")

    # login
    p_login = sub.add_parser(
        "login",
        help="登录：扫码 / 导入 Cookie / 国际版邮箱或手机号密码登录 / 国内版短信验证码登录（支持多账号、标签、备注）",
    )
    login_sub = p_login.add_subparsers(
        dest="login_command", required=True,
        metavar="<qr|poll|cookie|captcha|password|sms-send|sms-verify>",
    )
    sp = login_sub.add_parser("qr", help="生成登录二维码（可用 --tag/--note/--use 记录多账号信息；国际版会在 poll 时自动切站出码）")
    sp.add_argument("--site", choices=["cn", "intl"], default="cn",
                    help="cn=国内版（默认）；intl=国际版（OVERSEAS 站点，不是 bilibili.tv）")
    _add_login_account_options(sp)
    sp.set_defaults(func=_cmd_login_qr)
    sp = login_sub.add_parser("poll", help="查询扫码结果；--wait 可阻塞等待；遇到 48007 会自动切换站点并给出新二维码")
    sp.add_argument("--wait", type=float, default=0, metavar="SECONDS", help="最多等待多少秒（默认 0：只查一次）")
    sp.add_argument("--interval", type=float, default=2.0, metavar="SECONDS", help="轮询间隔秒数（默认 2）")
    sp.set_defaults(func=_cmd_login_poll)
    sp = login_sub.add_parser("cookie", help="从标准输入导入浏览器 Cookie（JSON 或 `a=b; c=d` 字符串；带 user_site=OVERSEAS 即国际版）")
    sp.add_argument("--site", choices=["cn", "intl"], default=None,
                    help="强制指定站点（默认按 Cookie 里有无 user_site=OVERSEAS 自动判断）")
    sp.add_argument("--stdin", action="store_true", help="从标准输入读取（默认行为，保留此开关便于阅读）")
    _add_login_account_options(sp)
    sp.set_defaults(func=_cmd_login_cookie)
    sp = login_sub.add_parser(
        "captcha",
        help="预请求登录人工验证码（极验/图形码）：默认生成静态辅助页；加 --serve 启动本地 HTTP 服务支持刷新 challenge（必须在同机浏览器打开，勿转发附件）",
    )
    sp.add_argument("--site", choices=["cn", "intl"], default="cn",
                    help="cn=国内版（默认，配合 sms-send）；intl=国际版（配合 password）")
    sp.add_argument("--serve", action="store_true",
                    help="启动本地 HTTP 辅助服务（每次开始/重试现拉新 challenge 并自动回传参数；仅限本机浏览器打开）")
    sp.add_argument("--host", default="127.0.0.1", metavar="HOST", help="--serve 监听地址（默认 127.0.0.1）")
    sp.add_argument("--port", type=int, default=0, metavar="PORT", help="--serve 监听端口（默认 0 自动分配）")
    sp.add_argument("--timeout", type=float, default=300.0, metavar="SECONDS", help="--serve 等待提交超时秒数（默认 300）")
    sp.set_defaults(func=_cmd_login_captcha)
    sp = login_sub.add_parser(
        "password",
        help="密码登录（默认国际版：用户名填邮箱或手机号；密码从 BILI_MUSE_PASSWORD/--password-stdin/交互终端读取）",
    )
    sp.add_argument("--site", choices=["cn", "intl"], default="intl",
                    help="intl=国际版（默认，支持邮箱或手机号 + 密码）；cn=国内版（同一接口）")
    sp.add_argument("--username", default=None, metavar="EMAIL_OR_PHONE",
                    help="登录用户名（国际版填邮箱或手机号；不填读环境变量 BILI_MUSE_USERNAME）")
    sp.add_argument("--password-stdin", action="store_true",
                    help="从标准输入读取密码（推荐；也可用环境变量 BILI_MUSE_PASSWORD，交互终端下默认不回显输入）")
    _add_captcha_options(sp)
    _add_login_account_options(sp)
    sp.set_defaults(func=_cmd_login_password)
    sp = login_sub.add_parser(
        "sms-send",
        help="国内版手机短信登录第一步：发送短信验证码（真实短信；不加 --yes 只预演；需先 login captcha 人工验证码参数）",
    )
    sp.add_argument("--tel", default=None, metavar="PHONE",
                    help="手机号（仅数字；不填读环境变量 BILI_MUSE_TEL）")
    sp.add_argument("--cid", default="86", metavar="CODE",
                    help="国家/地区区号，默认 86（中国大陆）；非大陆号码填对应区号")
    _add_captcha_options(sp)
    _add_login_account_options(sp)
    sp.add_argument("--yes", action="store_true", help="确认执行（不加只预演；加了且带人工验证码参数才真正发送短信）")
    sp.set_defaults(func=_cmd_login_sms_send)
    sp = login_sub.add_parser(
        "sms-verify",
        help="国内版手机短信登录第二步：用短信里的 6 位验证码完成登录（验证码从 BILI_MUSE_SMS_CODE/--code-stdin/交互终端读取）",
    )
    sp.add_argument("--tel", default=None, metavar="PHONE",
                    help="与 sms-send 相同的手机号（不填读环境变量 BILI_MUSE_TEL）")
    sp.add_argument("--code-stdin", action="store_true",
                    help="从标准输入读取 6 位短信验证码（推荐；也可用环境变量 BILI_MUSE_SMS_CODE，交互终端下默认不回显输入）")
    sp.set_defaults(func=_cmd_login_sms_verify)

    # accounts
    p_accounts = sub.add_parser("accounts", help="管理本地多个 B 站账号：list / use / tag / remove")
    accounts_sub = p_accounts.add_subparsers(dest="accounts_command", required=True, metavar="<list|use|tag|remove>")
    sp = accounts_sub.add_parser("list", help="列出本机保存的所有账号（不显示 Cookie）")
    sp.set_defaults(func=_cmd_accounts_list)
    sp = accounts_sub.add_parser("use", help="切换当前默认账号（active），并更新 credentials.json 镜像")
    sp.add_argument("account", metavar="ACCOUNT", help="账号 id / 昵称 / 唯一标签")
    sp.set_defaults(func=_cmd_accounts_use)
    sp = accounts_sub.add_parser("tag", help="增删/替换账号标签（标签用于 --account / --to / --from 选择账号）")
    sp.add_argument("account", metavar="ACCOUNT", help="账号 id / 昵称 / 唯一标签")
    sp.add_argument("--add", action="append", default=None, metavar="TAGS", help="添加标签，逗号分隔或重复")
    sp.add_argument("--remove", action="append", default=None, metavar="TAGS", help="移除标签，逗号分隔或重复")
    sp.add_argument("--set", dest="set_tags", action="append", default=None, metavar="TAGS", help="替换为这组标签（传空字符串清空）")
    sp.set_defaults(func=_cmd_accounts_tag)
    sp = accounts_sub.add_parser("remove", help="移除本机保存的某个账号")
    sp.add_argument("account", metavar="ACCOUNT", help="账号 id / 昵称 / 唯一标签")
    sp.set_defaults(func=_cmd_accounts_remove)

    # whoami / logout
    sp = sub.add_parser("whoami", help="查看当前/指定账号的 B 站登录信息")
    _add_account_arg(sp)
    sp.set_defaults(func=_cmd_whoami)
    sp = sub.add_parser("logout", help="清除默认账号或指定账号的本地登录 Cookie（--all 清空全部）")
    _add_account_arg(sp)
    sp.add_argument("--all", action="store_true", help="清空本机保存的全部账号")
    sp.set_defaults(func=_cmd_logout)

    # history
    sp = sub.add_parser("history", help="读取当前/指定账号自己的观看历史（只读）")
    sp.add_argument("--limit", type=int, default=30, metavar="N", help="最多返回多少条（默认 30，最大 100）")
    sp.add_argument("--type", dest="history_type", choices=["archive", "all", "live", "article"], default="archive",
                    help="历史类型：archive=稿件（默认）/ all / live / article")
    _add_account_arg(sp)
    sp.set_defaults(func=_cmd_history)

    # favorites
    p_fav = sub.add_parser("favorites", help="收藏夹：list / create / add / remove（只能操作登录账号自己的收藏夹）")
    fav_sub = p_fav.add_subparsers(dest="favorites_command", required=True, metavar="<list|create|add|remove>")
    sp = fav_sub.add_parser("list", help="列出当前/指定账号的收藏夹（只读）")
    _add_account_arg(sp)
    sp.set_defaults(func=_cmd_favorites_list)
    sp = fav_sub.add_parser("create", help="创建收藏夹（默认预演，--yes 才创建）")
    sp.add_argument("--title", required=True, metavar="TITLE", help="收藏夹标题（≤40 字）")
    sp.add_argument("--intro", default="", metavar="TEXT", help="收藏夹简介（≤200 字）")
    sp.add_argument("--private", action="store_true", help="设为私有收藏夹")
    sp.add_argument("--yes", action="store_true", help="确认执行（不加则只预演，不创建）")
    _add_account_arg(sp)
    sp.set_defaults(func=_cmd_favorites_create)
    sp = fav_sub.add_parser("add", help="把视频加入已有收藏夹（默认预演，--yes 才加入）")
    _add_bvid_arg(sp)
    _add_folder_selection(sp, required=True)
    sp.add_argument("--yes", action="store_true", help="确认执行（不加则只预演，不加入）")
    _add_account_arg(sp)
    sp.set_defaults(func=_cmd_favorites_add)
    sp = fav_sub.add_parser("remove", help="从收藏夹移除视频（默认预演，--yes 才移除）")
    _add_bvid_arg(sp)
    _add_folder_selection(sp, required=True)
    sp.add_argument("--yes", action="store_true", help="确认执行（不加则只预演，不移除）")
    _add_account_arg(sp)
    sp.set_defaults(func=_cmd_favorites_remove)

    # watch-later
    p_later = sub.add_parser("watch-later", help="稍后观看：list / add / remove（只能操作登录账号自己的稍后观看）")
    later_sub = p_later.add_subparsers(dest="watch_later_command", required=True, metavar="<list|add|remove>")
    sp = later_sub.add_parser("list", help="列出稍后观看（只读）")
    _add_account_arg(sp)
    sp.set_defaults(func=_cmd_watch_later_list)
    sp = later_sub.add_parser("add", help="把视频加入稍后观看（默认预演，--yes 才加入）")
    _add_bvid_arg(sp)
    sp.add_argument("--yes", action="store_true", help="确认执行（不加则只预演，不加入）")
    _add_account_arg(sp)
    sp.set_defaults(func=_cmd_watch_later_add)
    sp = later_sub.add_parser("remove", help="从稍后观看移除视频（默认预演，--yes 才移除）")
    _add_bvid_arg(sp)
    sp.add_argument("--yes", action="store_true", help="确认执行（不加则只预演，不移除）")
    _add_account_arg(sp)
    sp.set_defaults(func=_cmd_watch_later_remove)

    # push-videos / recommend
    sp = sub.add_parser(
        "push-videos", aliases=["recommend"],
        help="统一推送视频：--via dm 私信 / favorite 目标收藏夹 / watch-later 目标稍后观看（默认预演，--yes 才执行）",
    )
    sp.add_argument("--to", required=True, metavar="TARGET", help="目标账号：本地账号 id / 昵称 / 唯一标签，或纯数字 UID（favorite/watch-later 需为已登录的本地账号）")
    _add_bvid_arg(sp)
    sp.add_argument("--via", choices=["dm", "favorite", "watch-later"], default="dm",
                    help="dm=分享卡片私信（默认）；favorite=目标账号收藏夹；watch-later=目标账号稍后观看")
    sp.add_argument("--from", dest="from_account", default=None, metavar="ACCOUNT",
                    help="仅 --via dm：发送账号；默认唯一 muse 标签账号，否则 active 账号")
    sp.add_argument("--text", default=None, metavar="TEXT", help="仅 --via dm：先发一条可选文字私信")
    sp.add_argument("--card-note", default=None, metavar="NOTE", help="仅 --via dm：分享卡片附言（headline）")
    sp.add_argument("--folder", default=None, metavar="TITLE", help="仅 --via favorite：收藏夹名称（不存在则自动创建，存在同名则复用）")
    sp.add_argument("--folder-id", default=None, metavar="ID", help="仅 --via favorite：指定已有收藏夹 ID")
    sp.add_argument("--intro", default=None, metavar="TEXT", help="仅 --via favorite：自动创建收藏夹时的简介")
    sp.add_argument("--private", action="store_true", help="仅 --via favorite：自动创建收藏夹时设为私有")
    sp.add_argument("--yes", action="store_true", help="确认执行（不加则只预演，不发送/不写入）")
    sp.set_defaults(func=_cmd_push_videos)

    # watch-video
    sp = sub.add_parser(
        "watch-video",
        help="解析视频链接/分享文本、提取 AI 字幕，并按需截取视频画面（只读远端接口；截帧写本地 jpg）",
    )
    sp.add_argument("video", metavar="VIDEO", help="BV 号、av 号、bilibili.com 链接、b23.tv/bili2233.cn 短链或 B 站分享文本")
    sp.add_argument("--lang", default=None, metavar="LANG", help="指定字幕语言（如 ai-zh / en-US / 中文；默认优先 ai-zh）")
    sp.add_argument("--page", type=int, default=None, metavar="N", help="分 P 页码（从 1 开始；不填默认取链接 p= 或第 1 P）")
    sp.add_argument("--at", default=None, metavar="TIMES", help="按时间点截帧（逗号分隔，支持秒/mm:ss/hh:mm:ss，最多 8 帧；与 --frames 互斥）")
    sp.add_argument("--frames", type=int, default=0, metavar="N", help="均匀截取 N 帧（1–8；默认 0 不截帧；与 --at 互斥）")
    sp.add_argument("--out-dir", default=None, metavar="DIR", help="截帧保存目录（默认 ~/.bili-muse/frames/<bvid>）")
    _add_account_arg(sp, help_text="可选登录账号（AI 字幕需要登录 Cookie；不填用默认账号或匿名只读）")
    sp.set_defaults(func=_cmd_watch_video)

    # im
    p_im = sub.add_parser("im", help="私信增强：sessions（会话列表）/ messages（读消息）/ send-image（发图片）/ revoke（撤回）")
    im_sub = p_im.add_subparsers(dest="im_command", required=True, metavar="<sessions|messages|send-image|revoke>")
    sp = im_sub.add_parser("sessions", help="列出当前/指定账号最近的私信会话（只读）")
    sp.add_argument("--limit", type=int, default=20, metavar="N", help="最多返回多少条会话（默认 20，最大 50）")
    _add_account_arg(sp)
    sp.set_defaults(func=_cmd_im_sessions)
    sp = im_sub.add_parser("messages", help="读取与指定 UID 的私信消息并解码文本/图片/视频卡片/撤回（只读）")
    sp.add_argument("--uid", required=True, metavar="UID", help="对方 UID（纯数字）")
    sp.add_argument("--limit", type=int, default=20, metavar="N", help="最多返回多少条消息（默认 20，最大 100）")
    sp.add_argument("--begin-seqno", type=int, default=0, metavar="SEQ", help="起始序号（默认 0，用于翻页）")
    _add_account_arg(sp)
    sp.set_defaults(func=_cmd_im_messages)
    sp = im_sub.add_parser("send-image", help="上传本地图片并以私信发送（默认预演不上传，--yes 真发）")
    sp.add_argument("--to", required=True, metavar="UID", help="收件人 UID（纯数字）")
    sp.add_argument("--image", required=True, metavar="PATH", help="本地图片路径（支持 JPEG/PNG/WEBP/GIF，≤20MB）")
    _add_account_arg(sp)
    sp.add_argument("--yes", action="store_true", help="确认执行（不加则只预演，不上传、不发送）")
    sp.set_defaults(func=_cmd_im_send_image)
    sp = im_sub.add_parser("revoke", help="撤回发给指定 UID 的私信（B 站限制 2 分钟内；默认预演，--yes 真撤回）")
    sp.add_argument("--to", required=True, metavar="UID", help="收件人 UID（纯数字）")
    sp.add_argument("--msg-key", required=True, metavar="KEY", help="要撤回消息的 msg_key")
    sp.add_argument("--canal-token", default=None, help=argparse.SUPPRESS)
    _add_account_arg(sp)
    sp.add_argument("--yes", action="store_true", help="确认执行（不加则只预演，不撤回）")
    sp.set_defaults(func=_cmd_im_revoke)

    # send-dm
    sp = sub.add_parser("send-dm", help="给指定 UID 发文字私信（默认预演，--yes 真发）")
    sp.add_argument("--to", required=True, metavar="UID", help="收件人 UID（纯数字）")
    sp.add_argument("--text", required=True, metavar="TEXT", help="私信内容")
    _add_account_arg(sp)
    sp.add_argument("--yes", action="store_true", help="确认执行（不加则只预演，不发送）")
    sp.set_defaults(func=_cmd_send_dm)

    # share-video
    sp = sub.add_parser("share-video", help="把视频以分享卡片私信发给指定 UID（默认预演，--yes 真发）")
    sp.add_argument("--bvid", required=True, metavar="BV号或视频链接", help="要分享的视频")
    sp.add_argument("--to", required=True, metavar="UID", help="收件人 UID（纯数字）")
    sp.add_argument("--text", default=None, metavar="NOTE", help="可选：分享卡片上的附言（headline）")
    _add_account_arg(sp)
    sp.add_argument("--yes", action="store_true", help="确认执行（不加则只预演，不发送）")
    sp.set_defaults(func=_cmd_share_video)

    # reply-comment
    sp = sub.add_parser("reply-comment", help="在视频下发评论 / 回复某条评论（默认预演，--yes 才发）")
    sp.add_argument("--bvid", required=True, metavar="BV号或视频链接", help="目标视频")
    sp.add_argument("--text", required=True, metavar="TEXT", help="评论内容")
    sp.add_argument("--parent", default=None, metavar="RPID", help="回复这条评论（rpid）；不填则直接在视频下发评论")
    sp.add_argument("--root", default=None, metavar="RPID", help="楼中楼回复时的根评论 rpid；只回复主楼时不用填（自动等于 --parent）")
    _add_account_arg(sp)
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
    _add_account_arg(sp)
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
        _reject_secret_flags(argv)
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
