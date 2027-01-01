"""命令行入口：python -m bambu_muse <子命令>（装好后也可用 bambu-muse）。"""
from __future__ import annotations

import argparse
import json
import secrets
import sys
from pathlib import Path

from . import __version__
from . import cloud
from . import config as C
from . import diagnose
from . import jobs as J
from . import makerworld as MW
from . import mcpserver
from . import slicer as S
from . import wiki as WK
from . import workflow as W
from .presets import PresetError, PresetLibrary
from .studio import locate


def _print_json(obj) -> None:
    print(json.dumps(obj, ensure_ascii=False, indent=2, default=str))


def _cfg(args) -> dict:
    return C.load_config(getattr(args, "config", None))


# --------------------------------------------------------------------------- #

def cmd_doctor(args) -> int:
    cfg = _cfg(args)
    rep = diagnose.report(cfg)
    if args.json:
        _print_json(rep)
        return 0 if rep["ok"] else 1
    print(f"bambu-muse {rep['version']}  配置：{rep['config_path']}")
    print(f"打印服务：http://{rep['server']['host']}:{rep['server']['port']}/mcp   打印机：{', '.join(rep['printers']) or '无'}")
    print("-" * 60)
    for c in rep["checks"]:
        if c.get("optional"):
            mark = "OK  " if c["ok"] else "WARN"
        else:
            mark = "OK  " if c["ok"] else "FAIL"
        print(f"[{mark}] {c['name']:<18} {c['detail']}")
    if rep["hints"]:
        print("-" * 60)
        print("修复建议：")
        for i, h in enumerate(rep["hints"], 1):
            print(f"  {i}. {h}")
    print("-" * 60)
    print("全部通过 ✔" if rep["ok"] else "还有未通过项 ✘")
    return 0 if rep["ok"] else 1


def cmd_presets(args) -> int:
    cfg = _cfg(args)
    studio = locate(cfg)
    if studio.profiles_dir is None:
        print("找不到 Studio 的 profiles/BBL 目录，先在 config.json 里设 studio.resources", file=sys.stderr)
        return 2
    lib = PresetLibrary(studio.profiles_dir, user_dirs=S.user_dirs_from_cfg(cfg))
    kind = args.kind
    query = args.query or ""
    if not query and args.printer:
        query = str((cfg.get("printers") or {}).get(args.printer, {}).get("model") or "")
    names = lib.list(kind, query)
    user_names = [n for n in lib.list(kind) if lib.origin(kind, n) == "user"]
    if args.json:
        _print_json({"kind": kind, "query": query, "count": len(names), "presets": names,
                     "user_presets": user_names, "user_dirs": [str(d) for d in lib.user_dirs]})
        return 0
    print(f"{kind} 预设（关键词 {query!r}，共 {len(names)} 个）：")
    for n in names:
        mark = "  [用户] " if lib.origin(kind, n) == "user" else "  "
        print(mark + n)
    if user_names and query and not any(q in n.lower() for n in user_names for q in [query.lower()]):
        print(f"用户自建预设（共 {len(user_names)} 个，不受关键词过滤）：")
        for n in user_names[:30]:
            print("  [用户] " + n)
    return 0


def cmd_slice(args) -> int:
    cfg = _cfg(args)
    overrides = {}
    for item in args.override or []:
        if "=" not in item:
            print(f"--override 格式应为 key=value：{item}", file=sys.stderr)
            return 2
        k, v = item.split("=", 1)
        overrides[k.strip()] = v
    try:
        job = W.slice_with_review(
            cfg, model_path=args.model, printer=args.printer, process=args.process,
            filaments=args.filament or None, plate=args.plate,
            arrange=not args.no_arrange, orient=args.orient, overrides=overrides or None,
            auto_fix=not args.no_auto_fix, sync_enabled=not args.no_sync, wiki_enabled=not args.no_wiki,
            ams_slot=args.ams_slot)
    except (PresetError, S.SliceError, FileNotFoundError, RuntimeError) as exc:
        print(f"切片失败：{exc}", file=sys.stderr)
        return 1
    view = W.result_view(cfg, job)
    if args.json:
        _print_json(view)
        return 0
    rep = view["report"]
    label = {"ok": "检查通过", "warning": "有警告", "error": "需要处理"}.get(rep.get("status"), "—")
    print(f"切片完成 [{label}]  job {view['job_id']}")
    print(f"  打印机    {view['printer']}   工艺 {view['process']}")
    print(f"  耗材      {', '.join(view['filaments'] or [])}")
    mapping = rep.get("ams_mapping") or {}
    if mapping:
        checks = {int(c.get("filament") or 0): c.get("slot_label")
                  for c in (rep.get("sync") or {}).get("filament_checks") or []}
        parts = [f"{k}→{checks.get(int(k)) or '?'}（slot {v}）" for k, v in sorted(mapping.items(), key=lambda kv: int(kv[0]))]
        print(f"  槽位      {'，'.join(parts)}")
    print(f"  预计时间  {view['predicted_time_text']}（{view['predicted_time_s']} 秒）   耗材 {view['weight_g']} g")
    print(f"  产物      {view['abs_gcode_3mf']}")
    if view.get("abs_preview_png"):
        print(f"  预览图    {view['abs_preview_png']}")
    if view.get("abs_card_html"):
        print(f"  检查卡片  {view['abs_card_html']}")
    if rep.get("changes"):
        print("  自动修正：")
        for c in rep["changes"]:
            swap = f"（{c.get('from')} → {c.get('to')}）" if c.get("from") is not None or c.get("to") is not None else ""
            print(f"    - {c.get('title')}{swap}：{c.get('why')}")
    rv = rep.get("review") or {}
    for e in rv.get("errors") or []:
        print(f"  [错误] {e.get('title')}：{e.get('detail')}")
    for w in rv.get("warnings") or []:
        print(f"  [警告] {w.get('title')}：{w.get('detail')}")
    wk = rep.get("wiki") or {}
    if wk.get("ok"):
        print("  Wiki：")
        for pg in wk.get("pages") or []:
            print(f"    - {pg.get('title')}  {pg.get('url')}")
    else:
        print(f"  Wiki：未查到（{wk.get('reason')}）")
    return 0


def _print_makerworld_profiles(result: dict) -> None:
    print(f"[{result['region']}] {result['title']}  作者 {result.get('author') or '未知'}  许可 {result.get('license') or '未知'}")
    print(result["url"])
    if not result.get("profiles"):
        print("未找到打印配置。")
        return
    for profile in result["profiles"]:
        iid = profile["instance_id"]
        details = []
        if iid == result.get("selected_instance_id"):
            details.append("已选")
        if profile.get("default"):
            details.append("站点默认")
        if profile.get("need_ams"):
            details.append("需要 AMS")
        for key, unit in (("nozzle_mm", "mm 喷嘴"), ("plate_count", "盘"), ("weight_g", "g")):
            if profile.get(key) is not None:
                details.append(f"{profile[key]} {unit}")
        if profile.get("time_s"):
            details.append(f"预计 {S.format_duration(profile['time_s'])}")
        print(f"  [{iid}] {profile['title']}  {' · '.join(details)}")
        if profile.get("printers"):
            print("    兼容机型  " + "、".join(profile["printers"]))
    print("下载时可用 --instance-id 指定方括号中的配置编号。")


def cmd_makerworld(args) -> int:
    cfg = _cfg(args)
    try:
        if args.mw_cmd == "search":
            result = MW.search(cfg, args.query, region=args.region, limit=args.limit, offset=args.offset)
        elif args.mw_cmd == "info":
            result = MW.info(cfg, args.model, region=args.region)
        else:
            result = MW.download(cfg, args.model, region=args.region, instance_id=args.instance_id)
    except MW.MakerWorldError as exc:
        if args.json:
            _print_json({"ok": False, "reason": str(exc)})
        else:
            print(f"MakerWorld 操作失败，{exc}", file=sys.stderr)
        return 1

    if args.json:
        _print_json(result)
    elif args.mw_cmd == "search":
        print(f"[{result['region']}] {result['query']}  共 {result['total']} 项，本页 {len(result['results'])} 项")
        for item in result["results"]:
            print(f"  [{item['design_id']}] {item['title']}  作者 {item.get('author') or '未知'}  许可 {item.get('license') or '未知'}")
            print(f"    {item['url']}")
    elif result.get("needs_selection") or args.mw_cmd == "info":
        if result.get("needs_selection"):
            print(result["reason"])
        _print_makerworld_profiles(result)
    else:
        print(f"已下载 {result['title']}  配置 {result['instance_id']}  {result['bytes']} 字节")
        print(f"  文件     {result['model_path']}")
        print(f"  SHA-256  {result['sha256']}")
    return 2 if result.get("needs_selection") else 0


def cmd_wiki(args) -> int:
    cfg = _cfg(args)
    if args.wiki_cmd == "search":
        res = WK.search(cfg, args.query, lang=args.lang, limit=args.limit)
        if args.json:
            _print_json(res)
            return 0 if res.get("ok") else 1
        if not res.get("ok"):
            print(f"搜索失败：{res.get('reason')}", file=sys.stderr)
            return 1
        for r in res.get("results") or []:
            print(f"- [{r['locale']}] {r['title']}\n    {r['url']}\n    {r.get('description', '')[:120]}")
        return 0
    pg = WK.read_page(cfg, args.target, lang=args.lang, max_chars=args.max_chars)
    if args.json:
        _print_json(pg)
        return 0 if pg.get("ok") else 1
    if not pg.get("ok"):
        print(f"读取失败：{pg.get('reason')}", file=sys.stderr)
        return 1
    print(f"# {pg.get('title')}\n{pg.get('url')}（更新于 {pg.get('updated_at') or '?'}）\n")
    print(pg.get("text") or "")
    return 0


def cmd_serve(args) -> int:
    cfg = _cfg(args)
    if not (cfg.get("server") or {}).get("token"):
        print("配置里没有访问令牌：先运行 `bambu-muse token --new`", file=sys.stderr)
        return 2
    mcpserver.serve(cfg, host=args.host, port=args.port)
    return 0


def cmd_token(args) -> int:
    path = C.config_path()
    if not path.exists():
        C.ensure_config()
    raw = json.loads(path.read_text(encoding="utf-8"))
    if args.new:
        raw.setdefault("server", {})["token"] = secrets.token_urlsafe(24)
        path.write_text(json.dumps(raw, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        try:
            import os
            os.chmod(path, 0o600)
        except OSError:
            pass
        print("已生成新令牌（旧令牌立即失效）")
    print(raw.get("server", {}).get("token", ""))
    return 0


def cmd_engine(args) -> int:
    cfg = _cfg(args)
    eng = cloud.Engine(cfg)
    try:
        if args.engine_cmd == "tools":
            tools = eng.list_tools()
            if args.json:
                _print_json(tools)
                return 0
            for t in tools:
                desc = (t.get("description") or "").strip().splitlines()[0][:100] if t.get("description") else ""
                print(f"- {t.get('name')}: {desc}")
            return 0
        # call
        raw_args = {}
        if args.payload:
            raw_args = json.loads(args.payload)
        if args.engine_cmd == "call" and args.tool in cloud.DANGEROUS_TOOLS and not args.confirm:
            print(f"{args.tool} 属于控制/不可逆动作，命令行需加 --confirm", file=sys.stderr)
            return 2
        res = eng.call(args.tool, raw_args)
        if args.json:
            _print_json(res)
            return 0
        n = cloud.normalize_call(res)
        print(n["text"] or json.dumps(n["structured"] or res, ensure_ascii=False, indent=2))
        return 0 if n["ok"] else 1
    except (cloud.EngineError, RuntimeError, json.JSONDecodeError) as exc:
        print(f"引擎错误：{exc}", file=sys.stderr)
        return 1


def cmd_jobs(args) -> int:
    cfg = _cfg(args)
    jobs = J.list_jobs(cfg, args.limit)
    if args.json:
        _print_json([S.slice_summary(j) for j in jobs])
        return 0
    if not jobs:
        print("还没有任务。")
        return 0
    for j in jobs:
        s = S.slice_summary(j)
        card_st = s.get("card_status") or "—"
        print(f"{s['job_id']}  {s['status']:<10} {card_st:<7} {s['printer']:<4} {s['model'] or '':<24} {s['predicted_time_text']:<10} {s['weight_g']}g")
    return 0


# --------------------------------------------------------------------------- #

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="bambu-muse", description="给 Muse 用的拓竹 3D 打印工具（切片 + 云打印）")
    p.add_argument("--version", action="version", version=f"bambu-muse {__version__}")
    sub = p.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("doctor", help="环境自检")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_doctor)

    sp = sub.add_parser("presets", help="列出本机 Studio 预设")
    sp.add_argument("--printer", help="按打印机过滤（x2d / a1）")
    sp.add_argument("--kind", default="process", choices=["machine", "process", "filament"])
    sp.add_argument("--query", default="")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_presets)

    sp = sub.add_parser("slice", help="无头切片")
    sp.add_argument("model", help="模型路径（.stl/.3mf/.step/.obj）")
    sp.add_argument("--printer", help="打印机 key（默认 default_printer）")
    sp.add_argument("--process", help="工艺预设名")
    sp.add_argument("--filament", action="append", help="耗材预设名，可重复传（槽 1、槽 2…）")
    sp.add_argument("--plate", type=int, default=1, help="切片盘号，默认 1，0 表示全部盘")
    sp.add_argument("--no-arrange", action="store_true")
    sp.add_argument("--orient", action="store_true")
    sp.add_argument("--override", action="append", help="工艺参数覆盖 key=value，可重复")
    sp.add_argument("--ams-slot", type=int, default=None, help="指定耗材 1 的槽位（0=A1…15=D4；254=单喷嘴外挂/双喷嘴左外挂，255=右外挂）")
    sp.add_argument("--no-auto-fix", action="store_true", help="关闭自动修正（不按打印机实际材料换预设、不自动排盘重切）")
    sp.add_argument("--no-sync", action="store_true", help="跳过切片前的打印机同步核对")
    sp.add_argument("--no-wiki", action="store_true", help="跳过自动查拓竹 Wiki")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_slice)

    sp = sub.add_parser("makerworld", help="搜索 MakerWorld、查看打印配置或下载 3MF")
    mw = sp.add_subparsers(dest="mw_cmd", required=True)
    search = mw.add_parser("search", help="按关键词搜索模型")
    search.add_argument("query", help="模型关键词")
    search.add_argument("--limit", type=int, default=6, help="每页 1–20 项，默认 6")
    search.add_argument("--offset", type=int, default=0, help="跳过前 0–10000 项，默认 0")
    info = mw.add_parser("info", help="查看模型和打印配置")
    download = mw.add_parser("download", help="下载并校验 3MF，完成后不自动切片或打印")
    download.add_argument("--instance-id", type=int, help="用 info 查询到的打印配置编号")
    for parser in (info, download):
        parser.add_argument("model", help="MakerWorld 模型链接或数字模型 ID")
    for parser in (search, info, download):
        parser.add_argument("--region", choices=["cn", "global"], help="国内站或国际站。根据链接自动识别，无链接时使用配置（默认 cn）")
        parser.add_argument("--json", action="store_true")
        parser.set_defaults(func=cmd_makerworld)

    sp = sub.add_parser("wiki", help="查拓竹官方 Wiki（wiki.bambulab.com）")
    wsub = sp.add_subparsers(dest="wiki_cmd", required=True)
    w1 = wsub.add_parser("search", help="搜索")
    w1.add_argument("query")
    w1.add_argument("--lang", choices=["zh", "en"], default=None)
    w1.add_argument("--limit", type=int, default=6)
    w1.add_argument("--json", action="store_true")
    w1.set_defaults(func=cmd_wiki)
    w2 = wsub.add_parser("read", help="读一篇文章（相对路径或完整 URL）")
    w2.add_argument("target")
    w2.add_argument("--lang", choices=["zh", "en"], default=None)
    w2.add_argument("--max-chars", type=int, default=8000)
    w2.add_argument("--json", action="store_true")
    w2.set_defaults(func=cmd_wiki)

    sp = sub.add_parser("jobs", help="查看任务列表")
    sp.add_argument("--limit", type=int, default=20)
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_jobs)

    sp = sub.add_parser("serve", help="启动 MCP HTTP 服务")
    sp.add_argument("--host")
    sp.add_argument("--port", type=int)
    sp.set_defaults(func=cmd_serve)

    sp = sub.add_parser("token", help="查看/重置访问令牌")
    sp.add_argument("--new", action="store_true", help="生成新令牌")
    sp.set_defaults(func=cmd_token)

    sp = sub.add_parser("engine", help="云引擎（bambu-cloud-mcp）调试")
    esub = sp.add_subparsers(dest="engine_cmd", required=True)
    e1 = esub.add_parser("tools", help="列出引擎工具")
    e1.add_argument("--json", action="store_true")
    e2 = esub.add_parser("call", help="调用引擎工具")
    e2.add_argument("tool")
    e2.add_argument("payload", nargs="?", default="{}", help="JSON 参数对象")
    e2.add_argument("--confirm", action="store_true", help="调用控制类工具时必须加")
    e2.add_argument("--json", action="store_true")
    for x in (e1, e2):
        x.set_defaults(func=cmd_engine, json=getattr(x, "json", False))
    # 注意：子 parser 会覆盖父级默认值，这里确保 e1/e2 都带上 func 与 json 属性
    return p


def main(argv: list[str] | None = None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
        sys.stderr.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001
        pass
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args) or 0)
    except KeyboardInterrupt:
        return 130
    except (PresetError, S.SliceError) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
